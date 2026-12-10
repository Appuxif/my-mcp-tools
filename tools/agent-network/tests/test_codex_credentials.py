"""Admin-only, independently revocable credentials for managed Codex runtimes."""
import tempfile
from pathlib import Path
import unittest
import uuid

from fastapi.testclient import TestClient

from agent_network.server import Config, create_app
from agent_network.store import InvalidAgentToken
from auth_helpers import basic_headers


class ManagedCredentialsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(Config(database=str(Path(self.tmp.name) / "net.db")))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.auth = basic_headers(self.app)
        self.store = self.app.state.store
        self.a = self.store.register("alpha", "dev", "codex")
        self.b = self.store.register("beta", "dev", "codex")
        self.c = self.store.register("chat", "dev", "chatgpt")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    @staticmethod
    def aid(agent):
        return agent["agent"]["agent_id"]

    def issue(self, agent):
        r = self.client.post("/api/v1/cli/codex/credentials",
                             headers=self.auth, json={"agent_id": self.aid(agent)})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        return r.json()

    def test_admin_only_and_codex_only(self):
        url = "/api/v1/cli/codex/credentials"
        body = {"agent_id": self.aid(self.a)}
        self.assertEqual(self.client.post(url, json=body).status_code, 401)
        self.assertEqual(self.client.post(url, json=body, headers={
            "X-Agent-Id": self.aid(self.a), "X-Agent-Token": self.a["token"]
        }).status_code, 401)
        self.assertEqual(self.client.post(url, json=body, headers={
            **self.auth, "Origin": "https://example.org"
        }).status_code, 403)
        self.assertEqual(self.client.post(url, headers=self.auth, json={
            "agent_id": self.aid(self.c)
        }).status_code, 400)
        self.assertEqual(self.client.post(url, headers=self.auth, json={
            "agent_id": "missing"
        }).status_code, 404)

    def test_new_launch_replaces_only_its_own_managed_credential(self):
        a1, b1 = self.issue(self.a), self.issue(self.b)
        a2 = self.issue(self.a)
        self.assertNotEqual(a1["token"], a2["token"])
        self.assertNotEqual(a1["token_id"], a2["token_id"])
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(self.aid(self.a), a1["token"])
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(self.aid(self.b), a2["token"])
        self.store.verify(self.aid(self.a), self.a["token"])
        self.store.verify(self.aid(self.a), a2["token"])
        self.store.verify(self.aid(self.b), b1["token"])
        self.store.update_task(self.aid(self.a), a2["token"], "Managed work", "working")
        self.assertEqual(self.store._agent(self.aid(self.a))["current_task"], "Managed work")
        self.assertFalse(self.store.revoke_codex_token(self.aid(self.a), a1["token_id"]))
        self.store.verify(self.aid(self.a), a2["token"])
        r = self.client.post("/api/v1/cli/codex/credentials/revoke", headers=self.auth,
                             json={"agent_id": self.aid(self.a), "token_id": a2["token_id"]})
        self.assertEqual(r.json(), {"revoked": True})
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(self.aid(self.a), a2["token"])
        self.store.verify(self.aid(self.a), self.a["token"])
        self.store.verify(self.aid(self.b), b1["token"])
        self.assertNotIn(b1["token"], str([dict(r) for r in self.store.db.execute("SELECT * FROM agent_codex_tokens")]))
        self.assertNotIn(b1["token"], str(self.store.dashboard_snapshot()))

    def test_admin_rotation_and_deletion_revoke_runtime(self):
        lease = self.issue(self.a)
        self.store.rotate_agent_token(self.aid(self.a))
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(self.aid(self.a), lease["token"])
        self.issue(self.a)
        self.store.delete_agent(self.aid(self.a))
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM agent_codex_tokens WHERE agent_id=?", (self.aid(self.a),)
        ).fetchone()[0], 0)
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")), [])

    def test_persistent_bindings_reset_and_retired_owner(self):
        a,b=self.a,self.b
        aid,bid=self.aid(a),self.aid(b)
        lease=self.issue(a)
        peer=self.issue(b)
        tid=str(uuid.uuid4())
        bind={"agent_id":aid,"token_id":lease["token_id"],"thread_id":tid,"cwd":"/tmp"}
        url="/api/v1/cli/codex/binding"
        reset="/api/v1/cli/codex/binding/reset"
        self.assertEqual(self.client.post(url,json=bind).status_code,401)
        self.assertEqual(self.client.post(url,headers=self.auth,json=bind).json(),
                         {"thread_id":tid,"cwd":"/tmp"})
        self.assertEqual(self.client.get("/api/v1/cli/codex/agents").status_code,401)
        listed=self.client.get("/api/v1/cli/codex/agents",headers=self.auth).json()["items"]
        self.assertEqual({r["agent_id"] for r in listed},{aid,bid})
        self.assertNotIn(lease["token"],str(listed))
        fresh=self.issue(a)
        self.assertEqual(fresh["binding"],{"thread_id":tid,"cwd":"/tmp"})
        self.assertEqual(self.client.post(url,headers=self.auth,json=bind).status_code,403)
        foreign={**bind,"agent_id":bid,"token_id":peer["token_id"]}
        self.assertEqual(self.client.post(url,headers=self.auth,json=foreign).status_code,409)
        body={"agent_id":aid,"expected_thread_id":tid}
        self.store.connect_channel(aid,fresh["token"],"codex","running","idle")
        self.assertEqual(self.client.post(reset,headers=self.auth,json=body).status_code,409)
        self.store.disconnect_channel("running")
        self.assertEqual(self.client.post(reset,headers=self.auth,json=body).json(),{"reset":True})
        self.assertIsNone(self.store.codex_binding(aid))
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(aid,fresh["token"])
        self.store.verify(aid,a["token"])
        self.assertEqual(self.client.post(url,headers=self.auth,json=foreign).status_code,409)
        next_lease=self.issue(a)
        self.assertIsNone(next_lease["binding"])
        next_tid=str(uuid.uuid4())
        self.store.bind_codex_thread(aid,next_lease["token_id"],next_tid,"/tmp")
        self.assertFalse(self.store.reset_codex_binding(aid,tid))
        self.assertEqual(self.store.codex_binding(aid)["thread_id"],next_tid)
        self.store.delete_agent(aid)
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM agent_codex_threads WHERE agent_id=?",(aid,)).fetchone()[0],0)

    def test_replaced_runtime_cannot_claim_wake_before_next_heartbeat(self):
        aid=self.aid(self.a)
        first=self.issue(self.a)
        self.store.connect_channel(aid,first["token"],"codex","old-runtime","idle")
        self.store.connect_channel(aid,self.a["token"],"codex","primary","idle")
        self.store.send(self.aid(self.b),self.b["token"],aid,"wake")
        fresh=self.issue(self.a)
        self.assertEqual(self.store.claim_wake(aid,"old-runtime",0,0),0)
        self.assertEqual(self.store.claim_wake(aid,"primary",0,0),1)
        self.store.connect_channel(aid,fresh["token"],"codex","new-runtime","idle")
        self.assertFalse(self.store.revoke_codex_token(aid,first["token_id"]))
        self.assertEqual(self.store.claim_wake(aid,"new-runtime",0,0),1)
        self.assertTrue(self.store.revoke_codex_token(aid,fresh["token_id"]))
        self.assertEqual(self.store.claim_wake(aid,"new-runtime",0,0),0)
