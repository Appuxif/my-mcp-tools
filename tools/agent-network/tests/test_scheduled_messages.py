"""Durable scheduled delivery: no early visibility, owner scope and existing PUSH."""
import datetime
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from agent_network.server import Config, create_app
from agent_network.store import Store, MESSAGE_TTL_SECONDS
from auth_helpers import basic_headers


class ScheduledStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"scheduled.db"
        self.store = Store(self.path)
        a = self.store.register("Alice","dev","chatgpt")
        b = self.store.register("Bob","dev","codex")
        self.a = (a["agent"]["agent_id"],a["token"])
        self.b = (b["agent"]["agent_id"],b["token"])
        self.start = time.time()
        self.clock = patch("agent_network.store.now", return_value=self.start)
        self.now = self.clock.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.clock.stop)
        self.addCleanup(lambda:self.store.close())

    def advance(self, seconds):
        self.now.return_value = self.start+seconds

    def schedule(self, **kw):
        return self.store.send(*self.a,self.b[0],"check later",**kw)

    def test_visibility_delivery_and_ttl_from_planned_time(self):
        delay = 2*MESSAGE_TTL_SECONDS
        result = self.schedule(delay_seconds=delay,client_message_id="later")
        mid = result["message_id"]
        self.assertEqual(result["status"],"scheduled")
        self.assertEqual(result["deliver_at"],self.start+delay)
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(self.store.candidates(0,0),[])
        self.assertEqual(self.store.agent_hud_snapshot(*self.b)["recent"],[])
        self.assertEqual(self.store.agent_hud_snapshot(*self.a)["edges"],[])
        self.assertEqual(self.store.conversations(self.b[0])["items"],[])
        self.assertEqual(self.store.conversation_messages(self.a[0],self.b[0])["items"],[])
        with self.assertRaises(ValueError):
            self.store.agent_conversation_messages(*self.b,self.a[0])
        with self.assertRaises(ValueError):
            self.store.acknowledge(*self.b,mid)
        dash=self.store.dashboard_snapshot()
        self.assertEqual(dash["metrics"]["messages_24h"],0)
        self.assertEqual(dash["scheduled_messages"]["total"],1)
        self.assertEqual(self.store.list_scheduled_messages(*self.b),[])
        self.assertEqual(self.store.list_scheduled_messages(*self.a)[0]["message_id"],mid)
        self.advance(delay-1)
        self.assertEqual(self.store.prune_messages()["expired_messages"],0)
        # Close/reopen SQLite before delivery: schedule is durable.
        self.store.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.inbox(*self.b),[])
        self.advance(delay)
        candidates=self.store.candidates(0,0)
        self.assertEqual([c["agent_id"] for c in candidates],[self.b[0]])
        self.assertEqual(self.store.promote_scheduled(),0)
        inbox=self.store.inbox(*self.b)
        self.assertEqual(len(inbox),1)
        self.assertEqual(inbox[0]["message_id"],mid)
        self.assertEqual(inbox[0]["created_at"],result["deliver_at"])
        self.assertEqual(self.store.list_scheduled_messages(*self.a),[])
        self.assertEqual(self.store.dashboard_snapshot()["scheduled_messages"]["total"],0)
        self.store.acknowledge(*self.b,mid)
        self.advance(delay+MESSAGE_TTL_SECONDS-1)
        self.assertEqual(self.store.prune_messages()["expired_messages"],0)
        self.advance(delay+MESSAGE_TTL_SECONDS)
        self.assertEqual(self.store.prune_messages()["expired_messages"],1)

    def test_dedup_cancel_and_late_retries(self):
        first=self.schedule(delay_seconds=120,client_message_id="unique")
        self.advance(30)
        retry=self.schedule(delay_seconds=120,client_message_id="unique")
        self.assertTrue(retry["duplicate"])
        self.assertEqual(retry["deliver_at"],first["deliver_at"])
        with self.assertRaises(ValueError):
            self.schedule(delay_seconds=121,client_message_id="unique")
        with self.assertRaises(ValueError):
            self.schedule(client_message_id="unique")
        with self.assertRaises(ValueError):
            self.store.cancel_scheduled_message(first["message_id"],agent_id=self.b[0],token=self.b[1])
        cancelled=self.store.cancel_scheduled_message(first["message_id"],agent_id=self.a[0],token=self.a[1])
        self.assertEqual(cancelled["status"],"cancelled")
        self.assertEqual(self.store.cancel_scheduled_message(first["message_id"],agent_id=self.a[0],token=self.a[1]),cancelled)
        self.assertEqual(self.schedule(delay_seconds=120,client_message_id="unique")["status"],"cancelled")
        self.advance(121)
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(self.store.message_history()["total"],0)
        self.assertEqual(self.store.conversation_messages(self.a[0],self.b[0])["items"],[])

    def test_absolute_and_validation(self):
        due=datetime.datetime.fromtimestamp(self.start+60,datetime.timezone.utc).isoformat()
        first=self.schedule(deliver_at=due,client_message_id="absolute")
        self.assertAlmostEqual(first["deliver_at"],self.start+60,places=5)
        for args in ({"delay_seconds":0},{"delay_seconds":-1},{"delay_seconds":float("nan")},
                     {"delay_seconds":float("inf")},{"delay_seconds":31*MESSAGE_TTL_SECONDS},
                     {"deliver_at":"2027-01-01T12:00:00"},{"deliver_at":"bad"},
                     {"deliver_at":due,"delay_seconds":30}):
            with self.assertRaises(ValueError):
                self.schedule(**args)
        self.advance(61)
        self.assertEqual(self.schedule(deliver_at=due,client_message_id="absolute")["status"],"pending")
        with self.assertRaises(ValueError):
            self.schedule(deliver_at=due)
        with self.assertRaises(ValueError):
            self.store.cancel_scheduled_message(first["message_id"],agent_id=self.a[0],token=self.a[1])

    def test_downtime_past_ttl_and_self_reminder(self):
        result=self.store.send(*self.a,self.a[0],"self",delay_seconds=60)
        self.advance(60+MESSAGE_TTL_SECONDS+1)
        self.assertEqual(self.store.candidates(0,0),[])
        self.assertEqual(self.store.inbox(*self.a),[])
        self.assertEqual(self.store.prune_messages()["expired_messages"],1)
        self.assertEqual(self.store.list_scheduled_messages(*self.a),[])

    def test_revocation_blocks_delivery_and_owner_can_cancel(self):
        scheduled=self.schedule(delay_seconds=60)
        self.store.assign_teams(self.b[0],["Other"])
        with self.assertRaises(ValueError):
            self.schedule(delay_seconds=60)
        self.advance(60)
        self.assertEqual(self.store.candidates(0,0),[])
        self.assertEqual(self.store.inbox(*self.b),[])
        self.assertEqual(self.store.agent_conversations(*self.b)["items"],[])
        self.store.assign_teams(self.b[0],["default"])
        self.assertEqual(self.store.inbox(*self.b)[0]["message_id"],scheduled["message_id"])
        second=self.schedule(delay_seconds=60)
        self.store.assign_teams(self.b[0],["Other"])
        self.assertEqual(self.store.cancel_scheduled_message(second["message_id"],
            agent_id=self.a[0],token=self.a[1])["status"],"cancelled")

    def test_legacy_schema_migration_keeps_immediate_messages(self):
        import sqlite3
        mid=self.store.send(*self.a,self.b[0],"legacy",client_message_id="legacy")["message_id"]
        self.store.close()
        with sqlite3.connect(self.path) as db:
            # This fixture predates both scheduled messages and conversations.
            db.execute("DROP VIEW eligible_deliveries")
            db.execute("DROP VIEW delivery_messages")
            db.execute("DROP TRIGGER direct_receipt_insert")
            db.execute("DROP TRIGGER direct_receipt_update")
            db.execute("DROP TABLE message_receipts")
            db.execute("DROP INDEX message_sequence")
            db.execute("DROP INDEX conversation_message_time")
            db.execute("ALTER TABLE messages DROP COLUMN conversation_id")
            db.execute("ALTER TABLE messages DROP COLUMN sequence")
            db.execute("ALTER TABLE messages DROP COLUMN recipient_count")
            db.execute("ALTER TABLE messages DROP COLUMN group_acknowledged_count")
            db.execute("DROP TABLE conversation_members")
            db.execute("DROP TABLE conversations")
            db.execute("DELETE FROM migrations WHERE name IN ('conversations_v1','conversation_receipts_v2')")
            db.execute("DROP INDEX messages_scheduled_due")
            db.execute("ALTER TABLE messages DROP COLUMN deliver_at")
            db.execute("ALTER TABLE messages DROP COLUMN delay_seconds")
        self.store=Store(self.path)
        self.assertEqual(self.store.inbox(*self.b)[0]["message_id"],mid)
        self.assertEqual(self.store.send(*self.a,self.b[0],"legacy",client_message_id="legacy"),
                         {"message_id":mid,"duplicate":True})
        self.assertEqual(self.schedule(delay_seconds=60)["status"],"scheduled")

    def test_due_self_reminder_and_sender_cap(self):
        for i in range(100):
            self.store.send(*self.a,self.a[0],str(i),delay_seconds=60)
        with self.assertRaises(ValueError):
            self.schedule(delay_seconds=60)
        self.advance(60)
        self.assertEqual(len(self.store.inbox(*self.a,limit=100)),100)
        self.assertEqual(self.schedule(delay_seconds=60)["status"],"scheduled")


