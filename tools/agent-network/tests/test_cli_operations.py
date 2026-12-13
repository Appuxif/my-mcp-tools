"""Full local CLI transport parity, including real subprocesses and native MCP."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
import time

import httpx
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_network.server import Config, create_app
from agent_network.store import InvalidAgentToken, LocalAgentAccess
from auth_helpers import basic_headers


CORE = {
    "list_agents", "send_message", "get_messages", "ack_message",
    "list_scheduled_messages", "cancel_scheduled_message", "update_task",
    "heartbeat", "save_context", "read_context", "read_instructions",
    "create_note", "add_to_note", "update_subnote", "remove_from_note",
    "finalize_note", "read_note", "list_notes",
    "list_conversations", "get_conversation", "create_conversation", "invite_members",
    "leave_conversation", "get_conversation_history", "send_conversation_message",
    "add_todo", "list_todos", "update_todo", "complete_todo", "remove_todo",
    "list_tasks", "get_task", "get_task_history",
}
JOBS = {"run_job", "run_job_chain", "get_job", "cancel_job"}


class CliHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = create_app(Config(database=str(Path(self.tmp.name)/"db")))
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8787")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.store = self.app.state.store
        self.a = self.store.register("dev", "developer", "chatgpt", teams=["dev"])
        self.b = self.store.register("review", "reviewer", "codex", teams=["dev"])
        self.c = self.store.register("hidden", "developer", "codex", teams=["other"])
        self.aid = self.a["agent"]["agent_id"]
        self.bid = self.b["agent"]["agent_id"]
        self.cid = self.c["agent"]["agent_id"]
        self.auth = basic_headers(self.app)
        self.secret = Path(self.app.state.admin_token_file).read_text().strip()

    def call(self, tool, arguments=None, *, agent=None, headers=None):
        return self.client.post("/api/v1/cli/call",
            headers=self.auth if headers is None else headers,
            json={"agent_id": self.aid if agent is None else agent, "tool": tool,
                  "arguments": {} if arguments is None else arguments})

    def test_catalog_and_auth(self):
        paths = ["/api/v1/cli/tools", "/api/v1/cli/tools/get_messages"]
        for path in paths:
            self.assertEqual(self.client.get(path).status_code,401)
            self.assertEqual(self.client.get(path,headers={
                **self.auth,"Origin":"https://foreign.example"
            }).status_code,403)
            response = self.client.get(path,headers=self.auth)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.headers["cache-control"],"no-store")
            self.assertNotIn(self.secret,response.text)
        catalog=self.client.get(paths[0],headers=self.auth).json()["tools"]
        self.assertEqual({t["name"] for t in catalog},CORE)
        self.assertEqual(self.client.get("/api/v1/cli/tools/run_job",headers=self.auth).status_code,404)
        self.assertEqual(self.call("heartbeat",headers={}).status_code,401)
        self.assertEqual(self.call("heartbeat",headers={
            "X-Agent-Id":self.aid,"X-Agent-Token":self.a["token"]
        }).status_code,401)
        self.assertEqual(self.call("heartbeat",headers={
            **self.auth,"Sec-Fetch-Site":"cross-site"
        }).status_code,403)
        self.assertEqual(self.call("heartbeat",headers={
            **self.auth,"Origin":"https://foreign.example"
        }).status_code,403)
        self.assertEqual(self.call("heartbeat",agent="unknown").status_code,400)
        self.assertEqual(self.call("register_agent").status_code,404)
        self.assertEqual(self.call("run_job").status_code,404)
        self.assertEqual(len(self.store.agents()),3)
        rpc=self.client.post("/mcp",headers={"Accept":"application/json, text/event-stream"},
            json={"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}})
        native={t["name"]:t["inputSchema"] for t in rpc.json()["result"]["tools"]}
        self.assertEqual(set(native),CORE)
        for desc in catalog:
            cli_schema=desc["inputSchema"]
            mcp_schema=native[desc["name"]]
            self.assertEqual(mcp_schema["properties"]["token"]["type"],"string")
            self.assertEqual(cli_schema["properties"],{
                k:v for k,v in mcp_schema["properties"].items() if k not in ("agent_id","token")
            })
            self.assertEqual(set(cli_schema.get("required",[])),
                             set(mcp_schema.get("required",[]))-{"agent_id","token"})

    def test_scope_and_argument_validation(self):
        hashes=[(a["agent"]["agent_id"],self.store._agent(a["agent"]["agent_id"])["token_hash"])
                for a in (self.a,self.b,self.c)]
        for args in ({"limit":True},{"limit":"3"},{"limit":0},{"limit":101},
                     {"token":self.a["token"]},{"agent_id":self.bid},{"limit":1,"extra":7}):
            self.assertEqual(self.call("get_messages",args).status_code,400)
        for body in ({"tool":"heartbeat","arguments":{}},
                     {"agent_id":self.aid,"tool":"heartbeat","arguments":[]},
                     {"agent_id":self.aid,"tool":"heartbeat","arguments":{},"token":"x"}):
            self.assertEqual(self.client.post("/api/v1/cli/call",headers=self.auth,json=body).status_code,400)
        for raw in (b'not json',b'{"number":NaN}',b' '* (1024*1024+1)):
            result=self.client.post("/api/v1/cli/call",headers={**self.auth,"Content-Type":"application/json"},content=raw)
            self.assertIn(result.status_code,(400,413))
        self.assertEqual(self.client.post("/api/v1/cli/call",headers=self.auth,data={"x":"y"}).status_code,415)
        denied=self.call("send_message",{"to":"review","text":self.secret})
        self.assertEqual(denied.status_code,400)
        self.assertNotIn(self.secret,denied.text)
        self.assertEqual({r["name"] for r in self.call("list_agents").json()},{"dev","review"})
        self.assertEqual(self.call("send_message",{"to":"hidden","text":"not shared"}).status_code,400)
        note=self.call("create_note",{"title":"Draft","description":"private"}).json()["note_id"]
        self.assertEqual(self.call("read_note",{"note_id":note},agent=self.bid).status_code,400)
        self.assertEqual(self.call("finalize_note",{"note_id":note},agent=self.bid).status_code,400)
        self.assertEqual(self.call("list_notes",{"status":"draft"}).json()["items"][0]["note_id"],note)
        self.assertEqual(self.call("list_notes",agent=self.bid).json()["items"],[])
        self.assertEqual(self.call("list_notes",{"before":note},agent=self.bid).status_code,400)
        self.assertEqual(self.call("finalize_note",{"note_id":note}).status_code,200)
        self.assertEqual(self.call("list_notes",{"status":"finalized"}).json()["items"][0]["note_id"],note)
        self.assertEqual(self.call("read_note",{"note_id":note},agent=self.bid).status_code,200)
        self.assertEqual(self.call("read_note",{"note_id":note},agent=self.cid).status_code,400)
        self.assertEqual(self.call("save_context",{"context":"private summary"}).status_code,200)
        self.assertFalse(self.call("read_context",agent=self.bid).json()["exists"])
        self.assertEqual(self.call("read_context",{"agent_id":self.aid},agent=self.bid).status_code,400)
        # The internal local principal is never accepted as a native MCP token.
        rpc=self.client.post("/mcp",headers={"Accept":"application/json, text/event-stream"},
            json={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                "name":"heartbeat","arguments":{"agent_id":self.aid,"token":{"agent_id":self.aid}}
            }})
        self.assertTrue(rpc.json()["result"]["isError"])
        with self.assertRaises(InvalidAgentToken):
            self.store.verify(self.aid,LocalAgentAccess(self.bid))
        self.assertEqual(hashes,[(aid,self.store._agent(aid)["token_hash"]) for aid,_ in hashes])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM agent_chat_tokens").fetchone()[0],0)

    def test_audit_failure_does_not_turn_a_committed_write_into_failure(self):
        # Audit is diagnostic. A committed send must never become a false
        # failure just because recording its audit row failed.
        with patch.object(self.store, "record_tool_call", side_effect=OSError("audit unavailable")):
            with self.assertLogs("agent_network.server", level="ERROR"):
                response=self.call("send_message",{"to":"review","text":"one CLI send"})
            self.assertEqual(response.status_code,200,response.text)
            with self.assertLogs("agent_network.server", level="ERROR"):
                rpc=self.client.post("/mcp",headers={"Accept":"application/json, text/event-stream"},
                    json={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                        "name":"send_message","arguments":{"agent_id":self.aid,"token":self.a["token"],
                        "to":"review","text":"one MCP send"}}})
            self.assertFalse(rpc.json()["result"].get("isError",False))
            with self.assertLogs("agent_network.server", level="ERROR"):
                failed=self.call("send_message",{"to":"missing","text":"not committed"})
            self.assertEqual(failed.status_code,400)
            self.assertEqual(failed.json()["detail"],"Recipient agent not found")
        inbox=self.store.inbox(self.bid,self.b["token"])
        self.assertEqual([m["body"] for m in inbox],["one CLI send","one MCP send"])

    def test_presence_and_audit(self):
        before=self.store._agent(self.aid)["last_mcp_activity"]
        time.sleep(.01)
        result=self.call("get_messages",{"limit":30})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json(),[])
        after=self.store._agent(self.aid)
        self.assertGreater(after["last_mcp_activity"],before)
        self.assertEqual(after["last_mcp_activity"],after["last_poll_at"])
        latest=self.store.tool_history()["items"][0]
        detail=self.store.tool_call_detail(latest["id"])
        self.assertEqual((detail["tool_name"],detail["agent_id"],detail["status"]),
                         ("cli.get_messages",self.aid,"ok"))
        self.assertEqual(detail["arguments"],{"agent_id":self.aid,"limit":30})
        self.assertNotIn(self.secret,str(detail))
        self.assertNotIn(self.a["token"],str(detail))
        self.assertEqual(self.call("get_messages",{"limit":0}).status_code,400)
        error=self.store.tool_history()["items"][0]
        self.assertEqual(error["status"],"error")


@unittest.skipUnless(os.name=="posix","Local POSIX CLI and JobRunner")
class CliProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_cli_workflow_and_native_interop(self):
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1",0))
                port=probe.getsockname()[1]
            params=StdioServerParameters(command=sys.executable,
                args=["-u","-m","agent_network.stdio","--port",str(port),
                      "--db",str(folder/"network.db"),"--enable-local-jobs"],
                env={"PYTHONPATH":str(root),"TELEGRAM_BOT_TOKEN":"","TELEGRAM_USER_ID":""})
            async with stdio_client(params) as (reader,writer):
                async with ClientSession(reader,writer) as session:
                    await session.initialize()
                    secret=(folder/"admin-token").read_text().strip()
                    import base64
                    auth={"Authorization":"Basic "+base64.b64encode(("admin:"+secret).encode()).decode()}
                    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",timeout=5) as http:
                        async def register(name):
                            result=await http.post("/api/v1/dashboard/agents",headers=auth,json={
                                "name":name,"role":"test","kind":"codex","teams":["test"],
                                "instructions":"Private instructions for "+name})
                            self.assertEqual(result.status_code,200,result.text)
                            body=result.json()
                            return {"agent_id":body["agent"]["agent_id"],"token":body["token"]}
                        a=await register("local-dev")
                        b=await register("native-review")
                        home=folder/"home"
                        config=home/".config"/"agent-network"/"cli.json"
                        config.parent.mkdir(parents=True)
                        config.write_text(json.dumps({"port":port,"admin_token_file":str(folder/"admin-token")}))
                        config.chmod(0o600)
                        async def cli(*args, agent=a, stdin=None, success=True):
                            # -S ensures the CLI itself has no third-party dependency.
                            prefix=[] if agent is None else ["--agent-id",agent["agent_id"]]
                            proc=await asyncio.create_subprocess_exec(sys.executable,"-S",str(root/"agent-network-cli"),
                                *prefix,*args,env={**os.environ,"HOME":str(home)},
                                stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
                            stdout,stderr=await asyncio.wait_for(proc.communicate(stdin),15)
                            self.assertNotIn(secret.encode(),stdout+stderr)
                            self.assertNotIn(a["token"].encode(),stdout+stderr)
                            self.assertNotIn(b["token"].encode(),stdout+stderr)
                            if success:
                                self.assertEqual(proc.returncode,0,stderr.decode())
                                return json.loads(stdout)
                            self.assertNotEqual(proc.returncode,0)
                            self.assertEqual(stdout,b"")
                            return stderr.decode()
                        async def native(name,agent=b,**args):
                            result=await session.call_tool(name,{**agent,**args})
                            self.assertFalse(result.is_error,str(result.content))
                            if result.structured_content is not None:
                                value=result.structured_content
                                return value.get("result",value)
                            return json.loads(result.content[0].text)
                        catalog=await cli("tools",agent=None)
                        self.assertEqual({t["name"] for t in catalog["tools"]},CORE|JOBS)
                        self.assertEqual({t.name for t in (await session.list_tools()).tools},CORE|{"get_job","cancel_job"})
                        self.assertEqual((await cli("schema","send-message",agent=None))["name"],"send_message")
                        self.assertEqual(await cli("doctor",agent=None),{"ok":True,"port":port,"tools":37,"jobs_enabled":True})
                        self.assertEqual({x["name"] for x in await cli("list-agents")},{"local-dev","native-review"})
                        self.assertEqual(await cli("heartbeat"),{"ok":True})
                        self.assertEqual((await cli("update-task","--task","CLI work","--status","working"))["task_status"],"working")
                        todo=(await cli("add-todo","--items",json.dumps([{"title":"Tests","description":"Run suite"}])))["items"][0]
                        self.assertEqual((await native("list_todos",agent=a))["items"],[todo])
                        err=await cli("update-task","--task","CLI work","--status","done",success=False)
                        self.assertIn("unfinished TODO",err)
                        await native("complete_todo",agent=a,todo_id=todo["todo_id"])
                        self.assertEqual((await cli("list-todos"))["done"],1)
                        finished=await cli("update-task","--task","CLI work","--status","done")
                        tid=finished["task_id"]
                        self.assertEqual((await native("get_task",agent=a))["todos"],(await cli("list-todos"))["items"])
                        await native("update_task",agent=a,task="Next task",status="working")
                        listed=await cli("list-tasks","--limit","1")
                        self.assertTrue(listed["has_more"])
                        older=await cli("list-tasks","--before",str(listed["next_before"]))
                        self.assertEqual(older["items"][0]["task_id"],tid)
                        self.assertEqual((await cli("get-task","--task-id",tid))["done"],1)
                        events=await native("get_task_history",agent=a,task_id=tid,limit=2)
                        self.assertEqual([e["event"] for e in events["items"]],["task_updated","task_archived"])
                        self.assertEqual(await cli("get-task-history","--task-id",tid,"--limit","2"),events)
                        self.assertIn("Task not found",await cli("get-task","--task-id",tid,agent=b,success=False))
                        self.assertEqual((await cli("read-instructions"))["instructions"],"Private instructions for local-dev")
                        summary="A multiline summary\nРусский текст"
                        file=folder/"context.json"
                        file.write_text(json.dumps({"context":summary},ensure_ascii=False))
                        self.assertTrue((await cli("call","save_context","--file",str(file)))["saved"])
                        self.assertEqual((await native("read_context",agent=a))["context"],summary)
                        self.assertEqual((await cli("read-context"))["context"],summary)

                        sent=await cli("send-message","--to","native-review","--text","Please review","--client-message-id","test-1")
                        repeated=await cli("call","send_message","--json",json.dumps({"to":"native-review","text":"Please review","client_message_id":"test-1"}))
                        self.assertEqual(repeated["message_id"],sent["message_id"])
                        self.assertTrue(repeated["duplicate"])
                        inbox=await native("get_messages")
                        self.assertEqual([m["message_id"] for m in inbox],[sent["message_id"]])
                        await native("ack_message",message_id=sent["message_id"])
                        reply=await native("send_message",to="local-dev",text="Acknowledged")
                        self.assertEqual((await cli("get-messages","--limit","10"))[0]["message_id"],reply["message_id"])
                        await cli("ack-message","--message-id",reply["message_id"])
                        self.assertEqual(await cli("get-messages"),[])
                        schedule=await cli("send-message","--to","local-dev","--text","Later","--delay-seconds","60")
                        self.assertEqual((await cli("list-scheduled-messages"))[0]["message_id"],schedule["message_id"])
                        await cli("cancel-scheduled-message","--message-id",schedule["message_id"])
                        self.assertEqual(await native("list_scheduled_messages",agent=a),[])

                        note=(await cli("call","create_note","--json","-",stdin=json.dumps({
                            "title":"Review","description":"Line 1\nLine 2"}).encode()))["note_id"]
                        child=(await cli("add-to-note","--note-id",note,"--title","Finding","--description","draft"))["subnote_id"]
                        await cli("update-subnote","--note-id",note,"--subnote-id",child,"--title","Finding","--description","resolved")
                        extra=(await cli("add-to-note","--note-id",note,"--title","Remove me","--description","temporary"))["subnote_id"]
                        await cli("remove-from-note","--note-id",note,"--subnote-id",extra)
                        self.assertEqual((await cli("read-note","--note-id",note))["subnotes"][0]["description"],"resolved")
                        self.assertEqual((await cli("list-notes","--status","draft"))["items"][0]["note_id"],note)
                        await cli("finalize-note","--note-id",note)
                        self.assertEqual((await native("list_notes",agent=a,status="finalized"))["items"][0]["note_id"],note)
                        self.assertEqual((await native("read_note",note_id=note))["status"],"finalized")
                        self.assertEqual(await cli("get-messages"),[])  # Notes do not notify.

                        job=await cli("call","run_job","--json",json.dumps({
                            "command":"printf CLI_FALLBACK_OK","cwd":tmp,"name":"Generic CLI job","timeout":10}))
                        self.assertEqual(job["agent_id"],a["agent_id"])
                        deadline=time.monotonic()+10
                        while time.monotonic()<deadline:
                            final=await cli("call","get_job","--json",json.dumps({"job_id":job["job_id"]}))
                            if final["status"]!="running":break
                            await asyncio.sleep(.05)
                        self.assertEqual(final["status"],"succeeded")
                        self.assertEqual(Path(final["log_path"]).read_text(),"CLI_FALLBACK_OK")
                        cancelled=await cli("call","cancel_job","--json",json.dumps({"job_id":job["job_id"]}))
                        self.assertFalse(cancelled["cancellation_requested"])
                        self.assertEqual((await cli("get-job",job["job_id"]))["status"],"succeeded")
                        self.assertEqual((await cli("get-job","--job-id",job["job_id"]))["status"],"succeeded")
                        self.assertFalse((await cli("cancel-job","--job-id",job["job_id"]))["cancellation_requested"])
                        completion=await cli("get-messages")
                        self.assertEqual(len(completion),1)
                        self.assertEqual(completion[0]["task_id"],job["job_id"])
                        await cli("ack-message","--message-id",completion[0]["message_id"])
                        # Exercise the actual CLI dynamic named flags against
                        # a real stdio server and check native status interop.
                        chain=await cli("run-job-chain","--cwd",tmp,"--name","ABBA chain",
                                        "--timeout","10","--steps",json.dumps([
                                            {"name":"A","command":"printf A"},
                                            {"name":"B","command":"exit 7","fail_fast":False},
                                            {"name":"B repeat","command":"printf B"},
                                            {"name":"A repeat","command":"printf A"}
                                        ]))
                        deadline=time.monotonic()+10
                        while time.monotonic()<deadline:
                            result=await native("get_job",agent=a,job_id=chain["job_id"])
                            if result["status"]!="running":break
                            await asyncio.sleep(.05)
                        self.assertEqual(result["status"],"failed")
                        self.assertEqual([s["status"] for s in result["steps"]],
                                         ["succeeded","failed","succeeded","succeeded"])
                        self.assertEqual(result["exit_code"],7)
                        self.assertEqual(Path(result["steps"][3]["log_path"]).read_text(),"A")
                        completion=await cli("get-messages")
                        self.assertEqual(len(completion),1)
                        self.assertEqual(completion[0]["task_id"],chain["job_id"])
                        await cli("ack-message","--message-id",completion[0]["message_id"])
                        c=await register("native-research")
                        group=await cli("create-conversation","--name","Architecture discussion",
                                        "--members",json.dumps([b["agent_id"],c["agent_id"]]))
                        cid=group["conversation_id"]
                        self.assertEqual(group["member_count"],3)
                        shared=await native("send_conversation_message",agent=b,
                                            conversation_id=cid,text="Group review result",
                                            client_message_id="group-post")
                        first=await cli("get-messages")
                        self.assertEqual(first[0]["conversation_id"],cid)
                        self.assertEqual(first[0]["message_id"],shared["message_id"])
                        await cli("ack-message","--message-id",shared["message_id"])
                        self.assertEqual(await cli("get-messages"),[])
                        self.assertEqual((await native("get_messages",agent=c))[0]["message_id"],
                                         shared["message_id"])
                        await native("ack_message",agent=c,message_id=shared["message_id"])
                        history=await cli("get-conversation-history","--conversation-id",cid,"--after","0")
                        self.assertEqual(history["items"][0]["body"],"Group review result")
                        self.assertEqual(history["items"][0]["status"],"acknowledged")
                        self.assertEqual((await native("get_conversation",agent=c,
                                                       conversation_id=cid))["member_count"],3)
                        await native("leave_conversation",agent=c,conversation_id=cid)
                        self.assertEqual((await native("list_conversations",agent=c))["items"],[])
                        err=await cli("send-message","--to","missing","--text","no",success=False)
                        self.assertIn("Recipient agent not found",err)
                        self.assertEqual(await native("get_messages",agent=a),[])


if __name__=="__main__":
    unittest.main()
