"""Isolated HTTP CLI authorization, ownership and configuration tests."""
import base64
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from agent_network.server import Config, create_app
from agent_network import cli
from auth_helpers import basic_headers


class HttpJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(Config(database=str(self.root/"db"), enable_local_jobs=True,
                                     wake_scan_seconds=.02, inactive_seconds=0, wake_cooldown_seconds=0))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.store = self.app.state.store
        self.owner = self.store.register("owner","dev","chatgpt")
        self.other = self.store.register("other","dev","codex")
        self.aid = self.owner["agent"]["agent_id"]
        self.other_id = self.other["agent"]["agent_id"]
        self.auth = basic_headers(self.app)
        self.secret = Path(self.app.state.admin_token_file).read_text().strip()
        self.marker = self.root/"marker"

    def payload(self, **kw):
        return {"agent_id":self.aid, "command":"touch marker", "cwd":str(self.root),
                "name":"test", "timeout":10, **kw}

    def post(self, op="run-job", body=None, headers=None):
        return self.client.post("/api/v1/dashboard/jobs/"+op,
                                content=json.dumps(self.payload() if body is None else body),
                                headers={"Content-Type":"application/json", **(self.auth if headers is None else headers)})

    def wait_job(self, jid):
        for _ in range(100):
            result=self.store.admin_get_job(self.aid,jid)
            if result["status"]!="running":
                return result
            time.sleep(.03)
        self.fail("Job did not finish")

    def test_only_admin_can_launch(self):
        for headers in ({}, {"X-Agent-Id":self.aid,"X-Agent-Token":self.owner["token"]},
                        {"Authorization":"Basic "+base64.b64encode(b"admin:wrong").decode()},
                        {"Authorization":"Basic "+base64.b64encode("admin:неверно".encode()).decode()}):
            self.assertEqual(self.post(headers=headers).status_code,401)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.store.jobs_for_owner(self.aid),[])

    def test_cross_origin_and_nonlocal_host_denied(self):
        self.assertEqual(self.post(headers={**self.auth,"Origin":"https://foreign.example"}).status_code,403)
        self.assertEqual(self.post(headers={**self.auth,"Sec-Fetch-Site":"cross-site"}).status_code,403)
        self.assertIn(self.post(headers={**self.auth,"Host":"foreign.example"}).status_code,(400,401))
        self.assertFalse(self.marker.exists())

    def test_invalid_requests_do_not_execute_or_echo_secret(self):
        for kw in ({"agent_id":"unknown"},{"token":"unexpected"},{"timeout":0},{"timeout":True},
                   {"timeout":"10"},{"timeout":-1},{"timeout":None},{"timeout":10**400},
                   {"cwd":"relative"},{"cwd":str(self.root/"missing")},{"name":self.secret},
                   {"command":"touch marker # "+self.secret},{"command":"touch marker\x00"},
                   {"name":"\ud800"},{"name":"x"*201},{"command":"x"*100001}):
            response=self.post(body=self.payload(**kw))
            self.assertIn(response.status_code,(400,404),str(kw.keys()))
            self.assertNotIn(self.secret,response.text)
        for raw in (b'{"timeout":NaN}',b'not json',b'['*2000,b' '* (1024*1024+1)):
            response=self.client.post("/api/v1/dashboard/jobs/run-job",content=raw,
                                      headers={**self.auth,"Content-Type":"application/json"})
            self.assertIn(response.status_code,(400,413))
        self.assertEqual(self.post("bogus").status_code,404)
        self.assertEqual(self.client.post("/api/v1/dashboard/jobs/run-job",data=self.payload(),
                                          headers=self.auth).status_code,415)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.store.jobs_for_owner(self.aid),[])

    def test_launch_notification_wake_and_owner_scope(self):
        before=self.store._agent(self.aid)["last_mcp_activity"]
        with self.client.websocket_connect("/api/v1/channels/ws",headers={"Host":"127.0.0.1:8787"}) as ws:
            ws.send_json({"type":"register","kind":"chatgpt","state":"idle",
                          "agent_id":self.aid,"token":self.owner["token"]})
            self.assertEqual(ws.receive_json()["type"],"registered")
            response=self.post()
            self.assertEqual(response.status_code,200,response.text)
            self.assertNotIn(self.secret,response.text)
            job=response.json()
            self.assertEqual(job["agent_id"],self.aid)
            final=self.wait_job(job["job_id"])
            self.assertEqual(final["status"],"succeeded")
            self.assertTrue(self.marker.exists())
            event=ws.receive_json()
            self.assertEqual(event["type"],"wake")
            self.assertEqual(event["pending_count"],1)
            self.assertNotIn(job["job_id"],json.dumps(event))
        self.assertEqual(self.store._agent(self.aid)["last_mcp_activity"],before)
        for op in ("get-job","cancel-job"):
            self.assertEqual(self.post(op,{"agent_id":self.other_id,"job_id":job["job_id"]}).status_code,404)
        self.assertEqual(self.post("get-job",{"agent_id":self.aid,"job_id":job["job_id"]}).json(),final)
        self.assertEqual(len(self.store.inbox(self.aid,self.owner["token"])),1)
        self.assertEqual(self.store.inbox(self.other_id,self.other["token"]),[])

    def test_disabled(self):
        app=create_app(Config(database=str(self.root/"disabled.db")))
        with TestClient(app,base_url="http://127.0.0.1:8787") as client:
            response=client.post("/api/v1/dashboard/jobs/run-job",
                                 headers=basic_headers(app),json=self.payload())
            self.assertEqual(response.status_code,403)
        self.assertFalse(self.marker.exists())


class CliConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.config=self.root/"cli.json"
        self.token=self.root/"admin-token"
        self.secret="test-secret-"+"x"*40
        self.token.write_text(self.secret)
        self.token.chmod(0o600)
        for key,value in (("CONFIG_FILE",self.config),("DEFAULT_TOKEN_FILE",self.token)):
            p=patch.object(cli,key,value)
            p.start()
            self.addCleanup(p.stop)

    def test_default_and_operator_config(self):
        self.assertEqual(cli.load_config(),(8787,self.secret))
        self.config.write_text(json.dumps({"port":9999,"admin_token_file":str(self.token)}))
        self.config.chmod(0o600)
        self.assertEqual(cli.load_config(),(9999,self.secret))

    def test_nonprivate_symlink_and_fifo_rejected(self):
        self.token.chmod(0o644)
        with self.assertRaises(ValueError):
            cli.load_config()
        self.token.chmod(0o600)
        link=self.root/"link"
        link.symlink_to(self.token)
        with self.assertRaises(OSError):
            cli.read_private_file(link)
        fifo=self.root/"fifo"
        os.mkfifo(fifo,0o600)
        with self.assertRaises(ValueError):
            cli.read_private_file(fifo)
        self.config.write_text("{}")
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            cli.load_config()

    def test_invalid_config(self):
        self.config.touch(mode=0o600)
        for config in ({"port":True},{"port":0},{"port":"8787"},{"url":"https://remote.example"},
                       {"admin_token_file":"relative"},{"admin_token_file":None}):
            self.config.write_text(json.dumps(config))
            with self.assertRaises((ValueError,TypeError)):
                cli.load_config()

    def test_job_commands_accept_schema_flags_and_legacy_positional_ids(self):
        for name in ("get-job","cancel-job"):
            for args in (["job-123"],["--job-id","job-123"]):
                self.assertEqual(cli.job_arguments(name,args),{"job_id":"job-123"})

    def test_no_redirect_or_proxy_and_no_raw_error_output(self):
        with patch("agent_network.cli.http.client.HTTPConnection") as factory:
            connection=factory.return_value
            response=connection.getresponse.return_value
            response.status=307
            with self.assertRaises(cli.JobRequestError) as error:
                cli.request_job(8787,self.secret,{"op":"get-job","agent_id":"a","job_id":"j"})
            self.assertNotIn(self.secret,str(error.exception))
            factory.assert_called_once_with("127.0.0.1",8787,timeout=15)
            connection.request.assert_called_once()
            connection.close.assert_called_once()
            response.read.assert_not_called()
