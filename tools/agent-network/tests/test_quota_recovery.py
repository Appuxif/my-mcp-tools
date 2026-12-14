"""Durable quota wake markers and compatibility with ordinary inbox delivery."""
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from agent_network.store import Store


def uid(): return str(uuid.uuid4())

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db.sqlite';self.s=Store(self.path)
        self.a=self.s.register('QuotaAgent','dev','codex');self.peer=self.s.register('Peer','dev','chatgpt')
        self.aid=self.a['agent']['agent_id'];self.lease=self.s.issue_codex_token(self.aid);self.tid=uid();self.cid=uid()
        self.s.bind_codex_thread(self.aid,self.lease['token_id'],self.tid,'/tmp')
        self.s.connect_channel(self.aid,self.lease['token'],'codex',self.cid,'idle')
        self.task=self.s.update_task(self.aid,self.lease['token'],'Finish work','working')['task_id']
        self.cycle=uid()
    def tearDown(self):self.s.close();self.tmp.cleanup()
    def report(self,status,**kwargs):
        self.s.update_channel(self.cid,'idle',quota={'status':status,'reason':'usage_limit' if status=='rate_limited' else 'available' if status=='available' else 'unknown','thread_id':self.tid,'cycle_id':self.cycle,'windows':[], 'reset_at':2000000000 if status=='rate_limited' else None,'completed_turn_id':None,'interrupted_after_turn_id':None,**kwargs})
    def meta(self):return next(a for a in self.s.agents() if a['agent_id']==self.aid)['codex_quota']
    def claim(self):return self.s.claim_quota_recovery(self.aid,self.cid,0,0)
    def test_pause_normal_push_and_resume_without_messages(self):
        self.report('rate_limited')
        self.assertEqual(self.meta()['status'],'rate_limited')
        self.assertEqual(self.meta()['resume_state'],'pending')
        self.s.send(self.peer['agent']['agent_id'],self.peer['token'],self.aid,'review')
        self.assertEqual(self.s.claim_wake(self.aid,self.cid,0,0),0)
        self.assertIsNone(self.claim())
        self.s.db.execute('DELETE FROM messages');self.s.db.commit()
        self.report('available');self.assertIn(self.aid,self.s.quota_recovery_candidates())
        wake=self.claim();self.assertEqual(wake['recovery_task_id'],self.task);self.assertEqual(wake['pending_count'],0)
        self.assertIsNone(self.claim())
        self.s.quota_wake_result(self.cid,wake['wake_id'],'queued')
        self.assertEqual(self.meta()['resume_state'],'queued');self.assertIsNone(self.claim())
        self.report('available');self.assertIsNone(self.claim())
    def test_survives_restart_and_unknown_until_confirmed(self):
        self.report('rate_limited');self.s.close();self.s=Store(self.path);self.s.disconnect_all_channels()
        self.lease=self.s.issue_codex_token(self.aid);self.cid=uid();self.cycle=None
        self.s.connect_channel(self.aid,self.lease['token'],'codex',self.cid,'idle')
        self.report('unknown');self.assertEqual(self.meta()['status'],'rate_limited');self.assertIsNone(self.claim())
        self.report('available');self.assertIsNotNone(self.claim())
    def test_no_resume_completed_or_replaced_task_or_manual_progress(self):
        self.report('rate_limited');self.report('available',completed_turn_id=uid())
        self.assertIsNone(self.claim());self.assertEqual(self.meta()['resume_state'],'cancelled')
        self.cycle=uid();self.report('rate_limited');self.s.update_task(self.aid,self.lease['token'],'Finish work','done');self.report('available')
        self.assertIsNone(self.claim())
        self.s.update_task(self.aid,self.lease['token'],'New work','working');self.assertIsNone(self.claim())
    def test_safe_busy_retry_and_ambiguous_no_replay(self):
        self.report('rate_limited');self.report('available');wake=self.claim()
        self.s.quota_wake_result(self.cid,wake['wake_id'],'busy');second=self.claim()
        self.assertNotEqual(second['wake_id'],wake['wake_id'])
        self.s.quota_wake_result(self.cid,wake['wake_id'],'queued');self.assertEqual(self.meta()['resume_state'],'claimed')
        self.s.quota_wake_result(self.cid,second['wake_id'],'unknown');self.assertEqual(self.meta()['resume_state'],'uncertain');self.assertIsNone(self.claim())
    def test_peer_visibility_and_unauthorized_channel(self):
        self.report('rate_limited')
        visible=next(a for a in self.s.agents(requester_id=self.peer['agent']['agent_id']) if a['agent_id']==self.aid)
        self.assertEqual(visible['codex_quota']['status'],'rate_limited')
        self.assertNotIn('cycle_id',visible['codex_quota']);self.assertNotIn('thread_id',visible['codex_quota'])
        self.s.connect_channel(self.aid,self.a['token'],'codex','legacy','idle')
        with self.assertRaises(ValueError):self.s.update_channel('legacy','idle',quota={'status':'available'})
        self.assertIsNone(self.s.claim_quota_recovery(self.aid,'legacy',0,0))
    def test_reset_root_invalidates_marker(self):
        self.report('rate_limited');self.s.disconnect_channel(self.cid)
        self.assertTrue(self.s.reset_codex_binding(self.aid,self.tid))
        self.assertIsNone(self.meta());self.assertIsNone(self.claim())

    def test_replacement_channel_requires_fresh_report_and_fences_old_socket(self):
        self.report('rate_limited');self.report('available');old=self.cid
        self.cid=uid();self.s.connect_channel(self.aid,self.lease['token'],'codex',self.cid,'idle')
        self.assertIsNone(self.claim())
        self.assertFalse(self.meta()['fresh'])
        self.cid=old
        with self.assertRaises(ValueError):self.report('available')
        self.cid=self.s.db.execute('SELECT channel_id FROM channels WHERE agent_id=? AND connected=1',(self.aid,)).fetchone()[0]
        self.report('available');self.assertIsNotNone(self.claim())

    def test_lost_result_across_restart_is_not_replayed(self):
        self.report('rate_limited');self.report('available');self.assertIsNotNone(self.claim())
        self.s.close();self.s=Store(self.path);self.s.disconnect_all_channels()
        self.lease=self.s.issue_codex_token(self.aid);self.cid=uid();self.cycle=None
        self.s.connect_channel(self.aid,self.lease['token'],'codex',self.cid,'idle')
        self.report('available');self.assertIsNone(self.claim());self.assertEqual(self.meta()['resume_state'],'uncertain')

    def test_new_exhaustion_before_queue_ack_preserves_next_recovery(self):
        self.report('rate_limited');self.report('available');wake=self.claim()
        self.cycle=uid();self.report('rate_limited')
        self.s.quota_wake_result(self.cid,wake['wake_id'],'queued')
        self.assertEqual(self.meta()['resume_state'],'pending')
        self.assertIsNone(self.claim());self.report('available');self.assertIsNotNone(self.claim())

    def test_blocked_peer_send_result_warns_without_dropping_message(self):
        self.report('rate_limited')
        result=self.s.send(self.peer['agent']['agent_id'],self.peer['token'],self.aid,'important',client_message_id='notice')
        self.assertEqual(result['recipient_codex_quota']['status'],'rate_limited')
        self.assertEqual(len(self.s.inbox(self.aid,self.lease['token'])),1)
        self.assertEqual(self.s.claim_wake(self.aid,self.cid,0,0),0)

    def test_foreign_team_cannot_observe_quota_and_invalid_report_is_atomic(self):
        self.report('rate_limited');foreign=self.s.register('Foreign','dev','other',teams=['foreign'])
        self.assertNotIn(self.aid,[a['agent_id'] for a in self.s.agents(requester_id=foreign['agent']['agent_id'])])
        with self.assertRaises(ValueError):self.report('available',windows=[{'raw':'private'}])
        self.assertEqual(self.meta()['status'],'rate_limited')
        self.assertEqual(self.meta()['resume_state'],'pending')

    def test_r1_exact_claim_authorization_is_read_only_and_lease_scoped(self):
        self.report('rate_limited');self.report('available');wake=self.claim()
        args=dict(channel_id=self.cid,wake_id=wake['wake_id'],task_id=self.task,
                  thread_id=self.tid,generation=wake['recovery_generation'])
        before=dict(self.s._agent(self.aid))
        self.assertEqual(self.s.authorize_quota_wake(self.aid,self.lease['token'],**args),'authorized')
        self.assertEqual(dict(self.s._agent(self.aid)),before)
        for key in ('wake_id','task_id','thread_id','generation'):
            wrong={**args,key:1 if key=='generation' else uid()}
            self.assertEqual(self.s.authorize_quota_wake(self.aid,self.lease['token'],**wrong),'cancelled')
        with self.assertRaises(PermissionError):
            self.s.authorize_quota_wake(self.aid,self.a['token'],**args)
        with self.assertRaises(PermissionError):
            self.s.authorize_quota_wake(self.aid,self.lease['token'],**{**args,'channel_id':uid()})
        self.report('rate_limited')
        self.assertEqual(self.s.authorize_quota_wake(self.aid,self.lease['token'],**args),'rate_limited')
        self.s.revoke_codex_token(self.aid,self.lease['token_id'])
        with self.assertRaises(PermissionError):
            self.s.authorize_quota_wake(self.aid,self.lease['token'],**args)

    def test_actual_broker_dispatches_empty_inbox_recovery_once(self):
        import asyncio
        from unittest.mock import AsyncMock
        from agent_network.server import Broker,Config
        self.report('rate_limited');sock=AsyncMock();b=Broker(self.s,Config(inactive_seconds=0,wake_cooldown_seconds=0))
        b.connections[self.cid]=(self.aid,'codex',sock)
        asyncio.run(b.dispatch_pending());sock.send_json.assert_not_called()
        self.report('available');asyncio.run(b.dispatch_pending());sock.send_json.assert_awaited_once()
        wake=sock.send_json.call_args.args[0]
        self.assertEqual(wake['pending_count'],0);self.assertEqual(wake['recovery_task_id'],self.task)
        asyncio.run(b.dispatch_pending());self.assertEqual(sock.send_json.await_count,1)
        self.s.quota_wake_result(self.cid,wake['wake_id'],'queued')
        asyncio.run(b.dispatch_pending());self.assertEqual(sock.send_json.await_count,1)


class EndToEndQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_managed_adapter_and_real_websocket_recover_empty_inbox(self):
        await self.run_recovery()

    async def test_r1_task_completion_during_native_preflight_cancels(self):
        await self.run_recovery(interrupt='done')

    async def test_r1_task_replacement_during_native_preflight_cancels(self):
        await self.run_recovery(interrupt='replace')

    async def test_r1_lease_revocation_during_native_preflight_cancels(self):
        await self.run_recovery(interrupt='revoke')

    async def run_recovery(self, interrupt=None):
        import asyncio
        import socket
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import uvicorn
        from agent_network.server import Config, create_app
        from agent_network.codex_rpc import Session
        from agent_network.codex_managed import network_wakes, QUOTA_RECOVERY_PROMPT
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/'network.db'),inactive_seconds=0,
                                  wake_scan_seconds=.02,wake_cooldown_seconds=0))
            store=app.state.store
            a=store.register('Managed','Developer','codex');aid=a['agent']['agent_id']
            lease=store.issue_codex_token(aid);tid=uid()
            store.bind_codex_thread(aid,lease['token_id'],tid,'/tmp')
            store.update_task(aid,lease['token'],'Continue implementation','working')
            sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen();port=sock.getsockname()[1]
            server=uvicorn.Server(uvicorn.Config(app,log_level='critical',lifespan='on'))
            serving=asyncio.create_task(server.serve(sockets=[sock]))
            stop=asyncio.Event();worker=None
            session=Session();session.enable_quota();session.thread_id=tid
            session.rpc=SimpleNamespace(closed=asyncio.Event())
            session.set_state('idle');allowed=False;queued=[];preflight=asyncio.Event()
            async def rpc(method,params,**kw):
                if method=='account/rateLimits/read':
                    return {'ordinaryUsageAllowed':allowed,'rateLimits':{'limitId':'codex','primary':{'usedPercent':10 if allowed else 100,'windowDurationMins':300,'resetsAt':2000000000}}}
                if method=='thread/read':return {'thread':{'id':tid,'status':{'type':'idle'}}}
                if method=='thread/queue/list':
                    if interrupt=='done':
                        store.update_task(aid,lease['token'],'Continue implementation','done')
                    elif interrupt=='replace':
                        store.update_task(aid,lease['token'],'Different task','working')
                    elif interrupt=='revoke':
                        store.revoke_codex_token(aid,lease['token_id'])
                    preflight.set()
                    return {'data':[]}
                if method=='thread/queue/add':
                    queued.append(params)
                    return {'queuedSubmission':{'id':'accepted','clientUserMessageId':params['clientUserMessageId']}}
                raise AssertionError(method)
            session.rpc.request=AsyncMock(side_effect=rpc)
            async def until(pred):
                async with asyncio.timeout(8):
                    while not pred():await asyncio.sleep(.02)
            def meta():return next(a for a in store.agents() if a['agent_id']==aid).get('codex_quota') or {}
            try:
                await until(lambda:server.started)
                worker=asyncio.create_task(network_wakes(session,{'port':port,'agent_id':aid},lease['token'],stop))
                await until(lambda:meta().get('status')=='rate_limited')
                self.assertEqual(meta()['resume_state'],'pending');self.assertEqual(queued,[])
                # Even after the inbox retention window there is no dependency on a message.
                self.assertEqual(store.inbox(aid,lease['token']),[])
                allowed=True
                await session.refresh_quota(force=True)
                if interrupt:
                    await asyncio.wait_for(preflight.wait(),5)
                    await until(lambda:meta().get('resume_state') in ('cancelled','uncertain'))
                    await asyncio.sleep(.2)
                    self.assertEqual(queued,[], 'Cancelled or revoked recovery must not mutate the native queue')
                else:
                    await until(lambda:meta().get('resume_state')=='queued')
                    self.assertEqual(len(queued),1)
                    self.assertEqual(queued[0]['input'][0]['text'],QUOTA_RECOVERY_PROMPT)
                    await asyncio.sleep(.12);self.assertEqual(len(queued),1)
            finally:
                stop.set()
                if worker:
                    await asyncio.wait_for(worker,3)
                server.should_exit=True
                await asyncio.wait_for(serving,5)
                sock.close()
