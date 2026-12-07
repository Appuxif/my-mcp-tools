import asyncio
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import threading
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_network.server import Config, create_app
from auth_helpers import basic_headers


class JobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(Config(database=str(Path(self.tmp.name)/"jobs.db"),
                                     wake_scan_seconds=.02, inactive_seconds=0, wake_cooldown_seconds=0))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.store = self.app.state.store
        self.owner = self.store.register("owner","dev","chatgpt")
        self.other = self.store.register("other","dev","codex")
        self.aid = self.owner["agent"]["agent_id"]
        self.headers = {"X-Agent-Id":self.aid,"X-Agent-Token":self.owner["token"]}
        self.other_headers = {"X-Agent-Id":self.other["agent"]["agent_id"],"X-Agent-Token":self.other["token"]}

    def tearDown(self):
        self.client.__exit__(None,None,None)
        self.tmp.cleanup()

    def create(self):
        return self.store.register_job(self.aid,self.owner["token"],str(uuid.uuid4()),"test","local","/tmp/test.log")

    def test_atomic_notification_owner_scope_and_no_mcp_activity(self):
        before=self.store._agent(self.aid)["last_mcp_activity"]
        job=self.create()
        with self.assertRaises(PermissionError):
            self.store.get_job(self.other["agent"]["agent_id"],self.other["token"],job["job_id"])
        result=self.store.finish_job(job["job_id"],"succeeded",0)
        self.assertEqual(self.store.finish_job(job["job_id"],"failed",7),result)
        self.assertEqual(self.store._agent(self.aid)["last_mcp_activity"],before)
        self.assertEqual(self.store._agent(self.aid)["task_status"],"idle")
        self.assertIn(self.aid,[x["agent_id"] for x in self.store.candidates(0,0)])
        inbox=self.store.inbox(self.aid,self.owner["token"])
        self.assertEqual(len(inbox),1)
        self.assertEqual(inbox[0]["message_id"],result["notification_id"])
        self.assertIn(job["job_id"],inbox[0]["body"])
        self.assertNotIn(self.owner["token"],inbox[0]["body"])
        hud=self.client.get("/api/v1/agents/hud",headers=self.headers).json()
        self.assertEqual(hud["agents"][0]["jobs"][0]["status"],"succeeded")
        other=self.client.get("/api/v1/agents/hud",headers=self.other_headers).json()
        self.assertEqual(other["agents"][0]["jobs"],[])
        dash=self.client.get("/api/v1/dashboard",headers=basic_headers(self.app)).json()
        summary=next(a for a in dash["agents"] if a["agent_id"]==self.aid)
        self.assertEqual(summary["job_counts"],{"total":1,"running":0})
        self.assertNotIn("jobs",summary)
        history=self.client.get("/api/v1/dashboard/jobs",headers=basic_headers(self.app)).json()
        self.assertEqual(history["items"][0]["status"],"succeeded")

    def test_dashboard_job_history_paginates_all_and_owner(self):
        auth=basic_headers(self.app)
        url="/api/v1/dashboard/jobs"
        self.assertEqual(self.client.get(url).status_code,401)
        self.assertEqual(self.client.get(url,headers=self.headers).status_code,401)
        self.assertEqual(self.client.get(url,headers={**auth,"Origin":"https://evil.test"}).status_code,403)
        self.assertEqual(self.client.get(url,headers=auth,params={"page":0}).status_code,422)
        self.assertEqual(self.client.get(url,headers=auth,params={"page":1_000_000_001}).status_code,422)
        empty=self.client.get(url,headers=auth,params={"page":9}).json()
        self.assertEqual((empty["total"],empty["page"],empty["pages"],empty["items"]),(0,1,1,[]))
        # More than the old snapshot limit, with equal timestamps to test tie-breaking.
        stamp=time.time()
        other_id=self.other["agent"]["agent_id"]
        with self.store.lock,self.store.db:
            for i in range(205):
                self.store.db.execute(
                    "INSERT INTO command_jobs(job_id,agent_id,name,host,log_path,status,created_at,finished_at,exit_code) VALUES(?,?,?,?,?,?,?,?,?)",
                    (f"old-{i:03d}",self.aid,"old","local","/tmp/old.log","succeeded",stamp,stamp,0))
            self.store.db.execute(
                "INSERT INTO command_jobs(job_id,agent_id,name,host,log_path,status,created_at) VALUES(?,?,?,?,?,?,?)",
                ("active",other_id,"active","local","/tmp/active.log","running",stamp-100))
        result=self.client.get(url,headers=auth)
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.headers["cache-control"],"no-store")
        first=result.json()
        self.assertEqual((first["total"],first["running"],first["page_size"],first["pages"]),(206,1,10,21))
        self.assertEqual(first["items"][0]["job_id"],"active")
        self.assertEqual(first["items"][0]["agent_name"],"other")
        seen=[]
        for page in range(1,22):
            response=self.client.get(url,headers=auth,params={"page":page}).json()
            self.assertEqual(response["page"],page)
            self.assertLessEqual(len(response["items"]),10)
            seen.extend(j["job_id"] for j in response["items"])
        self.assertEqual(seen,["active"]+[f"old-{i:03d}" for i in reversed(range(205))])
        filtered=self.client.get(url,headers=auth,params={"agent_id":self.aid,"page":999}).json()
        self.assertEqual((filtered["total"],filtered["running"],filtered["page"],len(filtered["items"])),(205,0,21,5))
        self.assertTrue(all(j["agent_id"]==self.aid for j in filtered["items"]))
        unknown=self.client.get(url,headers=auth,params={"agent_id":"missing"}).json()
        self.assertEqual(unknown["items"],[])
        dashboard=self.client.get("/api/v1/dashboard",headers=auth).json()
        by_id={a["agent_id"]:a for a in dashboard["agents"]}
        self.assertEqual(by_id[self.aid]["job_counts"],{"total":205,"running":0})
        self.assertEqual(by_id[other_id]["job_counts"],{"total":1,"running":1})
        self.assertTrue(all("jobs" not in a for a in dashboard["agents"]))
        self.assertNotIn("/tmp/old.log",str(dashboard))
        self.assertNotIn(self.owner["token"],str(first))
        # Deleting history while on the last page clamps the next refresh.
        with self.store.lock,self.store.db:
            self.store.db.execute("DELETE FROM command_jobs WHERE agent_id=?",(self.aid,))
        refreshed=self.client.get(url,headers=auth,params={"page":21}).json()
        self.assertEqual((refreshed["total"],refreshed["page"],refreshed["pages"]),(1,1,1))

    def test_job_timeout_metadata_and_fixed_completion_time(self):
        job=self.store.register_job(self.aid,self.owner["token"],str(uuid.uuid4()),
                                    "timing","local","/tmp/test.log",120.5)
        self.assertTrue(job["timeout_known"])
        self.assertEqual(job["timeout_seconds"],120.5)
        self.assertAlmostEqual(job["deadline_at"]-job["created_at"],120.5)
        finished=self.store.finish_job(job["job_id"],"succeeded",0,
                                       finished_at=job["created_at"]+5)
        self.assertEqual(finished["finished_at"],job["created_at"]+5)
        self.assertEqual(finished["deadline_at"],job["deadline_at"])
        unlimited=self.create()
        self.assertTrue(unlimited["timeout_known"])
        self.assertIsNone(unlimited["timeout_seconds"])
        self.assertIsNone(unlimited["deadline_at"])
        msg=json.loads(self.store.inbox(self.aid,self.owner["token"])[0]["body"].splitlines()[1])
        self.assertEqual(msg["timeout_seconds"],120.5)
        self.assertEqual(msg["duration_seconds"],5)

    def test_existing_job_schema_migration(self):
        import sqlite3
        from agent_network.store import Store
        path=Path(self.tmp.name)/"legacy.db"
        with sqlite3.connect(path) as conn:
            conn.execute("""CREATE TABLE command_jobs (
              job_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              name TEXT NOT NULL, host TEXT NOT NULL, log_path TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'running', created_at REAL NOT NULL,
              finished_at REAL, exit_code INTEGER, notification_id TEXT)""")
            conn.execute("INSERT INTO command_jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                         ("legacy","previous-agent","old test","local","/tmp/old.log","succeeded",100,120,0,None))
        store=Store(path)
        try:
            old=store.jobs_for_owner("previous-agent")[0]
            self.assertFalse(old["timeout_known"])
            self.assertIsNone(old["timeout_seconds"])
            self.assertIsNone(old["deadline_at"])
            self.assertEqual(old["finished_at"],120)
        finally:
            store.close()

    def test_terminal_outcomes_and_restart_recovery(self):
        for status,code in [("failed",1),("cancelled",-15),("timed_out",-9)]:
            job=self.create()
            self.assertEqual(self.store.finish_job(job["job_id"],status,code)["status"],status)
        job=self.create()
        self.assertEqual(self.store.recover_jobs(),1)
        self.assertEqual(self.store.recover_jobs(),0)
        self.assertEqual(self.store.get_job(self.aid,self.owner["token"],job["job_id"])["status"],"lost")
        self.assertEqual(len(self.store.inbox(self.aid,self.owner["token"])),4)

    def test_job_completion_uses_existing_websocket_wake(self):
        job=self.create()
        self.store.finish_job(job["job_id"],"cancelled",-15)
        with self.client.websocket_connect("/api/v1/channels/ws",headers={"Host":"127.0.0.1:8787"}) as ws:
            ws.send_json({"type":"register","kind":"chatgpt","state":"idle",
                          "agent_id":self.aid,"token":self.owner["token"]})
            self.assertEqual(ws.receive_json()["type"],"registered")
            event=ws.receive_json()
            self.assertEqual(event["type"],"wake")
            self.assertEqual(event["pending_count"],1)
            self.assertNotIn(job["job_id"],json.dumps(event))
            ws.send_json({"type":"wake_result","wake_id":event["wake_id"],"status":"submitted"})


class JobClockTests(unittest.TestCase):
    def test_linux_timeout_clock_includes_suspend(self):
        from agent_network.job_runner import timeout_clock
        with patch("agent_network.job_runner.time.CLOCK_BOOTTIME", 7, create=True), \
             patch("agent_network.job_runner.time.clock_gettime", return_value=123.5) as clock:
            self.assertEqual(timeout_clock(),123.5)
            clock.assert_called_once_with(7)

    def test_timeout_clock_falls_back_without_boottime(self):
        from agent_network.job_runner import timeout_clock
        with patch("agent_network.job_runner.time") as clock:
            del clock.CLOCK_BOOTTIME
            clock.monotonic.return_value=42.0
            self.assertEqual(timeout_clock(),42.0)
            clock.monotonic.assert_called_once_with()
            clock.clock_gettime.assert_not_called()

    @unittest.skipUnless(os.name=="posix","POSIX process supervision")
    def test_job_expires_on_resume_without_remaining_awake_budget(self):
        from agent_network.job_runner import JobRunner
        from agent_network.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"jobs.db")
            runner=JobRunner(store,Path(tmp)/"logs")
            owner=store.register("clock-test","dev","codex")
            agent_id,token=owner["agent"]["agent_id"],owner["token"]
            # Simulate a host suspend while the subprocess is waiting.
            # Only the injected budget clock advances; no actual sleep or
            # process termination is necessary for this deterministic test.
            elapsed=[100.0]
            terminated=threading.Event()
            def wait_for_resume(timeout):
                self.assertGreater(timeout,0)
                self.assertLessEqual(timeout,.2)
                elapsed[0]+=600.0
                raise subprocess.TimeoutExpired("fake-child",timeout)
            try:
                with patch("agent_network.job_runner.timeout_clock",side_effect=lambda:elapsed[0]), \
                     patch("agent_network.job_runner.subprocess.Popen") as popen, \
                     patch.object(runner,"_terminate",side_effect=lambda process:(terminated.set(),-15)[1]) as terminate:
                    popen.return_value.wait.side_effect=wait_for_resume
                    job=runner.run(agent_id,token,"echo test",cwd=tmp,timeout=60)
                    self.assertTrue(terminated.wait(3),"Overdue job did not time out immediately after simulated resume")
                    runner.close()
                    final=store.get_job(agent_id,token,job["job_id"])
                    self.assertEqual(final["status"],"timed_out")
                    self.assertEqual(final["exit_code"],-15)
                    self.assertAlmostEqual(final["deadline_at"]-final["created_at"],60)
                    popen.return_value.wait.assert_called_once()
                    terminate.assert_called_once_with(popen.return_value)
                    inbox=store.inbox(agent_id,token)
                    self.assertEqual(len(inbox),1)
                    self.assertIn('"status": "timed_out"',inbox[0]["body"])
            finally:
                runner.close()
                store.close()


