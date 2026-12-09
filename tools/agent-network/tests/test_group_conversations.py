"""Conversation migration, fanout, authorization, sequence and wake regressions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from agent_network.server import Broker, Config, create_app
from agent_network.store import Store, MESSAGE_TTL_SECONDS
from auth_helpers import basic_headers


class RoomTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "room.db"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.a, self.b, self.c, self.d = [
            self.register(name) for name in ("alpha", "beta", "charlie", "delta")
        ]
        self.hidden = self.register("hidden", teams=["Other"])
        self.stamp = time.time()
        self.clock = patch("agent_network.store.now", side_effect=lambda: self.stamp)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def register(self,name,teams=None):
        a=self.store.register(name,"test","other",teams=teams)
        return a["agent"]["agent_id"],a["token"]

    def room(self):
        return self.store.create_conversation(*self.a,"Design review",[self.b[0],self.c[0]])["conversation_id"]

    def send(self,who,cid,text,**kw):
        return self.store.send_conversation_message(*who,cid,text,**kw)

    def history(self,who,cid,**kw):
        return self.store.get_conversation_history(*who,cid,**kw)

    def test_direct_messages_use_one_room_and_legacy_ack_still_works(self):
        a=self.store.send(*self.a,self.b[0],"first",client_message_id="first")
        b=self.store.send(*self.b,self.a[0],"second")
        rooms=self.store.list_conversations(*self.a)["items"]
        self.assertEqual(len(rooms),1)
        cid=rooms[0]["conversation_id"]
        self.assertEqual(rooms[0]["kind"],"direct")
        self.assertEqual(self.store.list_conversations(*self.b)["items"][0]["conversation_id"],cid)
        self.assertEqual([r["message_id"] for r in self.history(self.a,cid)["items"]],[a["message_id"],b["message_id"]])
        self.assertEqual([r["sequence"] for r in self.history(self.a,cid)["items"]],[1,2])
        self.store.acknowledge(*self.b,a["message_id"])
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(self.history(self.b,cid)["items"][0]["status"],"acknowledged")
        duplicate=self.send(self.a,cid,"first",client_message_id="first")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["sequence"],1)
        self.assertEqual(self.send(self.a,cid,"third")["sequence"],3)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM conversations").fetchone()[0],1)

    def test_fanout_stores_body_once_and_ack_is_independent(self):
        cid=self.room()
        result=self.send(self.a,cid,"One shared message",task_id="review",client_message_id="retry")
        mid=result["message_id"]
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM messages").fetchone()[0],1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM message_receipts").fetchone()[0],2)
        for agent in (self.b,self.c):
            pending=self.store.inbox(*agent)
            self.assertEqual(len(pending),1)
            self.assertEqual(pending[0]["message_id"],mid)
            self.assertEqual(pending[0]["recipient_id"],agent[0])
            self.assertEqual(pending[0]["conversation_id"],cid)
            self.assertEqual(pending[0]["conversation_kind"],"group")
            self.assertEqual(pending[0]["conversation_name"],"Design review")
            self.assertEqual(pending[0]["sequence"],1)
            self.assertEqual(pending[0]["task_id"],"review")
        for agent in (self.a,self.d,self.hidden):
            self.assertEqual(self.store.inbox(*agent),[])
        self.assertEqual({r["agent_id"] for r in self.store.candidates(0,0)},{self.b[0],self.c[0]})
        self.store.acknowledge(*self.b,mid)
        self.store.acknowledge(*self.b,mid)
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(len(self.store.inbox(*self.c)),1)
        self.assertEqual(self.history(self.a,cid)["items"][0]["delivery_counts"],
                         {"total":2,"acknowledged":1,"pending":1,"withdrawn":0})
        self.assertEqual(self.history(self.b,cid)["items"][0]["status"],"acknowledged")
        self.assertEqual(self.history(self.c,cid)["items"][0]["status"],"pending")
        for agent in (self.a,self.d,self.hidden):
            with self.assertRaises(ValueError):
                self.store.acknowledge(*agent,mid)
        repeat=self.send(self.a,cid,"One shared message",task_id="review",client_message_id="retry")
        self.assertEqual(repeat["message_id"],mid)
        self.assertTrue(repeat["duplicate"])
        with self.assertRaises(ValueError):
            self.send(self.a,cid,"changed",client_message_id="retry")
        with self.assertRaises(ValueError):
            self.store.send(*self.a,self.a[0],"One shared message",task_id="review",client_message_id="retry")
        dash=self.store.dashboard_snapshot()
        self.assertEqual(dash["metrics"]["messages_total"],1)
        self.assertEqual(dash["metrics"]["pending_messages"],1)
        self.assertEqual(self.store.agent_hud_snapshot(*self.c)["agents"][0]["pending_messages"],1)
        sender_hud=self.store.agent_hud_snapshot(*self.a)
        self.assertEqual(sender_hud["group_activity"]["sent_count"],1)
        self.assertEqual(sender_hud["group_activity"]["last_outbound"]["message_id"],mid)
        recipient_hud=self.store.agent_hud_snapshot(*self.c)
        self.assertEqual(recipient_hud["group_activity"]["last_inbound"]["message_id"],mid)
        self.assertNotIn("One shared message",str(sender_hud))
        self.assertEqual(self.store.agent_hud_snapshot(*self.d)["group_activity"]["recent"],[])

    def test_withdrawn_deliveries_never_become_false_ack_or_requeued(self):
        cid=self.room()
        first=self.send(self.a,cid,"first")["message_id"]
        self.store.acknowledge(*self.b,first)
        self.store.leave_conversation(*self.c,cid)
        self.store.leave_conversation(*self.b,cid)
        item=self.history(self.a,cid)["items"][0]
        self.assertEqual(item["delivery_counts"],
                         {"total":2,"acknowledged":1,"pending":0,"withdrawn":1})
        self.assertEqual(item["status"],"withdrawn")
        self.assertEqual(self.store.agent_hud_snapshot(*self.a)["group_activity"]
                         ["last_outbound"]["status"],"withdrawn")
        self.send(self.a,cid,"only author remains")
        self.assertEqual(self.history(self.a,cid)["items"][-1]["status"],"no_recipients")
        self.store.invite_members(*self.a,cid,[self.b[0],self.c[0]])
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(self.store.inbox(*self.c),[])
        self.assertEqual(self.history(self.c,cid)["items"][0]["status"],"history")
        with self.assertRaises(ValueError):
            self.store.acknowledge(*self.c,first)
        self.store.delete_agent(self.c[0])
        self.assertEqual(self.history(self.a,cid)["items"][0]["delivery_counts"]["total"],2)

    def test_deleted_acknowledged_recipient_keeps_confirmation_after_restart(self):
        cid=self.room()
        mid=self.send(self.a,cid,"review")["message_id"]
        self.store.acknowledge(*self.b,mid)
        self.store.acknowledge(*self.b,mid)
        self.store.acknowledge(*self.c,mid)
        self.store.delete_agent(self.b[0])
        self.store.delete_agent(self.c[0])
        self.store.close()
        self.store=Store(self.path)
        item=self.history(self.a,cid)["items"][0]
        self.assertEqual(item["delivery_counts"],
                         {"total":2,"acknowledged":2,"pending":0,"withdrawn":0})
        self.assertEqual(item["status"],"acknowledged")
        self.assertEqual(self.store.agent_hud_snapshot(*self.a)["group_activity"]
                         ["last_outbound"]["status"],"acknowledged")
        self.assertEqual(self.store.db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_token_rotation_cannot_interleave_after_group_authentication(self):
        import threading
        cid=self.room()
        checked=threading.Event()
        resume=threading.Event()
        rotating=threading.Event()
        original=self.store._activity
        def pause_after_auth(*args,**kwargs):
            original(*args,**kwargs)
            checked.set()
            if not resume.wait(3):
                raise RuntimeError("test barrier timeout")
        def rotate():
            rotating.set()
            return self.store.rotate_agent_token(self.a[0])
        with patch.object(self.store,"_activity",side_effect=pause_after_auth):
            with ThreadPoolExecutor(max_workers=2) as pool:
                write=pool.submit(self.send,self.a,cid,"authorized before rotation")
                try:
                    self.assertTrue(checked.wait(2))
                    rotation=pool.submit(rotate)
                    self.assertTrue(rotating.wait(2))
                    self.assertFalse(rotation.done())
                    # The rotation cannot acquire Store.lock until the
                    # authenticated operation releases it.
                    acquired=self.store.lock.acquire(blocking=False)
                    if acquired:
                        self.store.lock.release()
                    self.assertFalse(acquired)
                finally:
                    resume.set()
                self.assertEqual(write.result(timeout=3)["sequence"],1)
                new=rotation.result(timeout=3)
        with self.assertRaises(PermissionError):
            self.send(self.a,cid,"stale token")
        self.assertEqual(len(self.history((self.a[0],new["token"]),cid)["items"]),1)

    def test_group_send_rollback_and_concurrent_idempotency(self):
        cid=self.room()
        with self.store.lock,self.store.db:
            self.store.db.execute("CREATE TEMP TRIGGER fail_receipt BEFORE INSERT ON message_receipts "
                                  "BEGIN SELECT RAISE(ABORT,'test delivery failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.send(self.a,cid,"must roll back",client_message_id="same")
        self.assertEqual(self.history(self.a,cid)["items"],[])
        self.assertEqual(self.store.get_conversation(*self.a,cid)["last_sequence"],0)
        with self.store.lock,self.store.db:
            self.store.db.execute("DROP TRIGGER fail_receipt")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda _:self.send(self.a,cid,"retry",client_message_id="same"),range(20)))
        self.assertEqual(len({r["message_id"] for r in results}),1)
        self.assertEqual(sum(not r["duplicate"] for r in results),1)
        self.assertEqual(self.store.get_conversation(*self.a,cid)["last_sequence"],1)
        self.assertEqual(len(self.store.inbox(*self.b)),1)
        self.assertEqual(len(self.store.inbox(*self.c)),1)

    def test_wake_rechecks_membership_ack_and_adapter_state(self):
        cid=self.room()
        mid=self.send(self.a,cid,"review")["message_id"]
        for who in (self.b,self.c):
            self.store.connect_channel(*who,"chatgpt","channel-"+who[0],"idle")
        self.assertEqual(len(self.store.candidates(0,0)),2)
        self.store.acknowledge(*self.b,mid)
        self.assertEqual(self.store.claim_wake(self.b[0],"channel-"+self.b[0],0,0),0)
        self.store.update_channel("channel-"+self.c[0],"busy")
        self.assertEqual(self.store.claim_wake(self.c[0],"channel-"+self.c[0],0,0),0)
        self.store.update_channel("channel-"+self.c[0],"idle")
        self.store.leave_conversation(*self.c,cid)
        self.assertEqual(self.store.claim_wake(self.c[0],"channel-"+self.c[0],0,0),0)

    def test_concurrent_free_speaking_and_sequence_pagination(self):
        cid=self.room()
        agents=[self.a,self.b,self.c]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda n:self.send(agents[n%3],cid,f"message {n}"),range(45)))
        self.assertEqual(sorted(r["sequence"] for r in results),list(range(1,46)))
        newest=self.history(self.a,cid,limit=10)
        self.assertEqual([x["sequence"] for x in newest["items"]],list(range(36,46)))
        self.assertTrue(newest["has_more"])
        self.send(self.b,cid,"new after first page")
        older=self.history(self.a,cid,before=newest["next_cursor"],limit=10)
        self.assertEqual([x["sequence"] for x in older["items"]],list(range(26,36)))
        for agent in agents:
            all_rows=self.history(agent,cid,after=0,limit=50)["items"]
            self.assertEqual([m["sequence"] for m in all_rows],list(range(1,47)))
            self.assertEqual([m["message_id"] for m in all_rows],
                             [m["message_id"] for m in self.history(self.a,cid,after=0,limit=50)["items"]])
        for args in ({"before":2,"after":1},{"limit":51},{"after":-1},{"after":2**100}):
            with self.assertRaises(ValueError):
                self.history(self.a,cid,**args)

    def test_membership_and_team_scope_revocation(self):
        cid=self.room()
        mid=self.send(self.a,cid,"prior")["message_id"]
        for outsider in (self.d,self.hidden):
            self.assertEqual(self.store.list_conversations(*outsider)["items"],[])
            for operation in (
                lambda:self.store.get_conversation(*outsider,cid),
                lambda:self.history(outsider,cid),
                lambda:self.send(outsider,cid,"not allowed"),
                lambda:self.store.invite_members(*outsider,cid,[self.a[0]]),
                lambda:self.store.leave_conversation(*outsider,cid),
            ):
                with self.assertRaisesRegex(ValueError,"Conversation not found"):
                    operation()
        # Failed multi-member invitation is atomic.
        with self.assertRaises(ValueError):
            self.store.invite_members(*self.b,cid,[self.d[0],self.hidden[0]])
        self.assertEqual(self.store.get_conversation(*self.a,cid)["member_count"],3)
        self.store.invite_members(*self.b,cid,[self.d[0],self.d[0]])
        self.assertEqual(self.store.get_conversation(*self.d,cid)["member_count"],4)
        self.assertEqual(self.store.inbox(*self.d),[])
        self.assertEqual(self.history(self.d,cid)["items"][0]["message_id"],mid)
        self.assertEqual(self.history(self.d,cid)["items"][0]["status"],"history")
        fresh=self.send(self.c,cid,"after invite")["message_id"]
        self.assertEqual(self.store.inbox(*self.d)[0]["message_id"],fresh)
        self.store.leave_conversation(*self.b,cid)
        self.assertEqual(self.store.inbox(*self.b),[])
        with self.assertRaises(ValueError):
            self.store.acknowledge(*self.b,mid)
        with self.assertRaises(ValueError):
            self.history(self.b,cid)
        self.store.assign_teams(self.d[0],["Other"])
        self.assertEqual(self.store.inbox(*self.d),[])
        self.store.assign_teams(self.d[0],["default"])
        self.assertEqual(self.store.list_conversations(*self.d)["items"],[])
        self.store.invite_members(*self.a,cid,[self.d[0]])
        self.assertEqual(self.store.inbox(*self.d),[])
        self.assertEqual(self.store.get_conversation(*self.a,cid)["member_count"],3)
        with self.assertRaises(PermissionError):
            self.store.get_conversation(self.a[0],"wrong",cid)

    def test_no_cross_team_bridge_via_multi_team_agent(self):
        self.store.assign_teams(self.a[0],["default","Other"])
        with self.assertRaisesRegex(ValueError,"one team"):
            self.store.create_conversation(*self.a,"bridge",[self.b[0],self.hidden[0]])
        cid=self.room()
        with self.assertRaises(ValueError):
            self.store.invite_members(*self.a,cid,[self.hidden[0]])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM conversations").fetchone()[0],1)

    def test_reopen_ttl_and_agent_deletion(self):
        cid=self.room()
        mid=self.send(self.a,cid,"durable")["message_id"]
        self.store.acknowledge(*self.b,mid)
        self.store.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(self.store.inbox(*self.c)[0]["message_id"],mid)
        self.stamp+=MESSAGE_TTL_SECONDS+1
        self.assertEqual(self.history(self.a,cid)["items"],[])
        self.assertEqual(self.store.inbox(*self.c),[])
        self.assertEqual(self.store.prune_messages()["expired_messages"],1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM message_receipts").fetchone()[0],0)
        self.assertEqual(self.send(self.c,cid,"next")["sequence"],2)
        # Direct room deletion removes both directions and receipts.
        self.store.send(*self.a,self.c[0],"direct")
        self.store.delete_agent(self.c[0])
        self.assertEqual(self.store.get_conversation(*self.a,cid)["member_count"],2)
        self.assertEqual(self.history(self.a,cid)["items"],[])
        self.assertEqual(self.store.db.execute("PRAGMA foreign_key_check").fetchall(),[])
        self.store.leave_conversation(*self.a,cid)
        self.store.leave_conversation(*self.b,cid)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM conversations").fetchone()[0],0)

    def test_scheduled_messages_sequence_on_delivery_and_self_reminder(self):
        delayed=self.store.send(*self.a,self.b[0],"later",delay_seconds=60)
        self.assertEqual(self.store.list_conversations(*self.b)["items"],[])
        first=self.store.send(*self.b,self.a[0],"now")
        cid=self.store.list_conversations(*self.a)["items"][0]["conversation_id"]
        self.assertEqual(self.history(self.b,cid)["items"][0]["message_id"],first["message_id"])
        self.stamp+=61
        self.assertEqual([m["message_id"] for m in self.history(self.b,cid)["items"]],
                         [first["message_id"],delayed["message_id"]])
        self.store.send(*self.a,self.a[0],"reminder")
        own=[r for r in self.store.list_conversations(*self.a)["items"] if r["member_count"]==1][0]
        self.assertEqual(own["kind"],"direct")
        self.assertEqual(self.history(self.a,own["conversation_id"])["items"][0]["body"],"reminder")

    def test_migrate_legacy_schema_with_pending_acknowledged_scheduled_and_cancelled(self):
        pending=self.store.send(*self.a,self.b[0],"unread",client_message_id="pending")
        acknowledged=self.store.send(*self.b,self.a[0],"seen",client_message_id="seen")
        self.store.acknowledge(*self.a,acknowledged["message_id"])
        scheduled=self.store.send(*self.a,self.b[0],"later",delay_seconds=60,client_message_id="scheduled")
        cancelled=self.store.send(*self.a,self.b[0],"cancelled",delay_seconds=120,client_message_id="cancelled")
        self.store.cancel_scheduled_message(cancelled["message_id"],agent_id=self.a[0],token=self.a[1])
        self.store.close()
        # Recreate the exact pre-conversation table shape, with all legacy
        # data and identities retained. No dependency on another checkout.
        with sqlite3.connect(self.path) as db:
            for sql in ("DROP VIEW eligible_deliveries","DROP VIEW delivery_messages",
                        "DROP TRIGGER direct_receipt_insert","DROP TRIGGER direct_receipt_update",
                        "DROP TABLE message_receipts","DROP INDEX message_sequence",
                        "DROP INDEX conversation_message_time","ALTER TABLE messages DROP COLUMN conversation_id",
                        "ALTER TABLE messages DROP COLUMN sequence","ALTER TABLE messages DROP COLUMN recipient_count","ALTER TABLE messages DROP COLUMN group_acknowledged_count",
                        "DROP TABLE conversation_members",
                        "DROP TABLE conversations","DELETE FROM migrations WHERE name IN ('conversations_v1','conversation_receipts_v2')"):
                db.execute(sql)
        self.store=Store(self.path)
        self.assertEqual(self.store.inbox(*self.a),[])
        self.assertEqual([m["message_id"] for m in self.store.inbox(*self.b)],[pending["message_id"]])
        cid=self.store.list_conversations(*self.a)["items"][0]["conversation_id"]
        page=self.history(self.a,cid)
        self.assertEqual([m["message_id"] for m in page["items"]],
                         [pending["message_id"],acknowledged["message_id"]])
        self.assertEqual(page["items"][1]["status"],"acknowledged")
        self.assertTrue(self.store.send(*self.a,self.b[0],"unread",client_message_id="pending")["duplicate"])
        self.assertTrue(self.store.send(*self.a,self.b[0],"later",delay_seconds=60,client_message_id="scheduled")["duplicate"])
        self.assertEqual(self.store.send(*self.a,self.b[0],"cancelled",delay_seconds=120,
                                         client_message_id="cancelled")["status"],"cancelled")
        self.store.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.list_conversations(*self.a)["items"][0]["conversation_id"],cid)
        self.stamp+=61
        self.assertEqual(self.history(self.b,cid)["items"][-1]["message_id"],scheduled["message_id"])
        self.assertEqual(self.history(self.b,cid)["items"][-1]["sequence"],3)
        self.assertEqual(self.store.db.execute("PRAGMA foreign_key_check").fetchall(),[])


class RoomHttpTests(unittest.TestCase):
    def test_cli_group_and_token_scoped_history_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/"db")))
            with TestClient(app,base_url="http://127.0.0.1:8787") as client:
                store=app.state.store
                agents=[store.register(name,"test","other") for name in ("a","b","c","d")]
                ids=[a["agent"]["agent_id"] for a in agents]
                auth=basic_headers(app)
                def cli(tool,args,agent=0):
                    r=client.post("/api/v1/cli/call",headers=auth,
                                  json={"agent_id":ids[agent],"tool":tool,"arguments":args})
                    self.assertEqual(r.status_code,200,r.text)
                    return r.json()
                def headers(n):
                    return {"X-Agent-Id":ids[n],"X-Agent-Token":agents[n]["token"]}
                cid=cli("create_conversation",{"name":"Team review","members":ids[1:3]})["conversation_id"]
                mid=cli("send_conversation_message",{"conversation_id":cid,"text":"group secret"})["message_id"]
                url="/api/v1/agents/conversations/"+cid+"/messages"
                for n in range(3):
                    peers=client.get("/api/v1/agents/conversations",headers=headers(n)).json()
                    self.assertEqual(peers["items"][0]["peer_kind"],"group")
                    self.assertEqual(peers["items"][0]["member_count"],3)
                    result=client.get(url,headers=headers(n))
                    self.assertEqual(result.status_code,200)
                    self.assertEqual(result.json()["items"][0]["message_id"],mid)
                self.assertEqual(client.get(url,headers=headers(3)).status_code,404)
                self.assertEqual(client.get(url,headers={"X-Agent-Id":ids[0],"X-Agent-Token":agents[3]["token"]}).status_code,403)
                self.assertEqual(client.get(url,headers=headers(1),params={"before":"foreign"}).status_code,400)
                admin=client.get(f"/api/v1/dashboard/conversations/{ids[1]}/{cid}/messages",headers=auth)
                self.assertEqual(admin.status_code,200)
                self.assertEqual(admin.json()["items"][0]["body"],"group secret")
                self.assertNotIn("group secret",client.get("/api/v1/dashboard",headers=auth).text)
                cli("ack_message",{"message_id":mid},agent=1)
                self.assertEqual(cli("get_messages",{},agent=1),[])
                self.assertEqual(len(cli("get_messages",{},agent=2)),1)


class RoomWakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_broker_wakes_each_idle_recipient_and_not_sender(self):
        store=Store(":memory:")
        self.addCleanup(store.close)
        identities=[store.register(n,"test","other") for n in ("a","b","c")]
        ids=[x["agent"]["agent_id"] for x in identities]
        aid=ids[0];token=identities[0]["token"]
        cid=store.create_conversation(aid,token,"Review",ids[1:])["conversation_id"]
        config=Config(database=":memory:",inactive_seconds=0,wake_cooldown_seconds=90)
        broker=Broker(store,config)
        sockets=[]
        for who,identity in zip(ids,identities):
            ch="channel-"+who
            store.connect_channel(who,identity["token"],"chatgpt",ch,"idle")
            ws=AsyncMock()
            sockets.append(ws)
            broker.connections[ch]=(who,"chatgpt",ws)
        mid=store.send_conversation_message(aid,token,cid,"review")["message_id"]
        await broker.dispatch_pending()
        self.assertEqual(sockets[0].send_json.await_count,0)
        for ws,who in zip(sockets[1:],ids[1:]):
            self.assertEqual(ws.send_json.await_count,1)
            message=ws.send_json.await_args.args[0]
            self.assertEqual(message["agent_id"],who)
            self.assertEqual(message["pending_count"],1)
            self.assertNotIn("review",str(message))
        await broker.dispatch_pending()
        self.assertEqual([s.send_json.await_count for s in sockets],[0,1,1])
        store.acknowledge(ids[1],identities[1]["token"],mid)
        self.assertEqual(store.inbox(ids[1],identities[1]["token"]),[])
        self.assertEqual(len(store.inbox(ids[2],identities[2]["token"])),1)

    async def test_slow_socket_does_not_block_other_group_members(self):
        store=Store(":memory:")
        self.addCleanup(store.close)
        identities=[store.register(n,"test","other") for n in ("a","b","c")]
        auth=[(x["agent"]["agent_id"],x["token"]) for x in identities]
        room=store.create_conversation(*auth[0],"Review",[a[0] for a in auth[1:]])["conversation_id"]
        broker=Broker(store,Config(database=":memory:",inactive_seconds=0,wake_cooldown_seconds=90))
        stalled=asyncio.Event()
        delivered=asyncio.Event()
        release=asyncio.Event()

        async def slow(_):
            stalled.set()
            await release.wait()
            raise OSError("socket disconnected")

        async def fast(_):
            delivered.set()

        sockets=[AsyncMock(side_effect=slow),AsyncMock(side_effect=fast)]
        from types import SimpleNamespace
        closes=[AsyncMock(),AsyncMock()]
        for who,socket,close in zip(auth[1:],sockets,closes):
            channel="channel-"+who[0]
            store.connect_channel(*who,"chatgpt",channel,"idle")
            broker.connections[channel]=(who[0],"chatgpt",SimpleNamespace(send_json=socket,close=close))
        store.send_conversation_message(*auth[0],room,"review")
        task=asyncio.create_task(broker.dispatch_pending())
        try:
            await asyncio.wait_for(stalled.wait(),1)
            await asyncio.wait_for(delivered.wait(),1)
            self.assertFalse(task.done())
        finally:
            release.set()
            await asyncio.wait_for(task,2)
        closes[0].assert_awaited_once_with(code=1011)
        closes[1].assert_not_awaited()
        self.assertNotIn("channel-"+auth[1][0],broker.connections)
        self.assertIn("channel-"+auth[2][0],broker.connections)
        self.assertEqual(len(store.inbox(*auth[1])),1)
        self.assertEqual(len(store.inbox(*auth[2])),1)