class ScheduledMCPTests(unittest.TestCase):
    def test_real_mcp_dashboard_and_websocket(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/"test.db"),wake_scan_seconds=.02,
                                  inactive_seconds=0,wake_cooldown_seconds=0))
            with TestClient(app,base_url="http://127.0.0.1:8787") as client:
                a=app.state.store.register("Alice","dev","chatgpt")
                b=app.state.store.register("Bob","dev","chatgpt")
                owner={"agent_id":a["agent"]["agent_id"],"token":a["token"]}
                recipient={"agent_id":b["agent"]["agent_id"],"token":b["token"]}
                headers={"Accept":"application/json, text/event-stream"}
                seq=0
                def tool(name,auth,**args):
                    nonlocal seq
                    seq+=1
                    response=client.post("/mcp",headers=headers,json={"jsonrpc":"2.0","id":seq,
                      "method":"tools/call","params":{"name":name,"arguments":{**auth,**args}}})
                    self.assertEqual(response.status_code,200,response.text)
                    result=response.json()["result"]
                    self.assertFalse(result.get("isError"),result)
                    content=result.get("structuredContent")
                    return content.get("result",content) if content is not None else json.loads(result["content"][0]["text"])
                future=tool("send_message",owner,to=recipient["agent_id"],text="future",delay_seconds=3600)
                self.assertEqual(future["status"],"scheduled")
                self.assertEqual(tool("list_scheduled_messages",owner)[0]["message_id"],future["message_id"])
                url="/api/v1/dashboard/scheduled-messages/"+future["message_id"]
                self.assertEqual(client.delete(url).status_code,401)
                self.assertEqual(client.delete(url,headers={**basic_headers(app),"Origin":"https://example.org"}).status_code,403)
                self.assertEqual(client.delete(url,headers=basic_headers(app)).json()["status"],"cancelled")
                cancel=tool("send_message",owner,to=recipient["agent_id"],text="cancel",delay_seconds=3600)
                self.assertEqual(tool("cancel_scheduled_message",owner,message_id=cancel["message_id"])["status"],"cancelled")
                due=tool("send_message",owner,to=recipient["agent_id"],text="wake",delay_seconds=.4)
                self.assertEqual(tool("get_messages",recipient),[])
                with client.websocket_connect("/api/v1/channels/ws",headers={"Host":"127.0.0.1:8787"}) as ws:
                    ws.send_json({"type":"register","kind":"chatgpt","state":"idle",**recipient})
                    self.assertEqual(ws.receive_json()["type"],"registered")
                    event=ws.receive_json()
                    self.assertEqual(event["type"],"wake")
                    self.assertEqual(event["pending_count"],1)
                    self.assertNotIn(due["message_id"],json.dumps(event))
                    self.assertEqual(tool("get_messages",recipient)[0]["message_id"],due["message_id"])
                    tool("ack_message",recipient,message_id=due["message_id"])
