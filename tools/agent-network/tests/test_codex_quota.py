"""Codex quota monitoring: no inferred reset, no automatic credit spending."""
import asyncio
import unittest
from unittest.mock import AsyncMock
from agent_network.codex_rpc import Session, CodexRPCError


def limits(*, primary=30, secondary=40, allowed=True, reset=2000000000, reached=None):
    return {"rateLimits":{"limitId":"codex", "primary":{"usedPercent":primary,"windowDurationMins":300,"resetsAt":reset},
            "secondary":{"usedPercent":secondary,"windowDurationMins":10080,"resetsAt":reset+3600},
            "rateLimitReachedType":reached},"ordinaryUsageAllowed":allowed}

class QuotaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.s=Session();self.s.thread_id="00000000-0000-4000-8000-000000000001"
        self.s.rpc=AsyncMock();self.s.rpc.closed=asyncio.Event();self.s.enable_quota()
        self.s.set_state("idle")

    async def read(self, result):
        self.s.rpc.request.return_value=result
        await self.s.refresh_quota(force=True)
        return self.s.quota_report()

    async def test_block_on_both_windows_and_only_authoritative_recovery(self):
        a=await self.read(limits(primary=100,secondary=100,allowed=False))
        self.assertEqual(a["status"],"rate_limited")
        self.assertEqual(a["reset_at"],2000003600)
        self.assertEqual(self.s.wake_state,"unknown")
        self.s.on_event({"method":"account/rateLimits/updated","params":{"rateLimits":limits(primary=0,secondary=0)["rateLimits"]}})
        self.assertEqual(self.s.quota_report()["status"],"rate_limited")
        self.assertEqual((await self.read(limits(primary=0,secondary=0,allowed=None)))["status"],"rate_limited")
        self.assertEqual((await self.read(limits(primary=0,secondary=0,allowed=True)))["status"],"available")
        self.assertEqual(self.s.wake_state,"idle")

    async def test_thread_usage_error_and_unrelated_errors(self):
        self.s.on_event({"method":"error","params":{"threadId":"other","willRetry":False,"error":{"codexErrorInfo":"usageLimitExceeded"}}})
        self.assertEqual(self.s.quota_report()["status"],"unknown")
        self.s.on_event({"method":"error","params":{"threadId":self.s.thread_id,"willRetry":True,"error":{"codexErrorInfo":"rateLimitExceeded"}}})
        self.assertEqual(self.s.quota_report()["status"],"unknown")
        self.s.on_event({"method":"turn/completed","params":{"threadId":self.s.thread_id,"turn":{"id":"failed","status":"failed","error":{"codexErrorInfo":"usageLimitExceeded"}}}})
        self.assertEqual(self.s.quota_report()["status"],"rate_limited")
        self.s.rpc.request.side_effect=CodexRPCError("unavailable")
        await self.s.refresh_quota(force=True)
        self.assertEqual(self.s.wake_state,"unknown")

    async def test_quota_event_fences_in_flight_authoritative_read(self):
        async def delayed(*a,**kw):
            self.s.on_event({"method":"account/rateLimits/updated","params":{"rateLimits":limits(primary=100,allowed=False)["rateLimits"]}})
            return limits()
        self.s.rpc.request.side_effect=delayed
        await self.s.refresh_quota(force=True)
        self.assertEqual(self.s.quota_report()["status"],"rate_limited")

    async def test_spend_control_not_a_timed_reset(self):
        a=await self.read(limits(primary=100,allowed=False,reached="workspace_owner_credits_depleted"))
        self.assertEqual(a["status"],"blocked")
        self.assertIsNone(a["reset_at"])
        self.assertEqual(self.s.wake_state,"unknown")

    async def test_queue_is_blocked_before_native_mutation_and_rechecks(self):
        await self.read(limits(primary=100,allowed=False))
        self.s.rpc.request.reset_mock()
        self.s.rpc.request.return_value=limits(primary=100,allowed=False)
        self.assertEqual(await self.s.queue_wake("wake","continue",stop=asyncio.Event()),"rate_limited")
        self.assertNotIn("thread/queue/add",[c.args[0] for c in self.s.rpc.request.call_args_list])

    async def test_successful_root_completion_is_reported_without_content(self):
        await self.read(limits(primary=100,allowed=False))
        self.s.on_event({"method":"turn/completed","params":{"threadId":self.s.thread_id,"turn":{"id":"00000000-0000-4000-8000-000000000002","status":"completed","items":[{"private":"do not report"}]}}})
        r=self.s.quota_report()
        self.assertEqual(r["completed_turn_id"],"00000000-0000-4000-8000-000000000002")
        self.assertNotIn("private",str(r))

    async def test_goal_usage_limited_not_budget_limited(self):
        def event(status):
            self.s.on_event({'method':'thread/goal/updated','params':{'threadId':self.s.thread_id,'goal':{'threadId':self.s.thread_id,'status':status}}})
        event('budgetLimited');self.assertEqual(self.s.quota_report()['status'],'unknown')
        event('usageLimited');self.assertEqual(self.s.quota_report()['status'],'rate_limited')

    async def test_recovery_queue_requires_permission_and_same_root(self):
        await self.read(limits(primary=100,allowed=False));await self.read(limits())
        calls=[]
        async def rpc(method,params,**kw):
            calls.append(method)
            if method=='account/rateLimits/read':return limits()
            if method=='thread/read':return {'thread':{'id':self.s.thread_id,'status':{'type':'idle'}}}
            if method=='thread/queue/list':return {'data':[]}
            if method=='thread/queue/add':return {'queuedSubmission':{'id':'queued','clientUserMessageId':params['clientUserMessageId']}}
            raise AssertionError(method)
        self.s.rpc.request.side_effect=rpc
        self.assertEqual(await self.s.queue_wake('x','Continue',stop=asyncio.Event(),recovery=True,expected_thread_id='different'),'cancelled')
        self.assertEqual(calls,[])
        self.assertEqual(await self.s.queue_wake('x','Continue',stop=asyncio.Event(),recovery=True,expected_thread_id=self.s.thread_id,authorize=AsyncMock(return_value='authorized')),'queued')
        self.assertEqual(calls,['account/rateLimits/read','thread/read','thread/queue/list','thread/queue/add'])

    async def test_quota_reexhausted_during_queue_read_blocks_write(self):
        await self.read(limits())
        async def rpc(method,params,**kw):
            if method=='account/rateLimits/read':return limits()
            if method=='thread/read':return {'thread':{'id':self.s.thread_id,'status':{'type':'idle'}}}
            if method=='thread/queue/list':
                self.s.on_event({'method':'account/rateLimits/updated','params':{'rateLimits':limits(primary=100)['rateLimits']}})
                return {'data':[]}
            raise AssertionError('must not mutate queue')
        self.s.rpc.request.side_effect=rpc
        self.assertEqual(await self.s.queue_wake('x','Continue',stop=asyncio.Event(),recovery=True),'rate_limited')

    async def test_manual_completion_after_claim_cancels_recovery(self):
        await self.read(limits())
        turn='00000000-0000-4000-8000-000000000002'
        async def rpc(method,params,**kw):
            if method=='account/rateLimits/read':return limits()
            if method=='thread/read':return {'thread':{'id':self.s.thread_id,'status':{'type':'idle'}}}
            if method=='thread/queue/list':
                self.s.on_event({'method':'turn/completed','params':{'threadId':self.s.thread_id,'turn':{'id':turn,'status':'completed'}}})
                return {'data':[]}
            raise AssertionError('must not mutate queue')
        self.s.rpc.request.side_effect=rpc
        self.assertEqual(await self.s.queue_wake('x','Continue',stop=asyncio.Event(),recovery=True),'cancelled')

    async def test_successful_completion_of_turn_already_running_when_limit_hit_is_not_manual_resume(self):
        turn='00000000-0000-4000-8000-000000000002'
        self.s.on_event({'method':'turn/started','params':{'threadId':self.s.thread_id,'turn':{'id':turn}}})
        await self.read(limits(primary=100,allowed=False))
        self.s.on_event({'method':'turn/completed','params':{'threadId':self.s.thread_id,'turn':{'id':turn,'status':'completed'}}})
        self.assertIsNone(self.s.quota_report()['completed_turn_id'])

    async def test_r1_local_fences_after_authorization_await(self):
        for interrupt, expected in [('quota','rate_limited'),('completion','cancelled'),
                                    ('busy','busy'),('stop','busy'),('root','cancelled')]:
            with self.subTest(interrupt=interrupt):
                await self.asyncSetUp();await self.read(limits())
                stop=asyncio.Event();root=self.s.thread_id
                async def rpc(method,params,**kw):
                    if method=='account/rateLimits/read':return limits()
                    if method=='thread/read':return {'thread':{'id':root,'status':{'type':'idle'}}}
                    if method=='thread/queue/list':return {'data':[]}
                    raise AssertionError('must not mutate queue')
                self.s.rpc.request.side_effect=rpc
                async def authorize():
                    if interrupt=='quota':
                        self.s.on_event({'method':'account/rateLimits/updated','params':{'rateLimits':limits(primary=100)['rateLimits']}})
                    elif interrupt=='completion':
                        self.s.on_event({'method':'turn/completed','params':{'threadId':root,'turn':{'id':'00000000-0000-4000-8000-000000000002','status':'completed'}}})
                    elif interrupt=='busy':self.s.set_state('busy')
                    elif interrupt=='stop':stop.set()
                    elif interrupt=='root':self.s.thread_id='different'
                    return 'authorized'
                self.assertEqual(await self.s.queue_wake('x','Continue',stop=stop,recovery=True,
                    expected_thread_id=root,authorize=authorize),expected)
