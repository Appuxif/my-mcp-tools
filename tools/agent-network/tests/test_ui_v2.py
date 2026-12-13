"""Read-only workspace and optional UI invalidation do not affect PUSH."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from agent_network.server import Broker, Config, create_app
from agent_network.store import Store, CHAT_TOKEN_IDLE_SECONDS, now
from agent_network.ui_revision import channel_revisions


class RevisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.a = self.store.register("Alpha", "Developer", "chatgpt")
        self.b = self.store.register("Beta", "Reviewer", "chatgpt")
        self.c = self.store.register("Codex", "Developer", "codex")
        self.aid, self.bid, self.cid = (r["agent"]["agent_id"] for r in (self.a,self.b,self.c))
        self.broker = Broker(self.store, Config())
        self.sockets = {}
        for channel, aid, record, kind in (("a",self.aid,self.a,"chatgpt"),
            ("b",self.bid,self.b,"chatgpt"),("c",self.cid,self.c,"codex")):
            self.store.connect_channel(aid,record["token"],kind,channel,"idle")
            ws = AsyncMock()
            self.sockets[channel] = ws
            self.broker.connections[channel] = (aid,kind,ws)
            self.broker.subscribe_ui(channel,aid,record["token"])

    async def asyncTearDown(self):
        self.store.close()

    async def test_own_revision_only_and_legacy_unchanged(self):
        self.assertEqual(set(self.broker.ui_revisions),{"a","b"})
        await self.broker.dispatch_ui_changes()
        self.sockets["a"].send_json.assert_not_called()
        self.store.update_task(self.aid,self.a["token"],"Develop","working")
        self.store.add_todo(self.aid,self.a["token"],[{"title":"First"}])
        await self.broker.dispatch_ui_changes()
        self.sockets["a"].send_json.assert_awaited_once_with({"type":"ui_changed"})
        self.sockets["b"].send_json.assert_not_called()
        self.sockets["c"].send_json.assert_not_called()
        self.sockets["a"].reset_mock()
        self.store.update_channel("a","idle") # heartbeat only
        self.store.touch_mcp(self.aid,self.a["token"]) # normal activity does not flood UI
        await self.broker.dispatch_ui_changes()
        self.sockets["a"].send_json.assert_not_called()
        self.store.send(self.aid,self.a["token"],self.bid,"private fixture")
        await self.broker.dispatch_ui_changes()
        self.sockets["a"].send_json.assert_awaited_once_with({"type":"ui_changed"})
        self.sockets["b"].send_json.assert_awaited_once_with({"type":"ui_changed"})

    async def test_disconnected_and_unsubscribed_channels_never_get_hint(self):
        self.broker.ui_revisions.pop("b")
        self.store.disconnect_channel("a")
        before=self.store.runtime_snapshot(self.aid)
        self.store.migrate_runtime(self.aid,"codex",before)
        self.store.update_task(self.bid,self.b["token"],"Review","working")
        await self.broker.dispatch_ui_changes()
        self.assertEqual(self.broker.ui_revisions,{})
        for ws in self.sockets.values():ws.send_json.assert_not_called()

    async def test_revision_rollback_and_bad_socket_do_not_repeat_hint(self):
        before=channel_revisions(self.store,{"a":self.broker.ui_revisions["a"]})
        with self.assertRaises(RuntimeError):
            with self.store.lock,self.store.db:
                self.store.db.execute("UPDATE agents SET current_task='rolled back' WHERE agent_id=?",(self.aid,))
                raise RuntimeError("rollback fixture")
        self.assertEqual(channel_revisions(self.store,{"a":self.broker.ui_revisions["a"]}),before)
        self.store.update_task(self.aid,self.a["token"],"Develop","working")
        self.sockets["a"].send_json.side_effect=OSError("offline fixture")
        await self.broker.dispatch_ui_changes()
        self.assertNotIn("a",self.broker.ui_revisions)
        self.assertIn("a",self.broker.connections)
        self.sockets["a"].send_json.assert_awaited_once()

    async def test_job_and_todo_revisions_are_transactional(self):
        token=self.a["token"]
        self.store.update_task(self.aid,token,"Develop","working")
        todo=self.store.add_todo(self.aid,token,[{"title":"Tests"}])["items"][0]
        before=channel_revisions(self.store,{"a":self.broker.ui_revisions["a"]})["a"]
        self.store.complete_todo(self.aid,token,todo["todo_id"])
        self.assertGreater(channel_revisions(self.store,{"a":self.broker.ui_revisions["a"]})["a"],before)
        before=channel_revisions(self.store,{"a":self.broker.ui_revisions["a"]})["a"]
        self.store.register_job(self.aid,token,"fixture-job","Run tests","local","/tmp/fixture")
        self.assertGreater(channel_revisions(self.store,{"a":self.broker.ui_revisions["a"]})["a"],before)
        self.store.delete_agent(self.cid)
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])


    def scoped_socket(self, channel, credential):
        self.store.connect_channel(self.aid,credential["token"],"chatgpt",channel,"idle")
        ws=AsyncMock()
        self.broker.connections[channel]=(self.aid,"chatgpt",ws)
        self.broker.subscribe_ui(channel,self.aid,credential["token"])
        return ws

    async def test_replaced_and_revoked_scoped_socket_never_gets_new_hint(self):
        url="https://chatgpt.com/c/00000000-0000-0000-0000-000000000001"
        old=self.store.issue_chat_token(self.aid,url)
        old_ws=self.scoped_socket("old",old)
        new=self.store.issue_chat_token(self.aid,url,replace_existing=True)
        new_ws=self.scoped_socket("new",new)
        self.store.update_task(self.aid,new["token"],"Next task","working")
        await self.broker.dispatch_ui_changes()
        old_ws.send_json.assert_not_called()
        new_ws.send_json.assert_awaited_once_with({"type":"ui_changed"})
        self.assertNotIn("old",self.broker.ui_revisions)
        self.assertIn("old",self.broker.connections)
        self.assertTrue(self.store.revoke_chat_token(self.aid,new["token_id"]))
        self.store.update_task(self.aid,self.a["token"],"After revoke","working")
        await self.broker.dispatch_ui_changes()
        new_ws.send_json.assert_awaited_once()
        self.assertNotIn("new",self.broker.ui_revisions)

    async def test_revocation_between_scan_and_send_is_rechecked(self):
        scoped=self.store.issue_chat_token(self.aid,"https://chatgpt.com/c/00000000-0000-0000-0000-000000000001")
        ws=self.scoped_socket("scoped",scoped)
        self.store.update_task(self.aid,self.a["token"],"Changed","working")
        first=True
        def scan(store, subscriptions):
            nonlocal first
            result=channel_revisions(store,subscriptions)
            if first:
                first=False
                self.store.revoke_chat_token(self.aid,scoped["token_id"])
            return result
        async def send(frame):
            self.assertFalse(self.store.lock._is_owned())
            self.assertEqual(frame,{"type":"ui_changed"})
        self.sockets["a"].send_json.side_effect=send
        with patch("agent_network.server.channel_revisions",side_effect=scan):
            await self.broker.dispatch_ui_changes()
        ws.send_json.assert_not_called()
        self.assertNotIn("scoped",self.broker.ui_revisions)
        self.sockets["a"].send_json.assert_awaited_once()

    async def test_primary_rotation_removes_all_old_ui_subscriptions(self):
        scoped=self.store.issue_chat_token(self.aid,"https://chatgpt.com/c/00000000-0000-0000-0000-000000000001")
        ws=self.scoped_socket("scoped",scoped)
        rotated=self.store.rotate_agent_token(self.aid)
        self.store.update_task(self.aid,rotated["token"],"Rotated","working")
        await self.broker.dispatch_ui_changes()
        self.sockets["a"].send_json.assert_not_called()
        ws.send_json.assert_not_called()
        self.assertNotIn("a",self.broker.ui_revisions)
        self.assertNotIn("scoped",self.broker.ui_revisions)
        self.assertIn("b",self.broker.ui_revisions)

    async def test_ui_hints_do_not_renew_scoped_lease_and_expiry_removes_it(self):
        scoped=self.store.issue_chat_token(self.aid,"https://chatgpt.com/c/00000000-0000-0000-0000-000000000001")
        ws=self.scoped_socket("scoped",scoped)
        def last_used():
            return self.store.db.execute(
                "SELECT last_used_at FROM agent_chat_tokens WHERE token_id=?",
                (scoped["token_id"],)).fetchone()[0]
        stamp=last_used()
        self.store.update_task(self.aid,self.a["token"],"New task","working")
        await self.broker.dispatch_ui_changes()
        ws.send_json.assert_awaited_once_with({"type":"ui_changed"})
        self.assertEqual(last_used(),stamp)
        with self.store.lock,self.store.db:
            self.store.db.execute("UPDATE agent_chat_tokens SET last_used_at=? WHERE token_id=?",
                                  (now()-CHAT_TOKEN_IDLE_SECONDS-1,scoped["token_id"]))
        self.store.update_task(self.aid,self.a["token"],"After expiry","working")
        await self.broker.dispatch_ui_changes()
        ws.send_json.assert_awaited_once()
        self.assertNotIn("scoped",self.broker.ui_revisions)
        self.assertIn("scoped",self.broker.connections)


class WorkspaceApiTests(unittest.TestCase):
    def test_admin_only_summaries_no_body_credentials_or_log_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/"net.db")))
            with TestClient(app,base_url="http://127.0.0.1:8787") as client:
                store=app.state.store
                secret=Path(app.state.admin_token_file).read_text().strip()
                headers={"Origin":"chrome-extension://fixture","X-Agent-Network-Admin-Token":secret}
                a=store.register("Alpha","Developer","chatgpt")
                b=store.register("Beta","Reviewer","codex")
                aid,bid=a["agent"]["agent_id"],b["agent"]["agent_id"]
                store.update_task(aid,a["token"],"Develop","working")
                store.add_todo(aid,a["token"],[{"title":"Tests"}])
                store.register_job(aid,a["token"],"fixture-job","Run tests","local","/tmp/PRIVATE_FIXTURE_PATH")
                store.send(bid,b["token"],aid,"PRIVATE_FIXTURE_MESSAGE")
                before=store._agent(aid)["last_mcp_activity"]
                for url in ("/api/v1/admin/ui-overview",f"/api/v1/admin/ui-tasks/{aid}"):
                    self.assertEqual(client.get(url).status_code,403)
                    self.assertEqual(client.get(url,headers={**headers,"Origin":"https://example.test"}).status_code,403)
                    res=client.get(url,headers=headers)
                    self.assertEqual(res.status_code,200,res.text)
                    for value in (secret,a["token"],b["token"],"PRIVATE_FIXTURE_PATH","PRIVATE_FIXTURE_MESSAGE","token_hash"):
                        self.assertNotIn(value,res.text)
                    self.assertEqual(res.headers["cache-control"],"no-store")
                overview=client.get("/api/v1/admin/ui-overview",headers=headers).json()
                item=next(i for i in overview["items"] if i["agent_id"]==aid)
                self.assertEqual((item["task"],item["todo_total"],item["todo_done"],item["running_jobs"]),("Develop",1,0,1))
                tasks=client.get(f"/api/v1/admin/ui-tasks/{aid}",headers=headers).json()
                self.assertEqual(tasks["items"][0]["task"],"Develop")
                self.assertEqual(store._agent(aid)["last_mcp_activity"],before)
                self.assertEqual(client.get("/api/v1/admin/ui-tasks/missing",headers=headers).status_code,404)


class NegotiationTests(unittest.TestCase):
    def test_actual_websocket_opt_in_delivers_only_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/"net.db"),wake_scan_seconds=.03))
            with TestClient(app,base_url="http://127.0.0.1:8787") as client:
                store=app.state.store
                a=store.register("Alpha","Developer","chatgpt")
                b=store.register("Beta","Reviewer","chatgpt")
                aid,bid=a["agent"]["agent_id"],b["agent"]["agent_id"]
                with client.websocket_connect("/api/v1/channels/ws",headers={"Host":"127.0.0.1:8787","Origin":"chrome-extension://fixture"}) as old:
                    old.send_json({"type":"register","agent_id":bid,"token":b["token"],"kind":"chatgpt","state":"idle"})
                    legacy=old.receive_json()
                    with client.websocket_connect("/api/v1/channels/ws",headers={"Host":"127.0.0.1:8787","Origin":"chrome-extension://fixture"}) as ws:
                        ws.send_json({"type":"register","agent_id":aid,"token":a["token"],"kind":"chatgpt","state":"idle","ui_events":True})
                        registered=ws.receive_json()
                        self.assertEqual(registered["type"],"registered")
                        self.assertIn(registered["channel_id"],app.state.broker.ui_revisions)
                        self.assertNotIn(legacy["channel_id"],app.state.broker.ui_revisions)
                        store.update_task(aid,a["token"],"Synthetic task","working")
                        self.assertEqual(ws.receive_json(),{"type":"ui_changed"})
                        old.send_json({"type":"ping","state":"idle"})
                        self.assertEqual(old.receive_json(),{"type":"pong"})
