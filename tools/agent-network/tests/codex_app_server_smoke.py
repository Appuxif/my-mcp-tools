"""Explicit real-Codex integration smoke; uses only isolated homes and a fake model.

Run from tools/agent-network with its virtualenv. Requires Codex and util-linux
script on Linux. No external model calls or actual user terminal are involved.
"""
from __future__ import annotations

import asyncio
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import termios
import threading
import time
import tomllib
import venv

import uvicorn
from agent_network.server import Config, create_app
from agent_network.codex_rpc import AppClient


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"data":[]}')

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(data)
        i = len(self.server.requests)
        item = {"id": f"msg_{i}", "type": "message", "role": "assistant",
                "status": "completed", "content": [
                    {"type": "output_text", "text": "Fixture response", "annotations": []}
                ]}
        response = {"id": f"resp_{i}", "object": "response", "created_at": 1,
                    "model": data.get("model"), "status": "completed", "output": [item],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}}}
        events = [
            {"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**item, "status": "in_progress", "content": []}},
            {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0,
             "content_index": 0, "delta": "Fixture response"},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": response},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.flush()


def until(predicate, label, timeout=25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.1)
    raise AssertionError(label)


class Terminal:
    def __init__(self, command, env, cwd, *, native=False):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        if native:
            command = ["script", "-q", "-e", "-f", "-c", shlex.join(command), "/dev/null"]
        try:
            self.proc = subprocess.Popen(command, cwd=cwd, env={**env, "TERM": "xterm-256color"},
                                         stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        finally:
            os.close(slave)
        self.buffer = b""

    def drain(self):
        if select.select([self.master], [], [], .1)[0]:
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return
            self.buffer += chunk
            if b"\x1b[6n" in chunk:
                self.send(b"\x1b[1;1R")

    def expect(self, text):
        def found():
            self.drain()
            return text in self.buffer
        until(found, f"Missing terminal marker {text!r}")
        self.buffer = self.buffer[self.buffer.index(text)+len(text):]

    def send(self, value):
        os.write(self.master, value)

    def exit(self, timeout=25):
        until(lambda: (self.drain(), self.proc.poll() is not None)[1], "Terminal did not exit", timeout)
        assert self.proc.returncode == 0

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        os.close(self.master)


async def persisted_empty_root(folder, env, model):
    """Prove the pre-CAS materialization survives a native process restart.

    No first user/model turn is permitted here. The fake provider and a
    separate CODEX_HOME isolate the test from the operator and other agents.
    """
    root=folder / "empty-root"
    root.mkdir(mode=0o700)
    home=root / "home"
    home.mkdir()
    (home/"config.toml").write_text(
        'model="gpt-5.4"\nmodel_provider="fixture"\n'
        '[model_providers.fixture]\nname="fixture"\nbase_url="http://127.0.0.1:'
        + str(model.server_port) + '/v1"\nwire_api="responses"\nrequires_openai_auth=false\n'
    )
    socket_path=root/"native.sock"
    before=len(model.requests)
    tid=None
    for first in (True,False):
        proc=await asyncio.create_subprocess_exec(
            "codex","app-server","--listen","unix://"+str(socket_path),
            cwd=root,env={**env,"HOME":str(home),"CODEX_HOME":str(home),"XDG_STATE_HOME":str(root/"state")},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
        try:
            for _ in range(200):
                if socket_path.is_socket():break
                if proc.returncode is not None:
                    error = (await proc.stderr.read()).decode(errors="replace")[-2000:]
                    raise AssertionError(f"Fixture App Server exited ({proc.returncode}): {error}")
                await asyncio.sleep(.05)
            assert socket_path.is_socket()
            async with AppClient(socket_path) as rpc:
                await rpc.request("account/read",{"refreshToken":False})
                if first:
                    thread=(await rpc.request("thread/start",{"cwd":str(root),"ephemeral":False,
                                                           "sandbox":"read-only","threadSource":"user"}))["thread"]
                    tid=thread["id"]
                    path=Path(thread["path"])
                    await rpc.request("thread/name/set",{"threadId":tid,"name":"Agent Network · New chat"})
                    assert path.is_file() and path.stat().st_size
                else:
                    thread=(await rpc.request("thread/resume",{"threadId":tid,"excludeTurns":True}))["thread"]
                    assert thread["id"]==tid
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:await asyncio.wait_for(proc.wait(),8)
                except TimeoutError:proc.kill();await proc.wait()
            socket_path.unlink(missing_ok=True)
    assert len(model.requests)==before, "Empty root materialization unexpectedly called the model"
    print("PASS durable empty root resumes after native App Server restart without model turn",flush=True)


def main():
    assert shutil.which("codex") and shutil.which("script"), "Codex and util-linux script required"
    with tempfile.TemporaryDirectory(prefix="an-managed-smoke-") as tmp:
        folder = Path(tmp)
        home = folder / "codex"
        home.mkdir()
        model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        model.requests = []
        model_thread = threading.Thread(target=model.serve_forever, daemon=True)
        model_thread.start()
        config = home / "config.toml"
        config.write_text(
            'model="gpt-5.4"\nmodel_provider="fixture"\ndeveloper_instructions="Existing fixture instructions."\n'
            '[model_providers.fixture]\nname="fixture"\nbase_url="http://127.0.0.1:'
            + str(model.server_port) + '/v1"\nwire_api="responses"\nrequires_openai_auth=false\n'
        )
        app = create_app(Config(database=str(folder / "net.db"), inactive_seconds=0,
                                wake_scan_seconds=.1, wake_cooldown_seconds=2))
        store = app.state.store
        first = store.register("Alpha", "developer", "codex")
        peer = store.register("Beta", "reviewer", "codex")
        sender = store.register("Sender", "test", "other")
        aid, bid = first["agent"]["agent_id"], peer["agent"]["agent_id"]
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        # Existing legacy stdio name conflicts with an HTTP URL override.
        # Reserve the first fallback name too, and keep a real unrelated
        # MCP enabled to prove runtime injection does not replace the map.
        with config.open("a") as stream:
            stream.write(
                '\n[mcp_servers.agent-network]\ncommand="/bin/true"\nargs=[]\n'
                '\n[mcp_servers.agent-network-managed]\ncommand="/bin/true"\nenabled=false\n'
                '\n[mcp_servers.unrelated]\nurl="http://127.0.0.1:' + str(port) + '/mcp"\n'
            )
        before = config.read_bytes()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="websockets"))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        fake_home = folder / "operator"
        cli_config = fake_home / ".config/agent-network/cli.json"
        cli_config.parent.mkdir(parents=True)
        cli_config.write_text(json.dumps({"port": port, "admin_token_file": str(app.state.admin_token_file)}))
        cli_config.chmod(0o600)
        # Explicitly use only synthetic model/agent credentials from this fixture.
        env = {k: v for k, v in os.environ.items()
               if k in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SHELL", "USER", "LOGNAME")}
        env.update(HOME=str(fake_home), CODEX_HOME=str(home), XDG_STATE_HOME=str(folder / "state"),
                   TELEGRAM_BOT_TOKEN="", TELEGRAM_USER_ID="")
        # Launch through the actual executable from an unrelated project
        # venv (no Agent Network installed there), not the test interpreter.
        foreign = folder / "foreign-venv"
        venv.EnvBuilder(with_pip=False).create(foreign)
        env["PATH"] = str(foreign / "bin") + os.pathsep + env["PATH"]
        env["VIRTUAL_ENV"] = str(foreign)
        command = [str(Path(__file__).resolve().parents[1] / "agent-network-cli"), "codex"]

        def cli(*args, agent=aid, check=True, child_env=env):
            p = subprocess.run([*command, "--agent-id", agent, *args], env=child_env, cwd=folder,
                               capture_output=True, text=True, timeout=140)
            if check and p.returncode:
                raise AssertionError("Managed CLI failed: " + p.stderr[:500])
            return json.loads(p.stdout) if p.returncode == 0 and p.stdout.startswith("{") else p

        def lease(agent):
            with store.lock:
                row = store.db.execute(
                    "SELECT token_id,token_hash FROM agent_codex_tokens WHERE agent_id=?", (agent,)
                ).fetchone()
                return tuple(row) if row else None

        def ready(agent):
            result = cli("status", agent=agent)
            return result.get("ready") and result["state"] == "idle"

        def transcript_contains(data, text):
            return text in json.dumps(data.get("input", []))

        def picker(*actions):
            terminal = Terminal([*command, "--detach", "-s", "read-only"], env, folder)
            try:
                for marker, keys in actions:
                    terminal.expect(marker)
                    terminal.send(keys)
                terminal.exit()
            finally:
                terminal.close()

        try:
            until(lambda: server.started, "Fixture Agent Network failed to start")
            asyncio.run(persisted_empty_root(folder,env,model))
            a = cli("--detach", "-s", "read-only", "Alpha fixture start")
            old_lease = lease(aid)
            b = cli("--detach", "-s", "read-only", "Beta fixture start", agent=bid)
            peer_lease = lease(bid)
            assert old_lease and peer_lease and old_lease != peer_lease
            assert a["socket"] != b["socket"] and a["thread_id"] != b["thread_id"]
            until(lambda: ready(aid) and ready(bid), "Initial turns did not finish")
            assert a["codex_home"] == b["codex_home"] == str(home)
            assert a["mcp_name"] == b["mcp_name"] == "agent-network-managed-2"
            assert cli("--detach")["thread_id"] == a["thread_id"] and lease(aid) == old_lease
            assert any("Existing fixture instructions." in json.dumps(r) and
                       "Agent Network: follow the skill" in json.dumps(r) and
                       "Use the configured agent-network-managed-2 MCP" in json.dumps(r)
                       for r in model.requests)
            assert any(t.get("name") == "mcp__agent_network_managed_2" and
                       {"get_messages", "ack_message"} <= {f.get("name") for f in t.get("tools", [])}
                       for r in model.requests for t in r.get("tools", []))
            assert any(t.get("name") == "mcp__unrelated"
                       for r in model.requests for t in r.get("tools", []))
            assert not any(t.get("name") == "mcp__agent_network_managed"
                           for r in model.requests for t in r.get("tools", []))
            print("PASS real two-agent App Server, legacy stdio conflict and alias collision, unrelated MCP, instructions", flush=True)

            # Real model fixture receives a wake for only Alpha. No task body
            # is placed in the queued prompt; ACK remains the model's job.
            start = len(model.requests)
            message = store.send(sender["agent"]["agent_id"], sender["token"], aid, "Private fixture body")
            until(lambda: any(transcript_contains(r, "Agent Network has pending messages")
                              for r in model.requests[start:]), "PUSH did not create a turn")
            wakes = [r for r in model.requests[start:]
                     if transcript_contains(r, "Agent Network has pending messages")]
            assert wakes and all(transcript_contains(r, "Alpha fixture start") for r in wakes)
            assert all(not transcript_contains(r, "Private fixture body") for r in wakes)
            until(lambda: ready(aid), "Wake turn did not finish")
            assert any(m["message_id"] == message["message_id"] for m in store.inbox(aid, first["token"]))
            store.acknowledge(aid, first["token"], message["message_id"])
            print("PASS event-driven PUSH without message body or automatic ACK", flush=True)

            # Actual native TUI on a real PTY, attach with a different env.
            native_env = {**env, "CODEX_HOME": str(folder / "wrong-home")}
            terminal = Terminal([*command, "sessions"], native_env, folder, native=True)
            try:
                terminal.expect(b"Enter: attach")
                terminal.send(b"\r")
                terminal.expect(b"Worked for")
                start = len(model.requests)
                terminal.send(b"Native TUI fixture turn")
                time.sleep(.3)
                terminal.send(b"\r")
                def submitted():
                    terminal.drain()
                    return any(transcript_contains(r, "Native TUI fixture turn") for r in model.requests[start:])
                until(submitted, "Native TUI did not submit a turn")
                until(lambda: ready(aid), "Native TUI turn did not finish")
                # Exercise the REAL /new command; no simulated root event or
                # manual API binding. The peer and durable work must survive.
                old_root = a["thread_id"]
                store.save_context(aid, first["token"], "Saved root context")
                root_task = store.update_task(aid, first["token"], "Root switch fixture", "working")["task_id"]
                root_todo = store.add_todo(aid, first["token"], [{"title":"Preserve TODO"}])["items"][0]
                before_switch = len(model.requests)
                terminal.buffer = b""
                terminal.send(b"/new")
                time.sleep(.3)
                terminal.send(b"\r")
                def switched():
                    terminal.drain()
                    state = cli("status")
                    return (state.get("ready") and state.get("thread_id") != old_root
                            and state.get("state") == "idle"
                            and any(transcript_contains(r, "operator started a fresh conversation")
                                    for r in model.requests[before_switch:]))
                until(switched, "Native /new did not switch the managed root", timeout=45)
                a = cli("status")
                assert store.codex_binding(aid)["thread_id"] == a["thread_id"] != old_root
                runtime = store.runtime_snapshot(aid)
                root_generation = runtime["generation"]
                assert root_generation == 1 and not runtime["codex_recovery_pending"]
                assert lease(aid) == old_lease and lease(bid) == peer_lease
                assert store.admin_read_context(aid)["context"] == "Saved root context"
                assert store._agent(aid)["current_task"] == "Root switch fixture"
                assert store.list_todos(aid, first["token"])["items"] == [root_todo]
                assert store._agent(aid)["current_task"] == "Root switch fixture" and root_task
                recovered = [r for r in model.requests[before_switch:]
                             if transcript_contains(r, "operator started a fresh conversation")]
                assert recovered and all(not transcript_contains(r, "Alpha fixture start") for r in recovered)
                assert any("Use native Codex tools for local code access" in json.dumps(r) for r in recovered)
                # Native TUI continues to use the new conversation.
                start = len(model.requests)
                terminal.send(b"New native root fixture")
                time.sleep(.3)
                terminal.send(b"\r")
                def submitted_new():
                    terminal.drain()
                    return any(transcript_contains(r, "New native root fixture") for r in model.requests[start:])
                until(submitted_new, "New native root could not accept input")
                until(lambda: ready(aid), "New native root did not finish")
                start = len(model.requests)
                new_message = store.send(sender["agent"]["agent_id"], sender["token"], aid, "Second private fixture body")
                def woke_new():
                    terminal.drain()
                    return any(transcript_contains(r, "Agent Network has pending messages")
                               for r in model.requests[start:])
                until(woke_new, "PUSH did not follow the new root")
                new_wakes = [r for r in model.requests[start:] if transcript_contains(r, "Agent Network has pending messages")]
                assert new_wakes and all(transcript_contains(r, "New native root fixture") and
                                         not transcript_contains(r, "Alpha fixture start") and
                                         not transcript_contains(r, "Second private fixture body") for r in new_wakes)
                store.acknowledge(aid, first["token"], new_message["message_id"])
                until(lambda: ready(aid), "New root wake did not finish")
                # Check actual native unload after both subscriptions leave.
                # The direct socket is used only by this isolated test, never
                # by managed UI clients. thread/loaded/list doesn't subscribe.
                async def loaded():
                    async with AppClient(Path(a["socket"]).with_name("native.sock")) as rpc:
                        return (await rpc.request("thread/loaded/list", {}))["data"]
                until(lambda: (terminal.drain(), old_root not in asyncio.run(loaded()))[1],
                      "Retired root remained loaded", timeout=95)
                assert any(old_root in p.name for p in home.rglob("*.jsonl")), "Old transcript missing"
                assert a["thread_id"] in asyncio.run(loaded())
                store.complete_todo(aid, first["token"], root_todo["todo_id"])
                print("PASS native /new, durable CAS, recovery, new user input, PUSH, old root unload and peer isolation", flush=True)
                terminal.send(b"\x03")
                time.sleep(.3)
                terminal.send(b"\x03")
                terminal.expect(b"Enter: attach")
                assert cli("status")["ready"] and lease(aid) == old_lease
                terminal.send(b"s")
                terminal.expect(b"Confirm [y/N]")
                terminal.send(b"y")
                terminal.expect(b"stopped.")
                terminal.send(b"q")
                terminal.exit()
            finally:
                terminal.close()
            print("PASS sessions TUI attach/user turn/detach and confirmed idle stop", flush=True)


            assert not lease(aid) and not Path(a["socket"]).exists()
            assert cli("status", agent=bid)["ready"]
            resumed = cli("resume", "--last", "--detach")
            assert resumed["thread_id"] == a["thread_id"] and lease(aid) != old_lease
            assert lease(bid) == peer_lease
            cli("stop", "--force")
            picker((b"Enter: open", b"r"), (b"previous conversation remains on disk.", b"y\n"),
                   (b"Press Enter to return", b"\n"), (b"Enter: open", b"\r"))
            reset = cli("status")
            assert reset["thread_id"] != a["thread_id"]
            assert store.codex_binding(aid)["thread_id"] == reset["thread_id"]
            until(lambda: ready(aid), "Reset thread did not finish initialization")
            cli("stop")
            chat_url = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000123"
            migrated = store.migrate_runtime(aid, "chatgpt", store.runtime_snapshot(aid), chat_url=chat_url)
            store.save_context(aid, migrated["token"], "Fixture context saved on ChatGPT")
            task = store.update_task(aid, migrated["token"], "Fixture migration work", "working")
            assert cli("--detach", check=False).returncode != 0
            start = len(model.requests)
            # Use the real selector and explicit confirmation to resume the
            # old thread after work on the other platform.
            picker((b"Enter: open", b"\r"), (b"from ChatGPT to Codex?", b"y\n"))
            moved = cli("status")
            assert moved["thread_id"] == reset["thread_id"]
            until(lambda: ready(aid), "Migration recovery turn did not finish")
            assert any(transcript_contains(r, "operator moved this existing Agent Network identity")
                       for r in model.requests[start:])
            state = store.runtime_snapshot(aid)
            assert state["kind"] == "codex" and state["generation"] == root_generation + 2
            assert state["chat_url"] == chat_url and not state["codex_recovery_pending"]
            assert store.admin_read_context(aid)["context"] == "Fixture context saved on ChatGPT"
            assert store._agent(aid)["current_task"] == "Fixture migration work"
            assert task["task_id"] and lease(bid) == peer_lease
            cli("stop")
            # Check explicit noninteractive migration as well.
            store.migrate_runtime(aid, "chatgpt", store.runtime_snapshot(aid), chat_url=chat_url)
            final = cli("--migrate", "--detach", "-s", "read-only")
            assert final["thread_id"] == reset["thread_id"]
            until(lambda: ready(aid), "Second migration recovery did not finish")
            assert store.runtime_snapshot(aid)["generation"] == root_generation + 4
            print("PASS real round-trip migration, explicit confirmation, original thread, saved context and recovery turn", flush=True)
            picker((b"Enter: open", b"n"), (b"Name:", b"Zeta\n"), (b"Role [Developer]:", b"\n"),
                   (b"Team names, comma separated", b"\n"), (b"Purpose (optional):", b"fixture\n"),
                   (b"Create Zeta?", b"y\n"))
            created = store.resolve("Zeta")["agent_id"]
            assert cli("status", agent=created)["ready"]
            # Native Codex TUI records completion of its first-launch
            # accessibility detection in the selected home. Only this
            # observed upstream preference is allowed to differ.
            original = tomllib.loads(before.decode())
            actual = tomllib.loads(config.read_text())
            if actual.get("tui") == {"screen_reader_detection_done": True}:
                actual.pop("tui")
            assert actual == original, "Unexpected persistent configuration change"
            assert not (folder / "wrong-home").exists()
            print("PASS fresh token, persistent server binding, picker reset/create, preserved configuration", flush=True)
        finally:
            for record in store.codex_agents():
                cli("stop", "--force", agent=record["agent_id"], check=False)
            server.should_exit = True
            thread.join(10)
            listener.close()
            model.shutdown()
            model.server_close()
            model_thread.join(5)


if __name__ == "__main__":
    main()
