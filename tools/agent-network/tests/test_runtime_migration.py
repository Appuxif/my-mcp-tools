"""Runtime migration preserves durable work and fences old runtime credentials."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient

from agent_network.server import Config, create_app
from agent_network.store import InvalidAgentToken
from auth_helpers import basic_headers


CHAT = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000123"
OTHER = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000456"


class RuntimeMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(Config(database=str(Path(self.tmp.name) / "net.db")))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.store = self.app.state.store
        self.basic = basic_headers(self.app)
        self.extension = {
            "Origin": "chrome-extension://fixture",
            "X-Agent-Network-Admin-Token": Path(self.app.state.admin_token_file).read_text().strip(),
        }
        self.a = self.store.register("alpha", "developer", "chatgpt", instructions="Fixture instructions")
        self.aid = self.a["agent"]["agent_id"]
        self.b = self.store.register("beta", "reviewer", "chatgpt")
        self.bid = self.b["agent"]["agent_id"]
        self.chat = self.store.issue_chat_token(self.aid, CHAT)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def snapshot(self):
        return self.store.runtime_snapshot(self.aid)

    def codex(self, expected=None, status=200):
        body = {"agent_id": self.aid, "expected": self.snapshot() if expected is None else expected}
        r = self.client.post("/api/v1/cli/runtime/to-codex", headers=self.basic, json=body)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def chatgpt(self, url=CHAT, expected=None, status=200):
        r = self.client.post(f"/api/v1/admin/agents/{self.aid}/runtime/to-chatgpt",
            headers=self.extension, json={"expected": self.snapshot() if expected is None else expected,
                                           "chat_url": url})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_round_trip_keeps_identity_work_and_both_bindings(self):
        a = (self.aid, self.chat["token"])
        self.store.save_context(*a, "saved state")
        task = self.store.update_task(*a, "Implement", "working")["task_id"]
        todo = self.store.add_todo(*a, [{"title":"Tests"}])["items"][0]
        msg = self.store.send(self.bid, self.b["token"], self.aid, "pending fixture")
        events = self.store.get_task_history(*a, task)
        old = self.snapshot()
        result = self.codex()
        self.assertEqual(result["runtime"]["generation"], 1)
        self.assertEqual(result["runtime"]["chat_url"], CHAT)
        self.assertTrue(result["runtime"]["codex_recovery_pending"])
        self.assertNotIn("token", result)
        self.codex(expected=old, status=409)
        for token in (self.a["token"], self.chat["token"]):
            with self.assertRaises(InvalidAgentToken):
                self.store.verify(self.aid, token)
        lease = self.store.issue_codex_token(self.aid, expected_generation=1)
        c = (self.aid, lease["token"])
        tid = str(uuid.uuid4())
        self.store.bind_codex_thread(self.aid, lease["token_id"], tid, "/tmp")
        self.assertEqual(self.store.read_context(*c)["context"], "saved state")
        self.assertEqual(self.store.read_instructions(*c)["instructions"], "Fixture instructions")
        self.assertEqual(self.store.get_task_history(*c, task), events)
        self.assertEqual(self.store.list_todos(*c)["items"], [todo])
        self.assertEqual(self.store.inbox(*c)[0]["message_id"], msg["message_id"])
        self.store.complete_todo(*c, todo["todo_id"])
        self.assertTrue(self.store.mark_codex_recovered(self.aid, 1, lease["token_id"]))
        self.chatgpt(status=409)
        self.store.revoke_codex_token(self.aid, lease["token_id"])
        migrated = self.chatgpt()
        self.assertEqual(migrated["agent"]["agent_id"], self.aid)
        self.assertEqual(migrated["runtime"]["binding"], {"thread_id":tid,"cwd":"/tmp"})
        self.assertEqual(migrated["runtime"]["generation"], 2)
        new = (self.aid, migrated["token"])
        self.assertTrue(self.store.list_todos(*new)["items"][0]["done"])
        self.assertEqual(self.store.read_context(*new)["context"], "saved state")
        self.assertEqual(self.store.inbox(*new)[0]["message_id"], msg["message_id"])
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(self.aid, lease["token"])
        self.codex()
        fresh = self.store.issue_codex_token(self.aid, expected_generation=3)
        self.assertEqual(fresh["binding"], lease["binding"] or {"thread_id":tid,"cwd":"/tmp"})
        self.assertTrue(self.snapshot()["codex_recovery_pending"])
        with self.assertRaises(ValueError):
            self.store.issue_codex_token(self.aid, expected_generation=1)
        self.assertFalse(self.store.mark_codex_recovered(self.aid, 1, lease["token_id"]))
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")), [])

    def test_active_source_pending_transfer_and_stale_preview_refused(self):
        old = self.snapshot()
        self.store.connect_channel(self.aid, self.chat["token"], "chatgpt", "live", "busy")
        self.codex(expected=old, status=409)
        self.codex(status=409)
        self.store.disconnect_channel("live")
        prepared = self.store.prepare_chat_transfer(self.aid, self.chat["token_id"], CHAT, OTHER)
        self.codex(status=409)
        self.store.abort_chat_transfer(self.aid, prepared["transfer_id"])
        self.store.issue_chat_token(self.aid, CHAT, replace_existing=True)
        self.codex(expected=old, status=409)
        self.codex()

    def test_dormant_chat_and_occupied_destination(self):
        self.codex()
        with self.assertRaises(ValueError):
            self.store.issue_chat_token(self.bid, CHAT)
        self.store.issue_chat_token(self.bid, OTHER)
        before = self.snapshot()
        self.chatgpt(OTHER, status=409)
        self.assertEqual(self.snapshot(), before)
        self.chatgpt()

    def test_unbound_old_chat_reassigned_before_migration(self):
        self.store.revoke_chat_token(self.aid, self.chat["token_id"])
        self.store.issue_chat_token(self.bid, CHAT)
        self.codex()
        self.assertIsNone(self.snapshot()["chat_url"])
        self.chatgpt(OTHER)

    def test_concurrent_switch_and_transaction_failure(self):
        old = self.snapshot()
        def move(_):
            try:
                self.store.migrate_runtime(self.aid, "codex", old)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(move, range(16))), 1)
        state = self.snapshot()
        with patch.object(self.store, "_public", side_effect=RuntimeError("fixture rollback")):
            with self.assertRaises(RuntimeError):
                self.store.migrate_runtime(self.aid, "chatgpt", state, chat_url=CHAT)
        self.assertEqual(self.snapshot(), state)
        self.chatgpt()

    def test_admin_only_and_catalog_separation(self):
        url = "/api/v1/cli/runtime/to-codex"
        body = {"agent_id":self.aid,"expected":self.snapshot()}
        self.assertEqual(self.client.post(url,json=body).status_code,401)
        self.assertEqual(self.client.post(url,headers={**self.basic,"Origin":"https://example.org"},json=body).status_code,403)
        entries = self.client.get("/api/v1/cli/runtime/agents",headers=self.basic).json()["items"]
        self.assertEqual({e["agent_id"] for e in entries},{self.aid,self.bid})
        self.assertEqual(self.client.get("/api/v1/cli/codex/agents",headers=self.basic).json()["items"],[])
        self.assertNotIn(self.chat["token"],str(entries))
        self.codex()
        url=f"/api/v1/admin/agents/{self.aid}/runtime/to-chatgpt"
        body={"expected":self.snapshot(),"chat_url":CHAT}
        self.assertEqual(self.client.post(url,json=body).status_code,403)
        self.assertEqual(self.client.post(url,headers={**self.extension,"Origin":"https://example.org"},json=body).status_code,403)
        self.assertEqual(self.client.post(url,headers=self.extension,json={**body,"chat_url":"https://evil.test/c/12345678"}).status_code,400)
        self.chatgpt()

    def test_wrong_adapter_and_delayed_old_cleanup(self):
        self.codex()
        lease = self.store.issue_codex_token(self.aid, expected_generation=1)
        with self.assertRaises(InvalidAgentToken):
            self.store.connect_channel(self.aid,lease["token"],"chatgpt","wrong","idle")
        self.store.revoke_codex_token(self.aid,lease["token_id"])
        new = self.chatgpt()
        self.assertFalse(self.store.revoke_chat_token(self.aid,self.chat["token_id"]))
        self.assertFalse(self.store.revoke_codex_token(self.aid,lease["token_id"]))
        self.store.verify(self.aid,new["token"])


    def test_profile_authentication_and_write_linearize_before_migration(self):
        verified = threading.Event()
        release = threading.Event()
        attempt = threading.Event()
        original = self.store.verify
        before = self.snapshot()
        def verify(agent_id, token):
            row = original(agent_id, token)
            if threading.current_thread().name.startswith("profile"):
                # Catch verification outside the outer write lock directly,
                # without relying on scheduling or an induced deadlock.
                self.assertTrue(self.store.lock._is_owned())
                verified.set()
                self.assertTrue(release.wait(3))
            return row
        def move():
            attempt.set()
            return self.store.migrate_runtime(self.aid, "codex", before)
        with patch.object(self.store, "verify", side_effect=verify):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="profile") as writer, \
                 ThreadPoolExecutor(max_workers=1, thread_name_prefix="switch") as migrator:
                pending = writer.submit(self.store.update_profile, self.aid,
                                        self.chat["token"], role="Before migration")
                try:
                    self.assertTrue(verified.wait(3))
                    switched = migrator.submit(move)
                    self.assertTrue(attempt.wait(3))
                    self.assertFalse(switched.done())
                finally:
                    release.set()
                self.assertEqual(pending.result(timeout=3)["role"], "Before migration")
                self.assertEqual(switched.result(timeout=3)["runtime"]["kind"], "codex")
        response = self.client.post("/api/v1/agents/profile", json={
            "agent_id":self.aid,"token":self.chat["token"],"role":"Stale write"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.store._agent(self.aid)["role"],"Before migration")

    def test_stale_channel_events_do_not_touch_new_runtime(self):
        self.store.connect_channel(self.aid,self.chat["token"],"chatgpt","old","idle")
        self.store.disconnect_channel("old")
        self.codex()
        before = dict(self.store._agent(self.aid))
        self.store.update_channel("old","busy")
        self.store.channel_wake_result("old","socket_failed")
        after = dict(self.store._agent(self.aid))
        self.assertEqual(after["last_channel_activity"],before["last_channel_activity"])
        self.assertEqual(after["last_wake_result"],before["last_wake_result"])


class NativeJobLockOrderTests(unittest.TestCase):
    def test_native_cancel_preserves_runner_to_store_order(self):
        # Test the registered MCP handler, not an approximation of its audit
        # wrapper. Jobs are added to the shared CLI registry afterwards.
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(Config(database=str(Path(tmp)/"net.db"),enable_local_jobs=True))
            store, runner = app.state.store, app.state.job_runner
            try:
                agent = store.register("fixture","worker","chatgpt")
                aid, token = agent["agent"]["agent_id"], agent["token"]
                jid = str(uuid.uuid4())
                store.register_job(aid,token,jid,"fixture","local",str(Path(tmp)/"job.log"))
                handler = app.state.mcp._tool_manager.get_tool("cancel_job").fn
                ctx = SimpleNamespace(request_context=SimpleNamespace(request=None))
                original_cancel = runner.cancel
                original_verify = store.verify
                def cancel(*args, **kwargs):
                    self.assertFalse(store.lock._is_owned(),
                                     "Store lock acquired before runner lock")
                    return original_cancel(*args, **kwargs)
                def verify(*args, **kwargs):
                    self.assertTrue(runner.lock._is_owned())
                    self.assertTrue(store.lock._is_owned())
                    return original_verify(*args, **kwargs)
                with patch.object(runner,"cancel",side_effect=cancel), \
                     patch.object(store,"verify",side_effect=verify):
                    result = handler(aid,token,jid,ctx)
                    self.assertFalse(result["cancellation_requested"])
                state = store.runtime_snapshot(aid)
                store.migrate_runtime(aid,"codex",state)
                with self.assertRaises(Exception) as error:
                    handler(aid,token,jid,ctx)
                self.assertIn("Invalid agent token",str(error.exception))
            finally:
                runner.close()
                store.close()
