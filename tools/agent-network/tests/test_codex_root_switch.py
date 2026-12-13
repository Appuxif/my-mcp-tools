"""Root-switch CAS, guarded native UI, crash boundaries and recovery."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import uuid

from fastapi.testclient import TestClient
from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import unix_serve
from websockets.exceptions import ConnectionClosed

from agent_network.codex_proxy import (
    TuiProxy, Relay, Pending, SwitchRejected, root_start, title_start, RECOVERY_PROMPT,
)
from agent_network.codex_rpc import Session, CodexRPCError
from agent_network.codex_runtime import ManagedError, switch_binding
from agent_network.server import Config, create_app
from agent_network.store import InvalidAgentToken
from auth_helpers import basic_headers


def uid():
    return str(uuid.uuid4())


class BindingSwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(Config(database=str(Path(self.tmp.name) / "net.db")))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.store = self.app.state.store
        self.auth = basic_headers(self.app)
        self.a = self.store.register("Alpha", "developer", "codex", instructions="Fixture instructions")
        self.b = self.store.register("Beta", "reviewer", "codex")
        self.aid, self.bid = [x["agent"]["agent_id"] for x in (self.a,self.b)]
        self.lease = self.store.issue_codex_token(self.aid)
        self.peer = self.store.issue_codex_token(self.bid)
        self.old, self.new, self.foreign = uid(), uid(), uid()
        self.store.bind_codex_thread(self.aid,self.lease["token_id"],self.old,"/tmp")
        self.store.bind_codex_thread(self.bid,self.peer["token_id"],self.foreign,"/tmp")
        self.body = dict(agent_id=self.aid, token_id=self.lease["token_id"],
                         expected_generation=0,expected_thread_id=self.old,
                         thread_id=self.new,cwd="/tmp/new")
        self.url = "/api/v1/cli/codex/binding/switch"

    def tearDown(self):
        self.client.__exit__(None,None,None)
        self.tmp.cleanup()

    def post(self, **changes):
        return self.client.post(self.url, headers=self.auth, json={**self.body,**changes})

    def test_atomic_switch_preserves_work_context_inbox_and_other_agent(self):
        credential=(self.aid,self.lease["token"])
        task=self.store.update_task(*credential,"Current task","working")["task_id"]
        todo=self.store.add_todo(*credential,[{"title":"Verify"}])["items"][0]
        self.store.save_context(*credential,"saved fixture")
        message=self.store.send(self.bid,self.peer["token"],self.aid,"pending fixture")
        history=self.store.get_task_history(*credential,task)
        self.store.connect_channel(*credential,"codex","live","idle")
        result=self.post()
        self.assertEqual(result.status_code,200,result.text)
        state=result.json()
        self.assertEqual(state["generation"],1)
        self.assertEqual(state["binding"],{"thread_id":self.new,"cwd":"/tmp/new"})
        self.assertTrue(state["codex_recovery_pending"])
        self.assertTrue(state["connected"])
        self.assertEqual(state["codex_lease_id"],self.lease["token_id"])
        self.assertNotIn(self.lease["token"],result.text)
        self.assertEqual(self.store.read_context(*credential)["context"],"saved fixture")
        self.assertEqual(self.store.read_instructions(*credential)["instructions"],"Fixture instructions")
        self.assertEqual(self.store.get_task_history(*credential,task),history)
        self.assertEqual(self.store.list_todos(*credential)["items"],[todo])
        self.assertEqual(self.store.inbox(*credential)[0]["message_id"],message["message_id"])
        self.assertEqual(self.store.codex_binding(self.bid)["thread_id"],self.foreign)
        self.store.verify(self.bid,self.peer["token"])
        retired=self.store.db.execute("SELECT agent_id,active FROM agent_codex_threads WHERE thread_id=?",(self.old,)).fetchone()
        self.assertEqual(tuple(retired),(self.aid,0))
        self.assertFalse(self.store.mark_codex_recovered(self.aid,0,self.lease["token_id"]))
        self.assertTrue(self.store.mark_codex_recovered(self.aid,1,self.lease["token_id"]))
        self.assertFalse(self.store.runtime_snapshot(self.aid)["codex_recovery_pending"])

    def test_admin_and_exact_lease_generation_old_binding_required(self):
        before=self.store.runtime_snapshot(self.aid)
        self.assertEqual(self.client.post(self.url,json=self.body).status_code,401)
        self.assertEqual(self.client.post(self.url,headers={**self.auth,"Origin":"https://example.org"},json=self.body).status_code,403)
        self.assertEqual(self.post(token_id=self.peer["token_id"]).status_code,403)
        for changes in ({"expected_generation":1},{"expected_thread_id":uid()},
                        {"thread_id":self.foreign},{"thread_id":self.old},{"cwd":"relative"}):
            self.assertEqual(self.post(**changes).status_code,409,changes)
        self.assertEqual(self.post(expected_generation=True).status_code,400)
        self.assertEqual(self.store.runtime_snapshot(self.aid),before)
        self.assertEqual(self.post().status_code,200)
        self.assertEqual(self.post().status_code,409)
        self.assertEqual(self.post(expected_generation=1,expected_thread_id=self.new,thread_id=self.old).status_code,409)
        self.assertEqual(self.store.codex_binding(self.aid)["thread_id"],self.new)

    def test_concurrent_switch_single_winner_and_stale_lease_fenced(self):
        def run(tid):
            try:
                return self.store.switch_codex_binding(**{**self.body,"thread_id":tid})
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(run,[self.new,uid()]))
        winner=[r for r in results if r is not None]
        self.assertEqual(len(winner),1)
        self.assertEqual(self.store.codex_binding(self.aid),winner[0]["binding"])
        fresh=self.store.issue_codex_token(self.aid,expected_generation=1)
        self.assertEqual(fresh["binding"],winner[0]["binding"])
        with self.assertRaises(InvalidAgentToken):
            self.store.switch_codex_binding(**{**self.body,"expected_generation":1,
                "expected_thread_id":winner[0]["binding"]["thread_id"],"thread_id":uid()})
        self.assertTrue(self.store.runtime_snapshot(self.aid)["codex_recovery_pending"])

    def test_rollback_on_insert_failure_keeps_old_binding(self):
        with self.store.lock,self.store.db:
            self.store.db.execute("CREATE TRIGGER fail_new_root BEFORE INSERT ON agent_codex_threads "
                                  "BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.switch_codex_binding(**self.body)
        self.assertEqual(self.store.codex_binding(self.aid)["thread_id"],self.old)
        self.assertEqual(self.store.runtime_snapshot(self.aid)["generation"],0)
        self.assertFalse(self.store.runtime_snapshot(self.aid)["codex_recovery_pending"])

    def test_runtime_checks_response_not_just_http_success(self):
        result={"agent_id":self.aid,"kind":"codex","codex_lease_id":self.lease["token_id"],
                "generation":1,"codex_recovery_pending":True,
                "binding":{"thread_id":self.new,"cwd":"/tmp/new"}}
        args=(8787,self.aid,self.lease["token_id"],0,self.old,self.new,"/tmp/new")
        with patch("agent_network.codex_runtime.admin_request",return_value=result) as rpc:
            self.assertEqual(switch_binding(*args),1)
            rpc.assert_called_once_with(self.url,self.body,port=8787)
            rpc.return_value={**result,"generation":2}
            with self.assertRaises(ManagedError):
                switch_binding(*args)


class FakeSocket:
    def __init__(self, messages=()):
        self.messages=list(messages)
        self.sent=[]
        self.closed=False

    def __aiter__(self):
        async def iterate():
            for message in self.messages:
                yield json.dumps(message)
        return iterate()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self, **_):
        self.closed=True


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        self.old,self.new,self.child,self.foreign=uid(),uid(),uid(),uid()
        self.path=self.home/"new.jsonl"
        self.session=Session()
        self.session.thread_id=self.old
        self.session.cwd="/tmp/old"
        self.session.rpc=AsyncMock()
        self.session.rpc.closed=asyncio.Event()
        self.stop=asyncio.Event()
        self.spec={"port":8787,"agent_id":uid(),"generation":4,"codex_home":str(self.home)}
        self.token_id=uid()
        self.proxy=TuiProxy(self.session,self.spec,self.token_id,self.stop,"Managed fixture",self.home/"native.sock")
        self.front,self.back=FakeSocket(),FakeSocket()
        self.relay=Relay(self.proxy,self.front,self.back)
        self.relay.root_attached=True
        self.loaded=[self.old]
        self.states={}
        self.queues={}
        self.terminals={}
        self.goals={}
        self.calls=[]
        self.session.rpc.request.side_effect=self.rpc
        self.switch_msg={"id":1,"method":"thread/start","params":{"threadSource":"user","ephemeral":False}}
        self.new_response={"id":1,"result":{"thread":{"id":self.new,"cwd":"/tmp/new","path":str(self.path),
                    "ephemeral":False,"parentThreadId":None,"forkedFromId":None,"attachedToThreadId":None}}}

    async def rpc(self,method,params,**kwargs):
        self.calls.append((method,params))
        tid=params.get("threadId")
        if method=="thread/loaded/list":
            return {"data":self.loaded}
        if method=="thread/read":
            return {"thread":{"id":tid,"parentThreadId":self.old if tid==self.child else None,
                              "status":{"type":self.states.get(tid,"idle")}}}
        if method=="thread/queue/list":
            return {"data":self.queues.get(tid,[])}
        if method=="thread/backgroundTerminals/list":
            return {"data":self.terminals.get(tid,[])}
        if method=="thread/goal/get":
            return {"goal":self.goals.get(tid)}
        if method=="thread/name/set":
            self.path.write_text("fixture persistent transcript")
            return {}
        if method=="thread/resume":
            return {"thread":{"id":self.new,"cwd":"/tmp/new"}}
        if method=="thread/unsubscribe":
            return {"status":"unsubscribed"}
        if method=="turn/start":
            return {"turn":{"id":"fixture-recovery"}}
        raise AssertionError(method)

    async def exchange(self,msg):
        if msg["method"]=="thread/start":
            self.assertTrue(self.session.turn_lock.locked())
            self.assertEqual(self.session.state,"busy")
            self.assertEqual(msg["params"]["developerInstructions"],"Managed fixture")
            return self.new_response
        if msg["method"]=="thread/unsubscribe":
            self.assertIn(msg["params"]["threadId"],self.loaded)
            return {"id":msg["id"],"result":{"status":"unsubscribed"}}
        raise AssertionError(msg["method"])

    async def test_switch_requires_idle_and_no_pending_or_background_work(self):
        for setting in ("busy","queued","terminal","goal","pending"):
            with self.subTest(setting=setting):
                self.states.clear();self.queues.clear();self.terminals.clear();self.goals.clear();self.relay.pending.clear()
                self.loaded=[self.old,self.child]
                if setting=="busy": self.states[self.child]="active"
                elif setting=="queued": self.queues[self.old]=[{"id":"pending"}]
                elif setting=="terminal": self.terminals[self.child]=[{"id":"terminal"}]
                elif setting=="goal": self.goals[self.old]={"threadId":self.old,"status":"active"}
                else: self.relay.pending[9]=Pending("turn/start",self.old)
                self.relay.exchange=AsyncMock(side_effect=self.exchange)
                with patch("agent_network.codex_proxy.switch_binding") as commit:
                    await self.relay.switch(json.loads(json.dumps(self.switch_msg)))
                    self.relay.exchange.assert_not_called();commit.assert_not_called()
                self.assertIn("error",self.front.sent[-1])
                self.assertEqual(self.session.thread_id,self.old)
                self.assertFalse(self.stop.is_set())
                self.assertFalse(self.session.switching)

    async def test_materialize_commit_unsubscribe_recover_order(self):
        self.loaded=[self.old,self.child]
        self.relay.exchange=AsyncMock(side_effect=self.exchange)
        def commit(*args):
            self.assertTrue(self.path.is_file())
            self.assertEqual(self.session.thread_id,self.old)
            self.assertTrue(self.session.turn_lock.locked())
            self.assertEqual(args,(8787,self.spec["agent_id"],self.token_id,4,self.old,self.new,"/tmp/new"))
            return 5
        with patch("agent_network.codex_proxy.switch_binding",side_effect=commit), \
             patch("agent_network.codex_proxy.mark_recovery_accepted",return_value=True) as recovered:
            await self.relay.switch(self.switch_msg)
            recovered.assert_called_once_with(8787,self.spec["agent_id"],5,self.token_id)
        self.assertEqual(self.session.thread_id,self.new)
        self.assertEqual(self.session.cwd,"/tmp/new")
        self.assertEqual(self.spec["generation"],5)
        self.assertFalse(self.stop.is_set())
        self.assertEqual(self.front.sent[0],self.new_response)
        methods=[m for m,p in self.calls]
        self.assertLess(methods.index("thread/name/set"),methods.index("thread/resume"))
        self.assertLess(methods.index("thread/resume"),methods.index("thread/unsubscribe"))
        self.assertLess(methods.index("thread/unsubscribe"),methods.index("turn/start"))
        self.assertEqual({p["threadId"] for m,p in self.calls if m=="thread/unsubscribe"},{self.old,self.child})
        self.assertEqual({call.args[0]["params"]["threadId"] for call in self.relay.exchange.await_args_list
                          if call.args[0]["method"]=="thread/unsubscribe"},{self.old,self.child})
        self.assertEqual(self.calls[-1][1]["threadId"],self.new)
        self.assertEqual(self.calls[-1][1]["input"][0]["text"],RECOVERY_PROMPT)

    async def test_native_error_is_safe_but_uncertain_commit_fails_closed(self):
        self.relay.exchange=AsyncMock(return_value={"id":1,"error":{"code":-1,"message":"fixture"}})
        await self.relay.switch(json.loads(json.dumps(self.switch_msg)))
        self.assertFalse(self.stop.is_set())
        self.assertEqual(self.session.thread_id,self.old)
        self.relay.exchange=AsyncMock(side_effect=self.exchange)
        with patch("agent_network.codex_proxy.switch_binding",side_effect=OSError("unknown result")):
            await self.relay.switch(self.switch_msg)
        self.assertTrue(self.stop.is_set())
        self.assertTrue(self.front.closed)
        self.assertEqual(self.session.thread_id,self.old)
        self.assertTrue(self.path.is_file())
        self.assertNotIn("turn/start",[m for m,p in self.calls])

    async def test_failed_persistence_never_commits_or_starts_turn(self):
        self.relay.exchange=AsyncMock(side_effect=self.exchange)
        async def no_file(method,params,**kwargs):
            if method=="thread/name/set":
                return {}
            return await self.rpc(method,params,**kwargs)
        self.session.rpc.request.side_effect=no_file
        with patch("agent_network.codex_proxy.switch_binding") as commit:
            await self.relay.switch(self.switch_msg)
            commit.assert_not_called()
        self.assertTrue(self.stop.is_set())
        self.assertEqual(self.session.thread_id,self.old)

    async def test_failure_after_commit_keeps_new_root_pending(self):
        self.relay.exchange=AsyncMock(side_effect=self.exchange)
        async def no_unsubscribe(method,params,**kwargs):
            if method=="thread/unsubscribe":raise CodexRPCError("lost")
            return await self.rpc(method,params,**kwargs)
        self.session.rpc.request.side_effect=no_unsubscribe
        with patch("agent_network.codex_proxy.switch_binding",return_value=5), \
             patch("agent_network.codex_proxy.mark_recovery_accepted") as recovered:
            await self.relay.switch(self.switch_msg)
            recovered.assert_not_called()
        self.assertEqual(self.session.thread_id,self.new)
        self.assertEqual(self.spec["generation"],5)
        self.assertTrue(self.stop.is_set())

    async def test_disconnect_during_creation_stops_runtime(self):
        started=asyncio.Event()
        async def hang(_):
            started.set()
            await asyncio.Future()
        self.relay.exchange=hang
        task=asyncio.create_task(self.relay.switch(self.switch_msg))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(self.stop.is_set())
        self.assertFalse(self.session.switching)

    async def test_guard_auxiliary_and_subagent_without_rebinding(self):
        msgs=[
            {"id":1,"method":"thread/resume","params":{"threadId":self.foreign}},
            {"id":2,"method":"thread/fork","params":{"threadId":self.old,"threadSource":"user"}},
            {"id":3,"method":"thread/start","params":{"ephemeral":False}},
            {"id":4,"method":"thread/start","params":{"threadSource":"thread_title","ephemeral":True}},
            {"id":5,"method":"thread/resume","params":{"threadId":self.child}},
            {"id":6,"method":"turn/start","params":{"threadId":self.foreign}},
            {"id":7,"method":"thread/read","params":{"threadId":self.foreign}},
            {"id":8,"method":"thread/resume","params":{"threadId":self.old,"path":"/tmp/other"}},
            {"id":9,"method":"thread/resume","params":{"threadId":self.old}},
            {"id":"approval","result":{"decision":"decline"}},
            {"method":"initialized"},
        ]
        self.relay.front=FakeSocket(msgs)
        await self.relay.client()
        self.assertEqual([m["id"] for m in self.relay.front.sent],[1,2,3,6,8])
        self.assertEqual([m.get("id") for m in self.back.sent],[4,5,7,9,"approval",None])
        self.assertEqual(self.back.sent[3]["params"]["developerInstructions"],"Managed fixture")
        self.assertEqual(self.session.thread_id,self.old)
        title=uid()
        self.relay.back=FakeSocket([
            {"id":4,"result":{"thread":{"id":title,"ephemeral":True}}},
            {"method":"thread/started","params":{"thread":{"id":uid()}}},
        ])
        await self.relay.server()
        self.assertIn(title,self.relay.title_threads)
        self.assertEqual(self.session.thread_id,self.old)
        self.relay.front=FakeSocket([{"id":11,"method":"turn/start","params":{"threadId":title}}])
        await self.relay.client()
        self.assertEqual(self.relay.back.sent[0]["id"],11)

    async def test_missing_request_id_cannot_bypass_guard(self):
        self.relay.front=FakeSocket([{"method":"thread/start","params":{"threadSource":"user","ephemeral":False}}])
        with self.assertRaises(ValueError):
            await self.relay.client()
        self.assertEqual(self.back.sent,[])

    async def test_stale_read_from_previous_root_does_not_corrupt_state(self):
        async def delayed(*args,**kwargs):
            self.session.thread_id=self.new
            self.session.set_state("idle")
            raise CodexRPCError("old response")
        self.session.rpc.request.side_effect=delayed
        self.assertEqual(await self.session.refresh(),"idle")

    async def test_switch_source_is_explicit(self):
        self.assertTrue(root_start({"threadSource":"user","ephemeral":False}))
        self.assertFalse(root_start({"threadSource":"user","ephemeral":True}))
        self.assertFalse(root_start({"ephemeral":False}))
        self.assertTrue(title_start({"threadSource":"thread_title","ephemeral":True}))
        self.assertFalse(root_start({"threadSource":"thread_title","ephemeral":True}))


    async def test_recovery_does_not_accept_accidental_steer_but_queue_allowed(self):
        self.proxy.recovering=self.old
        self.states[self.old]="active"
        self.relay.front=FakeSocket([
            {"id":1,"method":"turn/start","params":{"threadId":self.old}},
            {"id":2,"method":"turn/steer","params":{"threadId":self.old}},
            {"id":3,"method":"thread/queue/add","params":{"threadId":self.old}},
        ])
        await self.relay.client()
        self.assertEqual([m["id"] for m in self.relay.front.sent],[1,2])
        self.assertEqual([m["id"] for m in self.back.sent],[3])
        self.states[self.old]="idle"
        self.relay.front=FakeSocket([{"id":4,"method":"turn/start","params":{"threadId":self.old}}])
        await self.relay.client()
        self.assertEqual(self.back.sent[-1]["id"],4)
        self.assertIsNone(self.proxy.recovering)

    async def test_other_rpc_response_is_not_interpreted_as_thread(self):
        self.relay.pending[1]=Pending("fixture/read")
        msg={"id":1,"result":["native","response"]}
        self.relay.back=FakeSocket([msg])
        await self.relay.server()
        self.assertEqual(self.front.sent,[msg])


    async def test_real_websocket_buffered_turn_cannot_escape_failed_switch(self):
        # Real WebSocket front, synthetic App Server. Queue the old-root
        # turn before the ambiguous CAS, then let Relay.run close normally.
        queued = asyncio.Event()
        finished = asyncio.Event()
        responses = asyncio.Queue()
        forwarded = []

        class Backend:
            def __aiter__(inner):
                return inner

            async def __anext__(inner):
                return await responses.get()

            async def send(inner, raw):
                msg = json.loads(raw)
                forwarded.append(msg)
                if msg.get("method") == "thread/start":
                    await queued.wait()
                    await responses.put(json.dumps(self.new_response))

        async def handle(front):
            relay = Relay(self.proxy, front, Backend())
            relay.root_attached = True
            try:
                await relay.run()
            except (ConnectionClosed, CodexRPCError):
                pass
            finally:
                finished.set()

        socket_path = str(self.home / "relay.sock")
        with patch("agent_network.codex_proxy.switch_binding", side_effect=OSError("lost CAS reply")) as commit:
            async with unix_serve(handle, socket_path, close_timeout=1):
                async with unix_connect(socket_path, uri="ws://localhost", proxy=None, close_timeout=1) as client:
                    await client.send(json.dumps(self.switch_msg))
                    await client.send(json.dumps({"id": 2, "method": "turn/start",
                                                  "params": {"threadId": self.old}}))
                    queued.set()
                    with self.assertRaises(ConnectionClosed) as closed:
                        await asyncio.wait_for(client.recv(), 5)
                    self.assertEqual(closed.exception.rcvd.code, 1011)
                    await asyncio.wait_for(finished.wait(), 5)
            commit.assert_called_once()
        self.assertTrue(self.stop.is_set())
        self.assertEqual([m["method"] for m in forwarded], ["thread/start"])
        self.assertEqual(self.session.thread_id, self.old)

    async def test_stop_while_awaiting_descendant_check_cannot_forward(self):
        async def stopping(tid):
            self.stop.set()
            return True

        self.proxy.descendant = stopping
        self.relay.front = FakeSocket([
            {"id": 1, "method": "turn/start", "params": {"threadId": self.child}},
            {"id": 2, "method": "turn/start", "params": {"threadId": self.old}},
        ])
        try:
            await self.relay.client()
        except CodexRPCError:
            pass
        self.assertEqual(self.back.sent, [])

    async def test_stopped_runtime_does_not_drain_approval_or_notification(self):
        self.stop.set()
        self.relay.front = FakeSocket([
            {"id": "approval", "result": {"decision": "accept"}},
            {"method": "initialized"},
            {"id": 2, "method": "turn/start", "params": {"threadId": self.old}},
        ])
        try:
            await self.relay.client()
        except CodexRPCError:
            pass
        self.assertEqual(self.back.sent, [])

    async def test_stop_while_refreshing_recovery_cannot_forward(self):
        self.proxy.recovering = self.old
        async def stopping():
            self.stop.set()
            return "idle"

        self.session.refresh = stopping
        self.relay.front = FakeSocket([
            {"id": 1, "method": "turn/start", "params": {"threadId": self.old}},
        ])
        try:
            await self.relay.client()
        except CodexRPCError:
            pass
        self.assertEqual(self.back.sent, [])
