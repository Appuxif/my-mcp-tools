"""Additive sequential Jobs, owner scoping and the existing local HTTP boundary."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import uuid

from fastapi.testclient import TestClient

from agent_network.server import Config, create_app
from agent_network.store import Store
from auth_helpers import basic_headers


@unittest.skipUnless(os.name == "posix", "POSIX process supervision")
class JobChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(Config(database=str(self.root / "db"), enable_local_jobs=True))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.store = self.app.state.store
        self.owner = self.store.register("chain-owner", "dev", "chatgpt")
        self.other = self.store.register("chain-other", "dev", "codex")
        self.aid = self.owner["agent"]["agent_id"]
        self.auth = basic_headers(self.app)
        self.headers = {"X-Agent-Id": self.aid, "X-Agent-Token": self.owner["token"]}

    def payload(self, steps, **kwargs):
        return {"agent_id": self.aid, "name": "Regression chain", "cwd": str(self.root),
                "timeout": 10, "steps": steps, **kwargs}

    def submit(self, steps, **kwargs):
        response = self.client.post("/api/v1/dashboard/jobs/run-job-chain",
                                    headers=self.auth, json=self.payload(steps, **kwargs))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def get(self, job):
        return self.store.admin_get_job(self.aid, job["job_id"])

    def wait_for(self, job, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            result = self.get(job)
            if predicate(result):
                return result
            time.sleep(.025)
        self.fail("Chain did not reach expected state")

    def final(self, job):
        return self.wait_for(job, lambda j: j["status"] != "running")

    def assert_steps(self, job, statuses):
        self.assertEqual([s["status"] for s in job["steps"]], statuses)
        self.assertEqual(job["step_counts"]["total"], len(statuses))
        for status in statuses:
            self.assertEqual(job["step_counts"][status], statuses.count(status))

    def test_fail_fast_default_and_ordered_logs(self):
        before = self.store._agent(self.aid)["last_mcp_activity"]
        job = self.submit([
            {"name": "A", "command": "printf A > order; printf 'step-one'"},
            {"name": "B", "command": "printf B >> order; exit 7"},
            {"name": "B repeat", "command": "printf B >> order"},
            {"name": "A repeat", "command": "printf A >> order"},
        ])
        self.assert_steps(job, ["queued"] * 4)
        final = self.final(job)
        self.assert_steps(final, ["succeeded", "failed", "skipped", "skipped"])
        self.assertEqual((final["status"], final["exit_code"]), ("failed", 7))
        self.assertEqual((self.root / "order").read_text(), "AB")
        self.assertEqual(Path(final["steps"][0]["log_path"]).read_text(), "step-one")
        self.assertTrue(all(s["fail_fast"] for s in final["steps"]))
        self.assertIsNone(final["steps"][2]["started_at"])
        self.assertIn("Step 2: failed", Path(final["log_path"]).read_text())
        self.assertEqual(len({s["log_path"] for s in final["steps"]}), 4)
        self.assertEqual(self.store._agent(self.aid)["last_mcp_activity"], before)
        inbox = self.store.inbox(self.aid, self.owner["token"])
        self.assertEqual(len(inbox), 1)
        payload = json.loads(inbox[0]["body"].splitlines()[1])
        self.assertEqual(payload["failed_steps"], [2])
        self.assertEqual(payload["step_counts"], final["step_counts"])
        self.assertEqual(self.store.finish_job(job["job_id"], "succeeded", 0), final)
        self.assertEqual(len(self.store.inbox(self.aid, self.owner["token"])), 1)

    def test_non_fail_fast_continue_then_preserve_first_error(self):
        job = self.submit([
            {"command": "printf A > order"},
            {"command": "printf B >> order; exit 3", "fail_fast": False},
            {"command": "printf B >> order; exit 8", "fail_fast": False},
            {"command": "printf A >> order"},
        ])
        final = self.final(job)
        self.assert_steps(final, ["succeeded", "failed", "failed", "succeeded"])
        self.assertEqual((final["status"], final["exit_code"]), ("failed", 3))
        self.assertEqual((self.root / "order").read_text(), "ABBA")
        self.assertEqual([s["exit_code"] for s in final["steps"]], [0, 3, 8, 0])

    def test_running_step_visible_and_cancel_skips_rest(self):
        job = self.submit([
            {"command": "printf A > order"},
            {"command": "sleep 30", "fail_fast": False},
            {"command": "touch forbidden"},
        ])
        self.wait_for(job, lambda j: j["steps"][1]["status"] == "running")
        hud = self.client.get("/api/v1/agents/hud", headers=self.headers).json()
        self.assert_steps(hud["agents"][0]["jobs"][0], ["succeeded", "running", "queued"])
        self.assertEqual(self.store.inbox(self.aid, self.owner["token"]), [])
        other_id = self.other["agent"]["agent_id"]
        for operation in ("get-job", "cancel-job"):
            denied = self.client.post("/api/v1/dashboard/jobs/" + operation, headers=self.auth,
                                      json={"agent_id": other_id, "job_id": job["job_id"]})
            self.assertEqual(denied.status_code, 404)
        cancelled = self.client.post("/api/v1/dashboard/jobs/cancel-job", headers=self.auth,
                                     json={"agent_id": self.aid, "job_id": job["job_id"]}).json()
        self.assertTrue(cancelled["cancellation_requested"])
        final = self.final(job)
        self.assert_steps(final, ["succeeded", "cancelled", "skipped"])
        self.assertEqual(final["status"], "cancelled")
        self.assertFalse((self.root / "forbidden").exists())
        history = self.client.get("/api/v1/dashboard/jobs", headers=self.auth).json()
        self.assertEqual(history["items"][0]["steps"], final["steps"])

    def test_shared_timeout_stops_even_non_fail_fast(self):
        job = self.submit([
            {"command": "sleep .15"},
            {"command": "sleep 10", "fail_fast": False},
            {"command": "touch forbidden"},
        ], timeout=.5)
        final = self.final(job)
        self.assert_steps(final, ["succeeded", "timed_out", "skipped"])
        self.assertEqual(final["status"], "timed_out")
        self.assertFalse((self.root / "forbidden").exists())
        self.assertAlmostEqual(final["deadline_at"] - final["created_at"], .5)

    def test_invalid_entire_chain_rejected_before_execution(self):
        endpoint = "/api/v1/dashboard/jobs/run-job-chain"
        valid = [{"command": "touch forbidden"}]
        bad = [
            [], valid*65, valid+[{"command": ""}], valid+[{"command":"true", "fail_fast":"false"}],
            valid+[{"command": "true", "unknown": 1}], valid+[{"command":"true", "name":"x"*201}],
            valid+[{"command":"true\x00"}], valid+[{"command":"true", "fail_fast":1}],
        ]
        for steps in bad:
            response = self.client.post(endpoint, headers=self.auth, json=self.payload(steps))
            self.assertEqual(response.status_code, 400, response.text)
        for headers in ({}, {**self.auth, "Origin":"https://foreign.example"}, self.headers):
            response = self.client.post(endpoint, headers=headers, json=self.payload(valid))
            self.assertIn(response.status_code, (401,403))
        self.assertFalse((self.root/"forbidden").exists())
        self.assertEqual(self.store.jobs_for_owner(self.aid), [])

    def test_generic_cli_schema_submission_and_no_native_launch(self):
        catalog = self.client.get("/api/v1/cli/tools", headers=self.auth).json()["tools"]
        by_name = {op["name"]: op for op in catalog}
        self.assertIn("Deprecated", by_name["run_job"]["description"])
        schema = by_name["run_job_chain"]["inputSchema"]
        self.assertIn("steps", schema["required"])
        self.assertEqual(schema["$defs"]["JobStep"]["properties"]["fail_fast"]["default"], True)
        arguments = {"steps":[{"command":"printf one"}], "cwd":str(self.root), "timeout":3}
        result = self.client.post("/api/v1/cli/call", headers=self.auth,
                                  json={"agent_id": self.aid, "tool": "run_job_chain", "arguments": arguments})
        self.assertEqual(result.status_code, 200, result.text)
        final = self.final(result.json())
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(Path(final["steps"][0]["log_path"]).read_text(), "one")
        response = self.client.post("/mcp", headers={"Accept":"application/json, text/event-stream"},
                                    json={"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}})
        self.assertNotIn("run_job_chain", {t["name"] for t in response.json()["result"]["tools"]})

    def test_recovery_marks_running_lost_and_queued_skipped(self):
        # Create a persisted chain with no live supervisor.
        jid = str(uuid.uuid4())
        self.store.admin_register_job(self.aid,jid,"recovery","local","/tmp/test.log",60,
            steps=[{"name": f"Step {i}", "log_path":f"/tmp/step-{i}.log", "fail_fast": True} for i in range(3)])
        self.store.start_job_step(jid, 1)
        self.store.finish_job_step(jid, 1, "succeeded", 0)
        self.store.start_job_step(jid, 2)
        self.assertEqual(self.store.recover_jobs(), 1)
        final = self.store.admin_get_job(self.aid,jid)
        self.assert_steps(final, ["succeeded", "lost", "skipped"])
        self.assertEqual(final["status"], "lost")
        self.assertEqual(self.store.recover_jobs(),0)
        self.assertEqual(len(self.store.inbox(self.aid,self.owner["token"])),1)
        self.store.prune_jobs(at=time.time()+8*86400)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM command_job_steps WHERE job_id=?", (jid,)).fetchone()[0],0)

    def test_disabled_jobs_chain_not_discoverable_or_executable(self):
        app = create_app(Config(database=str(self.root/"disabled")))
        with TestClient(app,base_url="http://127.0.0.1:8787") as client:
            auth=basic_headers(app)
            response=client.post("/api/v1/dashboard/jobs/run-job-chain",headers=auth,
                                 json=self.payload([{"command":"touch forbidden"}]))
            self.assertEqual(response.status_code,403)
            names={t["name"] for t in client.get("/api/v1/cli/tools",headers=auth).json()["tools"]}
            self.assertNotIn("run_job_chain",names)
        self.assertFalse((self.root/"forbidden").exists())