@unittest.skipUnless(os.name=="posix","POSIX process supervision")
class StdioJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_jobs_and_http_execution_denial(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            probe=socket.socket()
            probe.bind(("127.0.0.1",0))
            port=probe.getsockname()[1]
            probe.close()
            url=f"http://127.0.0.1:{port}"
            params=StdioServerParameters(command=sys.executable,
                args=["-u","-m","agent_network.stdio","--port",str(port),
                      "--db",str(Path(tmp)/"jobs.db"),"--enable-local-jobs"],
                env={"PYTHONPATH":str(root),"JOB_TEST_SECRET":"must-not-inherit",
                     "TELEGRAM_BOT_TOKEN":"","TELEGRAM_USER_ID":""})
            async with stdio_client(params) as (reader,writer):
                async with ClientSession(reader,writer) as session:
                    await session.initialize()
                    names={t.name for t in (await session.list_tools()).tools}
                    self.assertTrue({"get_job","cancel_job"}<=names)
                    self.assertNotIn("run_job",names)
                    self.assertEqual(len(names),19)
                    import base64
                    auth="Basic "+base64.b64encode(("admin:"+(Path(tmp)/"admin-token").read_text().strip()).encode()).decode()
                    async with httpx.AsyncClient(base_url=url,timeout=5) as http:
                        async def register(name):
                            response=await http.post("/api/v1/dashboard/agents",
                                headers={"Authorization":auth},
                                json={"name":name,"role":"test","kind":"codex","teams":["default"]})
                            self.assertEqual(response.status_code,200,response.text)
                            row=response.json()
                            return {"agent_id":row["agent"]["agent_id"],"token":row["token"]}
                        owner=await register("job-test")
                        other=await register("other-test")
                        async def tool(tool_name, credentials=owner, **args):
                            result=await session.call_tool(tool_name,{**credentials,**args})
                            self.assertFalse(result.is_error,str(result.content))
                            if result.structured_content is not None:
                                value=result.structured_content
                                return value.get("result",value)
                            return json.loads(result.content[0].text)
                        def command(code):
                            return shlex.join([sys.executable,"-c",code])
                        # Invoke the real system CLI with a single private operator config.
                        home = Path(tmp)/"cli-home"
                        config = home/".config"/"agent-network"/"cli.json"
                        config.parent.mkdir(parents=True)
                        config.write_text(json.dumps({"port":port,"admin_token_file":str(Path(tmp)/"admin-token")}))
                        config.chmod(0o600)
                        async def cli(*args, agent=owner):
                            process=await asyncio.create_subprocess_exec(
                                sys.executable,str(root/"agent-network-cli"),"--agent-id",agent["agent_id"],*args,
                                env={**os.environ,"HOME":str(home)},stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE)
                            stdout,stderr=await asyncio.wait_for(process.communicate(),10)
                            self.assertEqual(process.returncode,0,stderr.decode())
                            self.assertNotIn((Path(tmp)/"admin-token").read_text().strip().encode(),stdout)
                            return json.loads(stdout)
                        async def launch(code,**kw):
                            return await cli("run-job","--command",command(code),"--cwd",tmp,
                                             "--timeout",str(kw.get("timeout",600)),
                                             "--name",kw.get("name","test"))
                        ok=await launch("import os; print('OK'); assert 'JOB_TEST_SECRET' not in os.environ",name="success")
                        fail=await launch("raise SystemExit(7)",name="failure")
                        timeout=await launch("import time;time.sleep(60)",timeout=.2)
                        self.assertTrue(timeout["timeout_known"])
                        self.assertEqual(timeout["timeout_seconds"],.2)
                        self.assertAlmostEqual(timeout["deadline_at"]-timeout["created_at"],.2,places=5)
                        self.assertTrue(ok["timeout_known"])
                        self.assertEqual(ok["timeout_seconds"],600)
                        self.assertAlmostEqual(ok["deadline_at"]-ok["created_at"],600,places=5)
                        cancel=await launch("import time;time.sleep(60)")
                        denied=await session.call_tool("cancel_job",{**other,"job_id":cancel["job_id"]})
                        self.assertTrue(denied.is_error)
                        self.assertTrue((await cli("cancel-job",cancel["job_id"]))["cancellation_requested"])
                        native_cancel=await launch("import time;time.sleep(60)")
                        self.assertTrue((await tool("cancel_job",job_id=native_cancel["job_id"]))["cancellation_requested"])
                        self.assertEqual((await cli("get-job",ok["job_id"]))["job_id"],ok["job_id"])
                        async def wait_job(job):
                            deadline=time.monotonic()+10
                            while time.monotonic()<deadline:
                                result=await tool("get_job",job_id=job["job_id"])
                                if result["status"]!="running":
                                    return result
                                await asyncio.sleep(.05)
                            self.fail("Job failed to finish")
                        for job,status in [(ok,"succeeded"),(fail,"failed"),(timeout,"timed_out"),(cancel,"cancelled"),(native_cancel,"cancelled")]:
                            self.assertEqual((await wait_job(job))["status"],status)
                        self.assertEqual((await wait_job(fail))["exit_code"],7)
                        self.assertIn("OK",Path(ok["log_path"]).read_text())
                        inbox=await tool("get_messages")
                        self.assertEqual(len(inbox),5)
                        self.assertEqual(len({m["task_id"] for m in inbox}),5)
                        # Native MCP command launch is removed from both transports.
                        marker=Path(tmp)/"must-not-create"
                        headers={"Accept":"application/json, text/event-stream"}
                        result=await session.call_tool("run_job",{**owner,"command":f"touch {shlex.quote(str(marker))}"})
                        self.assertTrue(result.is_error)
                        response=await http.post("/mcp",headers=headers,json={
                            "jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                                "name":"run_job","arguments":{**owner,"command":f"touch {shlex.quote(str(marker))}"}}})
                        self.assertEqual(response.status_code,200,response.text)
                        self.assertTrue(response.json()["result"]["isError"],response.text)
                        self.assertFalse(marker.exists())
                        # Verify the actual dashboard audit API, including denied calls.
                        admin_headers={"Authorization":auth}
                        audit=[]
                        for page in range(1,11):
                            response=await http.get("/api/v1/dashboard/tool-history",
                                                    headers=admin_headers,params={"page":page})
                            self.assertEqual(response.status_code,200,response.text)
                            payload=response.json()
                            audit.extend(payload["items"])
                            if len(audit)>=payload["total"]:
                                break
                        for name in ("cli.run_job","cli.get_job","cli.cancel_job","get_job","cancel_job"):
                            self.assertTrue(any(r["tool_name"]==name and r["status"]=="ok"
                                                and r["agent_id"]==owner["agent_id"] for r in audit),name)
                        self.assertTrue(any(r["tool_name"]=="cancel_job" and r["status"]=="error"
                                            and r["agent_id"] is None for r in audit))
                        for row in audit:
                            if row["tool_name"] not in ("cli.run_job","cli.get_job","cli.cancel_job","get_job","cancel_job"):
                                continue
                            detail=await http.get(f'/api/v1/dashboard/tool-history/{row["id"]}',
                                                  headers=admin_headers)
                            self.assertEqual(detail.status_code,200,detail.text)
                            self.assertNotIn(owner["token"],detail.text)
                            self.assertNotIn(other["token"],detail.text)
                            args=detail.json()["arguments"]
                            self.assertNotIn("ctx",args)
                            if row["tool_name"].startswith("cli."):
                                self.assertNotIn("token",args)
                                self.assertNotIn("operator_token",args)
                                self.assertNotIn("command",args)
                            else:
                                self.assertEqual(args["token"],"[REDACTED]")
                        dash=await http.get("/api/v1/dashboard",headers=admin_headers)
                        self.assertEqual(dash.status_code,200,dash.text)
                        history=await http.get("/api/v1/dashboard/jobs",headers=admin_headers,
                                               params={"agent_id":owner["agent_id"]})
                        self.assertEqual(history.status_code,200,history.text)
                        jobs=history.json()["items"]
                        self.assertEqual({j["status"] for j in jobs},
                                         {"succeeded","failed","timed_out","cancelled"})
                        # Normal shutdown must cancel a running job and persist its final state.
                        long=await launch("import time;time.sleep(60)")
            from agent_network.store import Store
            store=Store(Path(tmp)/"jobs.db")
            try:
                self.assertEqual(store.get_job(owner["agent_id"],owner["token"],long["job_id"])["status"],"cancelled")
            finally:
                store.close()
