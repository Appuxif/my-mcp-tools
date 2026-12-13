from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import uuid

from agent_network import codex_runtime as runtime
from agent_network.codex_managed import (parse_args, startup_command, attach, main,
    managed_mcp_config, prepare_mcp_config, configured_mcp_servers)
from agent_network.codex_rpc import Session, CodexRPCError, channel_state


def uid():
    return str(uuid.uuid4())


class RuntimeTests(unittest.TestCase):
    def test_managed_credential_admin_api(self):
        aid, token, token_id = uid(), "a" * 43, uid()
        with patch.dict(os.environ, {runtime.ID_KEY: uid(), runtime.TOKEN_KEY: "old"}):
            self.assertEqual(runtime.resolve_agent_id(aid), aid)
            self.assertEqual(runtime.resolve_agent_id(None), os.environ[runtime.ID_KEY])
        with patch.object(runtime.cli, "load_config", return_value=(8787, "admin")), \
             patch.object(runtime.cli, "request_json", return_value={
                 "agent_id": aid, "token": token, "token_id": token_id,
             }) as rpc:
            self.assertEqual(runtime.managed_credential(aid), (8787, token_id, token, None))
            rpc.assert_called_once_with(8787, "admin", "/api/v1/cli/codex/credentials",
                                       {"agent_id": aid}, detailed_errors=False)
            with self.assertRaises(runtime.ManagedError):
                runtime.managed_credential(aid, 8788)
            runtime.revoke_managed_credential(8787, aid, token_id)
            rpc.assert_called_with(8787, "admin", "/api/v1/cli/codex/credentials/revoke",
                                   {"agent_id": aid, "token_id": token_id}, detailed_errors=False)

    def test_binding_api_and_checked_data(self):
        aid, tid, token_id = uid(), uid(), uid()
        binding = {"thread_id":tid,"cwd":"/tmp"}
        with patch.object(runtime,"admin_request",return_value=binding) as rpc:
            runtime.bind_thread(8787,aid,token_id,tid,"/tmp")
            rpc.assert_called_once_with("/api/v1/cli/codex/binding",
                {"agent_id":aid,"token_id":token_id,"thread_id":tid,"cwd":"/tmp"},port=8787)
        with self.assertRaises(runtime.ManagedError):
            runtime.checked_binding({"thread_id":tid,"cwd":"relative"})

    def test_developer_instruction_appends_and_never_contains_token(self):
        a = runtime.developer_instruction("User-configured instruction.")
        self.assertTrue(a.startswith("User-configured instruction.\n\n"))
        self.assertIn(str(runtime.SKILL), a)
        self.assertIn(runtime.ID_KEY, a)
        self.assertIn(runtime.TOKEN_KEY, a)
        self.assertEqual(runtime.developer_instruction(a), a)
        self.assertLess(len(runtime.developer_instruction(None)), 1300)
        self.assertIn("Use native Codex tools for local code access", a)
        self.assertIn("Git, and tests. Do not use MyMCP for these operations", a)
        self.assertIn("sandbox or approval restrictions", a)
        self.assertIn("for agent coordination", a)
        self.assertIn("use only the launcher-provided current", a)
        self.assertIn("working-directory files (including .agent.env and .env)", a)
        self.assertIn("Do not override these variables", a)
        self.assertIn("never fall back to another identity", a)
        self.assertIn("authentication fails", a)
        with patch.dict(os.environ, {runtime.ID_KEY: "fixture-agent-id",
                                     runtime.TOKEN_KEY: "fixture-secret-token"}):
            instructions = runtime.developer_instruction(None)
            self.assertNotIn("fixture-agent-id", instructions)
            self.assertNotIn("fixture-secret-token", instructions)
        with self.assertRaises(runtime.ManagedError):
            runtime.developer_instruction([], runtime.SKILL)

    def test_cli_command_and_environment(self):
        aid, token = uid(), "a"*43
        args, action, tid, prompt = parse_args(["--detach","-m","gpt-5.4","-C","/tmp","initial task"])
        self.assertEqual((action, tid, prompt), ("start",None,"initial task"))
        self.assertTrue(args.detach)
        args, action, tid, prompt = parse_args(["resume","--last","--detach"])
        self.assertEqual((action, tid, prompt), ("resume",None,None))
        self.assertTrue(args.last)
        args, action, _, _ = parse_args(["--agent-id", aid, "attach"])
        self.assertEqual((args.agent_id, action),(aid,"attach"))
        args, action, _, _ = parse_args(["--agent_id", aid, "status"])
        self.assertEqual((args.agent_id, action),(aid,"status"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["exec","do not interpret this as a user prompt"])
        spec={"codex":"codex","config":["model_reasoning_effort=\"high\""],"enable":[],"disable":[],"port":8787}
        name, overrides = managed_mcp_config(spec, {})
        self.assertEqual(name, "agent-network")
        cmd=startup_command(spec, Path("/tmp/app.sock"), overrides)
        self.assertIn('mcp_servers.agent-network.url="http://127.0.0.1:8787/mcp"',cmd)
        self.assertNotIn(token,str(cmd))
        with patch.dict(os.environ,{runtime.ID_KEY:uid(),runtime.TOKEN_KEY:"old"}):
            env=runtime.safe_env(aid,token)
            self.assertEqual((env[runtime.ID_KEY],env[runtime.TOKEN_KEY]),(aid,token))
            with patch("agent_network.codex_managed.subprocess.call",return_value=7) as run:
                status={"ready":True,"thread_id":uid(),"codex":"codex","socket":"/tmp/app.sock","cwd":"/tmp",
                        "codex_home":"/tmp/original-codex-home"}
                self.assertEqual(attach(status),7)
                self.assertEqual(run.call_args.args[0],["codex","--remote","unix:///tmp/app.sock","resume",status["thread_id"]])
                self.assertNotIn(runtime.TOKEN_KEY,run.call_args.kwargs["env"])
                self.assertEqual(run.call_args.kwargs["env"]["CODEX_HOME"],status["codex_home"])

    def test_runtime_mcp_alias_preserves_existing_entries(self):
        spec = {"port": 8787}
        original = {"enabled": True, "transport": {"type": "stdio", "command": "/bin/true"}}
        servers = {"agent-network": original, "agent-network-managed": {"enabled": False},
                   "unrelated": {"enabled": True}}
        name, args = managed_mcp_config(spec, servers)
        self.assertEqual(name, "agent-network-managed-2")
        self.assertEqual(args, ["-c", 'mcp_servers.agent-network-managed-2.url="http://127.0.0.1:8787/mcp"'])
        self.assertTrue(original["enabled"])
        self.assertIn(f"Use the configured {name} MCP", runtime.developer_instruction(None, mcp_name=name))
        effective = {**servers, name: {"enabled": True, "transport": {"type": "streamable_http",
                                      "url": "http://127.0.0.1:8787/mcp"}}}
        with patch("agent_network.codex_managed.configured_mcp_servers",
                   side_effect=[servers, effective]):
            self.assertEqual(prepare_mcp_config(spec), (name, args))
        effective[name]["transport"]["http_headers"] = {"Authorization": "fixture"}
        with patch("agent_network.codex_managed.configured_mcp_servers",
                   side_effect=[servers, effective]), self.assertRaises(runtime.ManagedError):
            prepare_mcp_config(spec)
        with self.assertRaises(runtime.ManagedError):
            managed_mcp_config(spec, {"agent-network": {"enabled": False, "disabled_reason": "policy"}})

    def test_mcp_config_preflight_does_not_log_config_or_pass_agent_credentials(self):
        spec = {"port": 8787, "codex": "codex", "cwd": "/tmp", "codex_home": "/tmp/custom",
                "config": ["model_reasoning_effort='high'"], "enable": [], "disable": []}
        from subprocess import CompletedProcess
        with patch.dict(os.environ, {runtime.ID_KEY: uid(), runtime.TOKEN_KEY: "fixture"}), \
             patch("agent_network.codex_managed.subprocess.run",
                   return_value=CompletedProcess([], 0, b'[{"name":"unrelated","enabled":true}]')) as run:
            self.assertEqual(set(configured_mcp_servers(spec)), {"unrelated"})
            self.assertNotIn(runtime.TOKEN_KEY, run.call_args.kwargs["env"])
            self.assertEqual(run.call_args.kwargs["env"]["CODEX_HOME"], "/tmp/custom")
            self.assertIn("model_reasoning_effort='high'", run.call_args.args[0])

    def test_cli_uses_project_venv_even_when_another_venv_is_active(self):
        from agent_network import cli
        project = Path(cli.__file__).resolve().parents[1] / ".venv"
        with patch.object(cli.sys, "prefix", "/tmp/foreign-project/venv"), \
             patch.object(cli.sys, "base_prefix", "/usr"), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(cli.os, "execv", side_effect=OSError) as execute, \
             contextlib.redirect_stderr(io.StringIO()):
            aid = uid()
            self.assertEqual(cli.main(["--agent-id", aid, "codex", "--detach", "-C", "/tmp"]), 1)
            execute.assert_called_once_with(str(project / "bin/python"),
                [str(project / "bin/python"), "-I", "-m", "agent_network.cli",
                 "--agent-id", aid, "codex", "--detach", "-C", "/tmp"])
        with patch.object(cli.sys, "prefix", str(project)), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(cli.os, "execv") as execute, \
             patch("agent_network.codex_managed.main", return_value=0) as managed:
            self.assertEqual(cli.main(["codex", "--detach"]), 0)
            execute.assert_not_called()
            managed.assert_called_once_with(None, ["--detach"])

    def test_codex_home_default_override_and_launch_spec(self):
        aid = uid()
        with tempfile.TemporaryDirectory() as tmp:
            default = str(Path(tmp) / ".codex")
            custom = str(Path(tmp) / "custom-codex")
            with patch.dict(os.environ, {"HOME":tmp}, clear=True):
                self.assertEqual(runtime.codex_home(),default)
                self.assertEqual(runtime.safe_env(aid,"token")["CODEX_HOME"],default)
                with patch.dict(os.environ,{"CODEX_HOME":custom}):
                    self.assertEqual(runtime.codex_home(),custom)
                    self.assertEqual(runtime.safe_env(aid,"token")["CODEX_HOME"],custom)
                    self.assertEqual(runtime.safe_env(aid,"token",home=default)["CODEX_HOME"],default)
                    with patch("agent_network.codex_managed.state_root",return_value=Path(tmp)), \
                         patch("agent_network.codex_managed.control",return_value=None), \
                         patch("agent_network.codex_managed.agent_record",return_value={"binding":None}), \
                         patch("agent_network.codex_managed.shutil.which",return_value="/usr/bin/codex"), \
                         patch("agent_network.codex_managed.launch",return_value={"ready":True}) as launch, \
                         contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main(aid,["--detach","-C",tmp]),0)
                        self.assertEqual(launch.call_args.args[1]["codex_home"],custom)
                with patch.dict(os.environ,{"CODEX_HOME":"relative-codex"}):
                    self.assertEqual(runtime.codex_home(),str((Path.cwd()/"relative-codex").resolve()))
                with patch.dict(os.environ,{"CODEX_HOME":""}):
                    self.assertEqual(runtime.codex_home(),default)

    def test_explicit_runtime_migration_launch_and_decline(self):
        from agent_network import codex_managed as managed
        aid = uid()
        runtime_state = {"agent_id":aid, "kind":"chatgpt", "generation":2,
                         "connected":False}
        record = {"agent_id":aid,"name":"Fixture","kind":"chatgpt",
                  "binding":None,"runtime":runtime_state}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(managed,"state_root",return_value=Path(tmp)), \
             patch.object(managed,"control",return_value=None), \
             patch.object(managed,"agent_record",return_value=record), \
             patch.object(managed.shutil,"which",return_value="/usr/bin/codex"), \
             patch.object(managed,"migrate_to_codex",return_value={"generation":3,"kind":"codex"}) as move, \
             patch.object(managed,"launch",return_value={"ready":True}) as launch, \
             patch.object(managed.sys.stdin,"isatty",return_value=False), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(aid,["--detach","-C",tmp]),1)
            move.assert_not_called()
            launch.assert_not_called()
            self.assertEqual(main(aid,["--migrate","--detach","-C",tmp]),0)
            move.assert_called_once_with(record,None)
            self.assertEqual(launch.call_args.args[1]["generation"],3)

    def test_sessions_json_and_interactive_dispatch(self):
        from agent_network import codex_managed as managed
        aid = uid()
        record = {"agent_id": aid, "name": "Fixture", "binding": None}
        rows = [(record, None)]
        with patch("agent_network.codex_picker.session_rows", return_value=rows), \
             patch("agent_network.codex_picker.manage_sessions", return_value=0) as ui, \
             patch.object(managed.sys.stdin, "isatty", return_value=True), \
             patch.object(managed.sys.stdout, "isatty", return_value=True):
            self.assertEqual(managed.main(None, ["sessions"]), 0)
            ui.assert_called_once()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(managed.main(None, ["sessions", "--json"]), 0)
                self.assertEqual(json.loads(out.getvalue()), [
                    {"agent_id": aid, "name": "Fixture", "running": False, "state": "unknown"}])
            self.assertEqual(ui.call_count, 1)

    def test_control_checks_expected_nonce_before_connecting(self):
        with patch.object(runtime, "read_runtime", return_value={"nonce": "replacement"}), \
             patch.object(runtime.socket, "socket") as sock:
            with self.assertRaisesRegex(runtime.ManagedError, "Session changed"):
                runtime.control(Path("/tmp"), uid(), "stop", force=True, expected_nonce="selected")
            sock.assert_not_called()

    def test_control_rejects_symlink_or_world_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            path=root/"an-codex-fixture";path.mkdir(mode=0o700)
            self.assertEqual(runtime.runtime_dir({"socket_dir":str(path)}),path)
            path.chmod(0o755)
            with self.assertRaises(runtime.ManagedError):
                runtime.runtime_dir({"socket_dir":str(path)})
            path.chmod(0o700)
            link=root/"an-codex-link";link.symlink_to(path,target_is_directory=True)
            with self.assertRaises(runtime.ManagedError):
                runtime.runtime_dir({"socket_dir":str(link)})


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session=Session()
        self.session.thread_id=uid()
        self.session.rpc=AsyncMock()
        self.session.rpc.closed=asyncio.Event()

    def event(self, method, **params):
        self.session.on_event({"method":method,"params":{"threadId":self.session.thread_id,**params}})

    async def test_state_and_out_of_order_snapshot(self):
        self.assertEqual(channel_state({"type":"active","activeFlags":["waitingOnApproval"]}),"busy")
        self.assertEqual(channel_state({"type":"notLoaded"}),"unknown")
        self.event("thread/status/changed",status={"type":"idle"})
        self.assertEqual(self.session.state,"idle")
        self.session.on_event({"method":"turn/started","params":{"threadId":uid()}})
        self.assertEqual(self.session.state,"idle")
        self.event("turn/started")
        self.event("turn/completed")
        self.assertEqual(self.session.state,"busy")
        async def delayed(*a,**kw):
            self.event("turn/started")
            return {"thread":{"id":self.session.thread_id,"status":{"type":"idle"}}}
        self.session.rpc.request.side_effect=delayed
        self.assertEqual(await self.session.refresh(),"busy")

    async def test_queue_does_not_steer_and_respects_user_queue(self):
        calls=[]
        async def rpc(method,params,**kw):
            calls.append((method,params))
            if method=="thread/read":
                return {"thread":{"id":self.session.thread_id,"status":{"type":"idle"}}}
            if method=="thread/queue/list":
                return {"data":[]}
            if method=="thread/queue/add":
                self.assertEqual(self.session.state,"busy")
                return {"queuedSubmission":{"id":"queue-id","clientUserMessageId":params["clientUserMessageId"]}}
            raise AssertionError(method)
        self.session.rpc.request.side_effect=rpc
        self.assertEqual(await self.session.queue_wake("wake-id","Wake only",stop=asyncio.Event()),"queued")
        self.assertEqual([m for m,p in calls],["thread/read","thread/queue/list","thread/queue/add"])
        self.assertEqual(calls[-1][1]["clientUserMessageId"],"agent-network-wake-wake-id")
        self.session.rpc.request.side_effect=[
            {"thread":{"id":self.session.thread_id,"status":{"type":"idle"}}},
            {"data":[{"id":"human-input"}]},
        ]
        self.assertEqual(await self.session.queue_wake("other","Wake",stop=asyncio.Event()),"busy")
        self.assertEqual(self.session.rpc.request.call_args.args[0],"thread/queue/list")

    async def test_busy_stop_and_ambiguous_write(self):
        self.session.rpc.request.side_effect=[
            {"thread":{"id":self.session.thread_id,"status":{"type":"active"}}}]
        self.assertEqual(await self.session.queue_wake("wake","Wake",stop=asyncio.Event()),"busy")
        self.assertEqual(self.session.rpc.request.await_count,1)
        self.session.rpc.request.reset_mock()
        self.session.rpc.request.side_effect=[
            {"thread":{"id":self.session.thread_id,"status":{"type":"idle"}}},
            {"data":[]},CodexRPCError("unknown outcome")]
        with self.assertRaises(CodexRPCError):
            await self.session.queue_wake("wake","Wake",stop=asyncio.Event())
        self.assertEqual(self.session.state,"unknown")
        self.assertEqual(self.session.rpc.request.await_count,3)
        self.assertFalse(self.session.submitting)


if __name__ == "__main__":
    unittest.main()
