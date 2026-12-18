import asyncio
import unittest
from unittest.mock import AsyncMock, Mock
from agent_network.codex_compact import IdleCompact, try_compact
from agent_network.codex_rpc import Session, CodexRPCError


class CompactTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100
        self.session = Session()
        self.session.idle_compact = IdleCompact(lambda: self.now)
        self.session.thread_id = "root"
        self.session.set_state("idle")
        self.session.rpc = AsyncMock()
        self.session.rpc.closed = asyncio.Event()
        self.session.enable_quota()
        self.session.quota.status = "available"
        self.session.refresh_quota = AsyncMock()
        self.session.refresh = AsyncMock(return_value="idle")
        self.proxy = Mock()
        self.proxy.native_work_pending.return_value = False
        self.proxy.ensure_quiescent = AsyncMock()
        self.owner = AsyncMock(return_value={"pending_messages": 0, "jobs": []})
        self.stop = asyncio.Event()

    def usage(self, tokens=21, window=100, tid="t1", root="root"):
        self.session.on_event({"method": "thread/tokenUsage/updated", "params": {
            "threadId": root, "turnId": tid, "tokenUsage": {
                "last": {"totalTokens": tokens}, "total": {"totalTokens": 1000000},
                "modelContextWindow": window}}})

    def event(self, method, **kw):
        self.session.on_event({"method": method, "params": {"threadId": "root", **kw}})

    async def attempt(self):
        return await try_compact(self.session, self.proxy, self.owner, self.stop)

    async def test_strict_threshold_and_duration(self):
        self.usage(20)
        self.now += 1800
        self.assertFalse(await self.attempt())
        self.usage(21)
        self.assertTrue(await self.attempt())
        self.session.rpc.request.assert_awaited_once_with("thread/compact/start", {"threadId": "root"})

    async def test_idle_reset(self):
        self.usage()
        self.now += 1799
        self.assertFalse(await self.attempt())
        self.session.set_state("busy")
        self.session.set_state("idle")
        self.now += 1
        self.assertFalse(await self.attempt())
        self.now += 1799
        self.assertTrue(await self.attempt())

    async def test_missing_bad_or_other_root_usage(self):
        self.now += 1800
        for tokens, window, root in [(21,0,"root"),(21,None,"root"),(True,100,"root"),(21,100,"other")]:
            self.usage(tokens,window,root=root)
            self.assertFalse(await self.attempt())
        self.session.rpc.request.assert_not_awaited()

    async def test_no_repeat_after_compaction_until_new_turn(self):
        self.usage()
        self.now += 1800
        self.assertTrue(await self.attempt())
        self.event("turn/started",turn={"id":"compact"})
        self.usage(tid="compact")
        self.event("item/completed",item={"type":"contextCompaction"},turnId="compact")
        self.usage(tid="compact")
        self.session.set_state("idle")
        self.now += 1800
        self.assertFalse(await self.attempt())
        self.event("turn/started",turn={"id":"t2"})
        self.usage(tid="t2")
        self.session.set_state("idle")
        self.now += 1800
        self.assertTrue(await self.attempt())

    async def test_unsafe_states_skip(self):
        self.usage()
        self.now += 1800
        for own in [{"pending_messages":1,"jobs":[]},{"pending_messages":0,"jobs":[{"status":"running"}]},
                    {"pending_messages":0,"jobs":[],"codex_quota":{"resume_state":"pending"}}]:
            self.owner.return_value = own
            self.assertFalse(await self.attempt())
        self.owner.return_value = {"pending_messages":0,"jobs":[]}
        self.proxy.native_work_pending.return_value = True
        self.assertFalse(await self.attempt())
        self.proxy.native_work_pending.return_value = False
        self.session.quota.status = "rate_limited"
        self.assertFalse(await self.attempt())
        self.session.rpc.request.assert_not_awaited()

    async def test_activity_during_preflight_invalidates_attempt(self):
        self.usage()
        self.now += 1800
        async def race():
            self.session.set_state("busy")
            self.session.set_state("idle")
            return {"pending_messages":0,"jobs":[]}
        self.owner.side_effect = race
        self.assertFalse(await self.attempt())
        self.session.rpc.request.assert_not_awaited()

    async def test_ambiguous_outcome_does_not_replay(self):
        self.usage()
        self.now += 1800
        self.session.rpc.request.side_effect = CodexRPCError("timeout")
        self.assertFalse(await self.attempt())
        self.session.set_state("idle")
        self.usage()
        self.now += 1800
        self.assertFalse(await self.attempt())
        self.session.rpc.request.assert_awaited_once()

    async def test_rejection_without_compact_lifecycle_rearms_on_real_work(self):
        self.usage()
        self.now += 1800
        self.session.rpc.request.side_effect = CodexRPCError("rejected")
        self.assertFalse(await self.attempt())
        self.session.rpc.request.side_effect = None
        self.event("turn/started", turn={"id":"ordinary"})
        self.event("item/completed", item={"type":"userMessage"}, turnId="ordinary")
        self.usage(70, tid="ordinary")
        self.session.set_state("idle")
        self.now += 1800
        self.assertTrue(await self.attempt())

    async def test_mixed_turn_can_report_fresh_usage_after_native_compact(self):
        self.event("turn/started",turn={"id":"mixed"})
        self.usage(90, tid="mixed")
        self.event("item/started",item={"type":"contextCompaction"},turnId="mixed")
        self.event("item/completed",item={"type":"contextCompaction"},turnId="mixed")
        self.usage(70, tid="mixed")  # standalone compact telemetry is not enough
        self.assertIsNone(self.session.idle_compact.usage)
        self.event("item/started",item={"type":"reasoning"},turnId="mixed")
        self.usage(80, tid="mixed")
        self.session.set_state("idle")
        self.now += 1800
        self.assertTrue(await self.attempt())

    async def test_late_token_event_from_consumed_or_other_turn_is_ignored(self):
        self.usage()
        self.now += 1800
        self.assertTrue(await self.attempt())
        self.event("turn/started",turn={"id":"ordinary"})
        self.event("item/started",item={"type":"agentMessage"},turnId="ordinary")
        self.usage(40,tid="ordinary")
        self.usage(99,tid="t1")
        self.assertEqual(self.session.idle_compact.usage,("ordinary",40,100))

    async def test_root_change_discards_previous_usage(self):
        self.usage()
        self.now += 1800
        self.session.thread_id = "new"
        self.session.set_state("idle")
        self.now += 1800
        self.assertFalse(await self.attempt())
