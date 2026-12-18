"""Opt-in managed Codex sessions, using native App Server and TUI."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from .cli import CLIRequestError
from .codex_runtime import (
    CREDENTIAL_KEYS, MAX_CONTROL, ManagedError, identifier,
    resolve_agent_id, managed_credential, revoke_managed_credential, owner_snapshot, private_dir, state_root, private_lock,
    write_json, agent_record, codex_agents, checked_binding, bind_thread, reset_binding, require_stopped,
    migrate_to_codex, mark_recovery_accepted, authorize_quota_wake,
    read_runtime, control, safe_env, codex_home, developer_instruction,
)

START_TIMEOUT = 120
START_PROMPT = "Initialize this registered Agent Network session."
MIGRATION_PROMPT = (
    "The operator moved this existing Agent Network identity to this Codex conversation (platform migration or fresh root). "
    "Follow the installed Agent Network skill's task-history and migration recovery procedure. "
    "Use the current runtime identity, restore the saved context and reconcile task history, "
    "including any progress since the previous Codex turn. Continue only authorized unfinished work."
)
WAKE_PROMPT = "Agent Network has pending messages. Read your inbox and acknowledge received messages using the Agent Network skill."
QUOTA_RECOVERY_PROMPT = (
    "Agent Network: Codex included usage is available again after a quota interruption. "
    "Read the current task and TODOs, read and acknowledge pending messages, and reconcile work already completed. "
    "Continue only the authorized unfinished task in this conversation. Do not repeat completed actions. "
    "If the task has already finished, report its current state instead of starting new work."
)


def config_args(spec):
    args = []
    for value in spec["config"]:
        args.extend(("-c", value))
    for feature in spec["enable"]:
        args.extend(("--enable", feature))
    for feature in spec["disable"]:
        args.extend(("--disable", feature))
    if spec.get("profile"):
        args.extend(("-c", "profile=" + json.dumps(spec["profile"])))
    return args


def configured_mcp_servers(spec, overrides=()):
    """Use Codex's own config loader, including CLI and profile overrides.

    The JSON may contain sensitive existing MCP settings; retain it only
    in memory and never include subprocess output in errors or diagnostics.
    """
    env = {k: v for k, v in os.environ.items() if k not in CREDENTIAL_KEYS}
    env["CODEX_HOME"] = spec["codex_home"]
    try:
        result = subprocess.run(
            [spec["codex"], "mcp", "list", "--json", *config_args(spec), *overrides],
            cwd=spec["cwd"], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
        )
        rows = json.loads(result.stdout)
        if not isinstance(rows, list):
            raise ValueError()
        servers = {}
        for row in rows:
            name = row["name"]
            if not isinstance(name, str) or name in servers:
                raise ValueError()
            servers[name] = row
        return servers
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        raise ManagedError("Cannot inspect effective Codex MCP configuration") from None


def managed_mcp_config(spec, servers):
    """Never deep-merge a new HTTP transport into an existing MCP entry."""
    name = "agent-network"
    overrides = []
    if name in servers:
        previous = servers[name]
        if previous.get("enabled") is not True or previous.get("disabled_reason"):
            raise ManagedError("Existing Agent Network MCP is disabled; check Codex configuration and policy")
        # Preserve the existing entry, including workspace-managed MCPs.
        # A separate alias avoids deep-merging its transport/auth config.
        # Disabling an existing entry can break account/read on a real
        # ChatGPT account even when the native MCP preflight succeeds.
        name = "agent-network-managed"
        suffix = 2
        while name in servers:
            name = f"agent-network-managed-{suffix}"
            suffix += 1
    overrides.extend(("-c", f"mcp_servers.{name}.url=" +
                      json.dumps(f"http://127.0.0.1:{spec['port']}/mcp")))
    return name, overrides


def prepare_mcp_config(spec):
    existing = configured_mcp_servers(spec)
    name, overrides = managed_mcp_config(spec, existing)
    effective = configured_mcp_servers(spec, overrides)
    entry = effective.get(name, {})
    transport = entry.get("transport") or {}
    url = f"http://127.0.0.1:{spec['port']}/mcp"
    if (entry.get("enabled") is not True or entry.get("disabled_reason")
            or transport.get("type") != "streamable_http" or transport.get("url") != url
            or any(transport.get(key) for key in (
                "bearer_token_env_var", "http_headers", "env_http_headers",
                "http_headers_helper_env_vars", "http_headers_helper",
            ))):
        raise ManagedError("Managed MCP configuration was not accepted by Codex")
    return name, overrides


def startup_command(spec, socket_path, mcp_overrides):
    return [spec["codex"], "app-server", "--listen", "unix://" + str(socket_path),
            *config_args(spec), *mcp_overrides]


async def terminate_process(proc):
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), 8)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


async def serve_control(reader, writer, status, stop, session):
    try:
        raw = await asyncio.wait_for(reader.readline(), 3)
        if len(raw) > MAX_CONTROL:
            return
        command = json.loads(raw)
        action = command.get("action")
        result = status()
        if action == "stop":
            if command.get("force") is True:
                result["stopping"] = True
                stop.set()
            else:
                # Do not let an in-flight queue mutation outlive a timed-out
                # ordinary stop request and unexpectedly stop the runtime.
                try:
                    async with asyncio.timeout(6):
                        async with session.turn_lock:
                            if session.rpc is None or await session.refresh() != "idle":
                                result["error"] = "Agent is not confirmed idle; use --force to stop it"
                            else:
                                queue = await session.rpc.request("thread/queue/list", {
                                    "threadId": session.thread_id, "limit": 1,
                                })
                                if queue.get("data") != [] or queue.get("nextCursor") or session.state != "idle":
                                    result["error"] = "Agent has queued or active turns; finish them before stopping"
                                else:
                                    result["stopping"] = True
                                    stop.set()
                except TimeoutError:
                    result["error"] = "Agent state unavailable; use --force to stop it"
        elif action != "status":
            result["error"] = "Unsupported local control operation"
        writer.write(json.dumps(result).encode() + b"\n")
        await writer.drain()
    except (OSError, ValueError, TypeError, AttributeError, TimeoutError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def network_wakes(session, spec, token, stop):
    """Reconnect the inbox wake channel independently; never poll the inbox."""
    from .codex_adapter import LocalOnlyConnect, validate_server_url
    from .codex_rpc import CodexRPCError

    url = validate_server_url(f"ws://127.0.0.1:{spec['port']}/api/v1/channels/ws")
    seen = {}
    delay = 1
    while not stop.is_set() and not session.rpc.closed.is_set():
        try:
            async with LocalOnlyConnect(url, origin=None, proxy=None, ping_interval=20,
                                        max_size=65536, open_timeout=5) as ws:
                await session.refresh()
                await session.refresh_quota()
                await ws.send(json.dumps({"type": "register", "kind": "codex",
                                          "agent_id": spec["agent_id"], "token": token,
                                          "state": session.wake_state, "quota": session.quota_report()}))
                hello = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if hello.get("type") != "registered":
                    raise ManagedError("Agent Network channel registration denied")
                delay = 1
                session.network_state = "connected"

                async def heartbeat():
                    while not stop.is_set():
                        session.changed.clear()
                        await ws.send(json.dumps({"type": "ping", "state": session.wake_state,
                                                  "quota": session.quota_report()}))
                        await session.refresh_quota()
                        try:
                            await asyncio.wait_for(session.changed.wait(), 20)
                        except TimeoutError:
                            # Snapshot repairs missed notifications, not JSONL polling.
                            await session.refresh()

                async def receive():
                    async for raw in ws:
                        if stop.is_set():
                            return
                        msg = json.loads(raw)
                        kind = msg.get("type")
                        if kind == "error":
                            raise ManagedError("Agent Network rejected adapter message")
                        if kind != "wake":
                            continue
                        wid = msg.get("wake_id")
                        recovery = msg.get("recovery_task_id")
                        if (not isinstance(wid, str) or not wid or
                                msg.get("agent_id") != spec["agent_id"] or
                                type(msg.get("pending_count")) is not int or
                                msg["pending_count"] < 0 or
                                (msg["pending_count"] == 0 and not recovery)):
                            continue
                        if wid in seen:
                            result = "duplicate"
                        else:
                            seen[wid] = None
                            if len(seen) > 256:
                                seen.pop(next(iter(seen)))
                            try:
                                if recovery:
                                    async def authorize():
                                        return await asyncio.to_thread(
                                            authorize_quota_wake, spec["port"], spec["agent_id"], token,
                                            channel_id=hello.get("channel_id"), wake=msg)
                                    result = await session.queue_wake(
                                        wid, QUOTA_RECOVERY_PROMPT, stop=stop, recovery=True,
                                        expected_thread_id=msg.get("recovery_thread_id"),
                                        completed_turn_id=msg.get("recovery_completed_turn_id"),
                                        authorize=authorize)
                                else:
                                    result = await session.queue_wake(wid, WAKE_PROMPT, stop=stop)
                            except (CodexRPCError, ManagedError, OSError):
                                result = "unknown"
                        await ws.send(json.dumps({"type": "wake_result",
                                                  "wake_id": wid, "status": result}))

                tasks = [asyncio.create_task(heartbeat()), asyncio.create_task(receive()),
                         asyncio.create_task(stop.wait()), asyncio.create_task(session.rpc.closed.wait())]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except ManagedError:
            # A denied operation is not a transient failure. Keep the TUI
            # available, but require an explicit restart to restore PUSH.
            session.network_state = "denied"
            print("Agent Network rejected PUSH; stop and relaunch with valid identity", flush=True)
            return
        except Exception:
            session.network_state = "disconnected"
            print("Agent Network PUSH disconnected; retrying local connection", flush=True)
        if not stop.is_set() and not session.rpc.closed.is_set():
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass
            delay = min(30, delay * 2)


async def supervise(spec, token, token_id, directory, lock_fd):
    from .codex_rpc import AppClient, Session, CodexRPCError, channel_state

    session = Session()
    session.enable_quota()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    proc = None
    ctl = None
    tui_server = None
    ready = False
    mcp_name = None
    cwd = spec["cwd"]
    reserved = None
    turn_attempted = False

    def status():
        return {"agent_id": spec["agent_id"], "nonce": spec["nonce"],
                "ready": ready and not stop.is_set(), "state": session.state,
                "network": session.network_state, "codex_quota": session.quota_report(),
                "thread_id": session.thread_id, "cwd": session.cwd or cwd,
                "socket": str(directory / "app.sock"), "codex": spec["codex"],
                "codex_home": spec["codex_home"], "mcp_name": mcp_name}

    try:
        await asyncio.to_thread(owner_snapshot, spec["port"], spec["agent_id"], token)
        mcp_name, overrides = await asyncio.to_thread(prepare_mcp_config, spec)
        if stop.is_set():
            raise ManagedError("Launch cancelled")
        # The child also holds the singleton lock if the supervisor dies.
        proc = await asyncio.create_subprocess_exec(
            *startup_command(spec, directory / "native.sock", overrides), cwd=cwd,
            env=safe_env(spec["agent_id"], token, home=spec["codex_home"]), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(lock_fd,),
        )
        for _ in range(200):
            if stop.is_set() or proc.returncode is not None:
                raise ManagedError("App Server stopped during startup")
            if (directory / "native.sock").is_socket():
                break
            await asyncio.sleep(.05)
        else:
            raise ManagedError("App Server socket did not appear")
        ctl = await asyncio.start_unix_server(
            lambda r, w: serve_control(r, w, status, stop, session),
            path=str(directory / "ctl.sock"), limit=MAX_CONTROL)
        async with AppClient(directory / "native.sock", session.on_event) as rpc:
            session.rpc = rpc
            # The native TUI performs this account bootstrap. Check it
            # before allocating a thread or submitting any model turn.
            try:
                await rpc.request("account/read", {"refreshToken": False})
            except CodexRPCError as exc:
                raise ManagedError(f"Codex account bootstrap failed: {exc}") from None
            config = (await rpc.request("config/read", {"cwd": cwd})).get("config", {})
            params = {"cwd": cwd, "developerInstructions": developer_instruction(config.get("developer_instructions"), mcp_name=mcp_name)}
            for key in ("model", "sandbox", "approvalPolicy"):
                if spec.get(key) is not None:
                    params[key] = spec[key]
            if spec.get("thread_id"):
                # Reserve before loading; never open another agent's thread.
                await asyncio.to_thread(bind_thread, spec["port"], spec["agent_id"],
                                        token_id, spec["thread_id"], cwd)
                if not spec["binding"]:
                    reserved = spec["thread_id"]
                params.update(threadId=spec["thread_id"], excludeTurns=True)
                result = await rpc.request("thread/resume", params)
            else:
                result = await rpc.request("thread/start", {**params, "ephemeral": False})
            thread = result["thread"]
            tid = identifier(thread["id"], "Codex thread ID")
            if spec.get("thread_id") and spec["thread_id"] != tid:
                raise ManagedError("App Server resumed an unexpected thread")
            session.thread_id = tid
            cwd = thread.get("cwd") or cwd
            session.cwd = cwd
            await asyncio.to_thread(bind_thread, spec["port"], spec["agent_id"], token_id, tid, cwd)
            if not spec.get("thread_id"):
                reserved = tid
            session.set_state(channel_state(thread.get("status")))
            # Verify actual native MCP discovery (not merely config syntax).
            inventory = await rpc.request("mcpServerStatus/list", {
                "threadId": tid, "serverName": mcp_name, "detail": "toolsAndAuthOnly",
            }, timeout=45)
            native = next((item for item in inventory.get("data", [])
                           if item.get("name") == mcp_name), None)
            url = f"http://127.0.0.1:{spec['port']}/mcp"
            if (not native or not {"get_messages", "ack_message"} <= set(native.get("tools", {}))
                    or native.get("httpUrl", url) != url):
                raise ManagedError("The required local Agent Network MCP tools are unavailable")
            # Require the native queue API for safe non-steering wake delivery.
            queue = await rpc.request("thread/queue/list", {"threadId": tid, "limit": 1})
            if not isinstance(queue.get("data"), list):
                raise ManagedError("Codex native queue API is unavailable")
            if stop.is_set():
                raise ManagedError("Launch cancelled")
            prompt = spec.get("prompt")
            if spec.get("restore_context"):
                prompt = MIGRATION_PROMPT + ("\n\n" + prompt if prompt else "")
            elif not spec.get("thread_id"):
                prompt = prompt or START_PROMPT
            if prompt:
                turn_attempted = True
                if not await session.start_turn(prompt, stop=stop):
                    raise ManagedError("Cannot submit the initial prompt: thread is not idle")
                if spec.get("restore_context"):
                    # Acceptance is not proof of completion; a failed acknowledgement
                    # leaves recovery pending for the next launch.
                    try:
                        await asyncio.to_thread(mark_recovery_accepted, spec["port"],
                                                spec["agent_id"], spec["generation"], token_id)
                    except Exception:
                        print("Recovery acknowledgement unavailable; next launch may repeat it", flush=True)
            from .codex_proxy import TuiProxy
            proxy = TuiProxy(session, spec, token_id, stop, params["developerInstructions"], directory / "native.sock")
            tui_server = await proxy.listen(directory / "app.sock")
            ready = True
            print("Managed Codex session ready", flush=True)
            wakes = asyncio.create_task(network_wakes(session, spec, token, stop))
            from .codex_compact import run_idle_compact
            compact = asyncio.create_task(run_idle_compact(
                session, proxy, lambda: asyncio.to_thread(
                    owner_snapshot, spec["port"], spec["agent_id"], token), stop))
            tasks = [asyncio.create_task(stop.wait()), asyncio.create_task(rpc.closed.wait()),
                     asyncio.create_task(proc.wait())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stop.set()
                tasks.extend((wakes, compact))
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (ManagedError, CodexRPCError) as exc:
        print(f"Managed Codex startup/runtime failed: {exc}", flush=True)
        return 1
    finally:
        stop.set()
        if ctl:
            ctl.close()
            await ctl.wait_closed()
        if tui_server:
            tui_server.close()
            await tui_server.wait_closed()
        await terminate_process(proc)
        if reserved and not ready and not turn_attempted:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(reset_binding, spec["port"], spec["agent_id"],
                                        reserved, token_id=token_id)
    return 0


def worker():
    """Private child entrypoint; issue a fresh credential under the runtime lock."""
    spec = json.loads(sys.stdin.readline(MAX_CONTROL))
    aid = identifier(spec["agent_id"])
    root = state_root()
    folder = private_dir(root / aid)
    with private_lock(folder / "run.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        require_stopped(root, aid)
        directory = Path(tempfile.mkdtemp(prefix="an-codex-"))
        if len(os.fsencode(directory / "native.sock")) >= 100:
            directory.rmdir()
            raise ManagedError("Unix socket path too long")
        token_id = None
        try:
            # Issue only after the singleton lock and orphan check. A second
            # launcher must not invalidate the active runtime's credential.
            port, token_id, token, binding = managed_credential(
                aid, spec.get("port"), expected_generation=spec.get("generation"))
            spec["port"] = port
            if binding != spec["binding"]:
                raise ManagedError("Thread binding changed during launch; select the agent again")
            runtime = agent_record(aid, port).get("runtime", {})
            if runtime.get("kind") != "codex" or runtime.get("codex_lease_id") != token_id:
                raise ManagedError("Runtime changed during startup; select the agent again")
            spec["generation"] = runtime["generation"]
            spec["restore_context"] = runtime.get("codex_recovery_pending", False)
            record = {"socket_dir": str(directory), "nonce": spec["nonce"]}
            write_json(folder / "runtime.json", record)
            return asyncio.run(supervise(spec, token, token_id, directory, lock.fileno()))
        finally:
            if token_id is not None:
                try:
                    revoke_managed_credential(spec["port"], aid, token_id)
                except Exception:
                    print("Managed credential cleanup unavailable; next launch replaces it", flush=True)
            with contextlib.suppress(FileNotFoundError):
                (folder / "runtime.json").unlink()
            shutil.rmtree(directory)


def launch(root, spec):
    folder = private_dir(root / spec["agent_id"])
    fd, log_path = tempfile.mkstemp(dir=folder, prefix="launch-", suffix=".log")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-m", "agent_network.codex_managed", "_worker"],
            stdin=subprocess.PIPE, stdout=fd, stderr=fd,
            start_new_session=True, env={k:v for k,v in os.environ.items() if k not in CREDENTIAL_KEYS},
        )
    finally:
        os.close(fd)
    try:
        raw = (json.dumps(spec) + "\n").encode()
        if len(raw) >= MAX_CONTROL:
            raise ManagedError("Launch configuration too large")
        proc.stdin.write(raw)
        proc.stdin.close()
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline and proc.poll() is None:
            status = control(root, spec["agent_id"], "status")
            if status and status["nonce"] == spec["nonce"] and status.get("ready"):
                return status
            time.sleep(.15)
        raise ManagedError(f"Managed Codex did not become ready; see {log_path}")
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        raise


def attach(status):
    if not status.get("ready") or not status.get("thread_id"):
        raise ManagedError("Managed Codex session is not ready")
    # Native TUI is an independent client; credentials stay in App Server.
    env = {k: v for k, v in os.environ.items() if k not in CREDENTIAL_KEYS}
    env["CODEX_HOME"] = status["codex_home"]
    return subprocess.call([status["codex"], "--remote", "unix://" + status["socket"],
                            "resume", status["thread_id"]], cwd=status["cwd"], env=env)


def stop_session(root, aid, *, force=False, expected_nonce=None):
    result = control(root, aid, "stop", force=force, expected_nonce=expected_nonce)
    if not result:
        raise ManagedError("No running managed session")
    if result.get("error"):
        raise ManagedError(result["error"])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        current = read_runtime(root, aid)
        if current is None:
            return
        if current.get("nonce") != result["nonce"]:
            raise ManagedError("Original session exited; a replacement is already running")
        time.sleep(.1)
    raise ManagedError("Stop requested; session has not exited")


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="agent-network-cli codex",
        description="Select/create an Agent Network identity and manage its local Codex App Server.")
    parser.add_argument("--agent-id", "--agent_id", help="Existing Agent Network agent UUID")
    parser.add_argument("--port", type=int, help="Verify the configured local Agent Network port")
    parser.add_argument("--detach", action="store_true", help="Start without opening the native TUI")
    parser.add_argument("--migrate", action="store_true", help="Explicitly move a stopped ChatGPT identity to Codex")
    parser.add_argument("--force", action="store_true", help="Allow stop to interrupt a turn")
    parser.add_argument("--json", action="store_true", help="List sessions as JSON instead of TUI")
    parser.add_argument("--codex-bin", default="codex", help="Codex executable")
    parser.add_argument("-C", "--cd", type=Path, help="Working directory")
    parser.add_argument("-m", "--model")
    parser.add_argument("-p", "--profile")
    parser.add_argument("-s", "--sandbox", choices=("read-only","workspace-write","danger-full-access"))
    parser.add_argument("-a", "--ask-for-approval", choices=("on-request","never","untrusted"))
    parser.add_argument("-c", "--config", action="append", default=[])
    parser.add_argument("--enable", action="append", default=[])
    parser.add_argument("--disable", action="append", default=[])
    parser.add_argument("--last", action="store_true", help="Resume this agent's saved thread only")
    parser.add_argument("words", nargs="*", help="Initial prompt, resume UUID, attach, status, stop or sessions")
    args = parser.parse_intermixed_args(argv)
    words = list(args.words)
    unsupported = {"exec", "e", "review", "login", "logout", "mcp", "plugin",
                   "app-server", "remote-control", "completion", "update",
                   "doctor", "sandbox", "debug", "apply", "a", "queue",
                   "archive", "delete", "unarchive", "fork", "cloud", "agents",
                   "features", "exec-server", "migrate-rollouts", "migrate-nfs-db"}
    if words and words[0] in unsupported:
        parser.error("Use the original codex CLI for that native subcommand")
    action = words.pop(0) if words and words[0] in ("resume","attach","status","stop","sessions") else "start"
    tid = None
    if action == "resume" and not args.last:
        if not words:
            parser.error("resume requires an explicit thread UUID or --last")
        tid = identifier(words.pop(0), "Codex thread ID")
    if action in ("attach","status","stop","sessions") and words:
        parser.error("Unexpected arguments for managed session command")
    if args.last and action != "resume":
        parser.error("--last is only valid with resume")
    if args.force and action != "stop":
        parser.error("--force is only valid with stop")
    if args.json and action != "sessions":
        parser.error("--json is only valid with sessions")
    if args.migrate and action not in ("start", "resume"):
        parser.error("--migrate is only valid when launching a session")
    return args, action, tid, " ".join(words) or None


def main(agent_id, argv):
    try:
        args, action, thread_id, prompt = parse_args(argv)
        if agent_id and args.agent_id and agent_id != args.agent_id:
            raise ManagedError("Conflicting agent IDs")
        agent_id = agent_id or args.agent_id
        root = state_root()
        if action == "sessions":
            from .codex_picker import manage_sessions, session_rows
            if not args.json and sys.stdin.isatty() and sys.stdout.isatty():
                return manage_sessions(root, args.port, attach_session=attach,
                                       stop_session=stop_session)
            items = []
            for record, live in session_rows(root, args.port):
                items.append({"agent_id": record["agent_id"], "name": record["name"],
                              **(record.get("binding") or {}),
                              "running": bool(live), "state": (live or {}).get("state", "unknown")})
                quota = (live or {}).get("codex_quota") or record.get("codex_quota")
                if quota:
                    items[-1]["codex_quota"] = quota
            print(json.dumps(items))
            return 0
        if agent_id is None and action in ("start", "resume", "attach"):
            from .codex_picker import choose_agent
            agent_id = choose_agent(root, args.port, include_chatgpt=action != "attach")
            if agent_id is None:
                return 0
        aid = resolve_agent_id(agent_id)
        live = control(root, aid, "status")
        if action == "status":
            print(json.dumps(live or {"agent_id": aid, "running": False,
                                     "binding": checked_binding(agent_record(aid, args.port).get("binding"))}))
            return 0
        if action == "stop":
            stop_session(root, aid, force=args.force)
            print("Managed Codex stopped")
            return 0
        if live:
            if not live.get("ready"):
                raise ManagedError("Managed session is still starting or stopping")
            if thread_id and thread_id != live.get("thread_id"):
                raise ManagedError("Another thread is already bound to this agent")
            if prompt or any((args.cd,args.model,args.profile,args.sandbox,args.ask_for_approval,
                              args.config,args.enable,args.disable)):
                raise ManagedError("Session already running; use the native TUI or stop before changing launch options")
            if args.detach:
                print(json.dumps(live))
                return 0
            return attach(live)
        if action == "attach":
            raise ManagedError("No running managed session; launch or resume first")
        record = agent_record(aid, args.port)
        binding = checked_binding(record.get("binding"))
        if binding and thread_id and binding["thread_id"] != thread_id:
            raise ManagedError("Agent already bound to a different Codex thread")
        if binding:
            thread_id = binding["thread_id"]
        elif args.last:
            raise ManagedError("No saved thread for this agent")
        codex = shutil.which(args.codex_bin)
        if not codex:
            raise ManagedError("Codex executable not found")
        cwd = (args.cd or (Path(binding["cwd"]) if binding else Path.cwd())).resolve(strict=True)
        if not cwd.is_dir():
            raise ManagedError("Expected an existing working directory")
        runtime = record.get("runtime", {})
        if record.get("kind") == "chatgpt":
            require_stopped(root, aid)
            if not args.migrate and (not sys.stdin.isatty() or not sys.stdout.isatty() or
                    input(f"Migrate {record['name']} from ChatGPT to Codex? "
                          "Stop the old chat first; previous credentials will be revoked. [y/N]: ").strip().lower() != "y"):
                raise ManagedError("Migration not confirmed; use --migrate for explicit noninteractive transfer")
            runtime = migrate_to_codex(record, args.port)
        spec = {"agent_id": aid, "thread_id": thread_id, "binding": binding, "cwd": str(cwd),
                "generation": runtime.get("generation"),
                "codex": codex, "codex_home": codex_home(), "port": args.port,
                "model": args.model, "sandbox": args.sandbox,
                "approvalPolicy": args.ask_for_approval, "profile": args.profile,
                "config": args.config, "enable": args.enable, "disable": args.disable,
                "prompt": prompt, "nonce": str(uuid.uuid4())}
        status = launch(root, spec)
        if args.detach:
            print(json.dumps(status))
            return 0
        return attach(status)
    except ManagedError as exc:
        print(f"Agent Network Codex: {exc}", file=sys.stderr)
        return 1
    except CLIRequestError as exc:
        # Managed HTTP requests deliberately suppress response details. Show
        # the numeric status only, never a raw response or credential.
        status = str(exc).split(";", 1)[0].split(":", 1)[0]
        if status.startswith("HTTP ") and len(status) == 8 and status[5:].isascii() and status[5:].isdigit():
            print(f"Agent Network Codex request failed ({status}). Check server and refresh the agent list before retrying.", file=sys.stderr)
        else:
            print("Agent Network Codex request failed. Check local identity, session and configuration.", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, RuntimeError, EOFError, http.client.HTTPException, KeyboardInterrupt):
        print("Agent Network Codex request failed. Check local identity, session and configuration.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if sys.argv[1:] != ["_worker"]:
        sys.exit(2)
    try:
        sys.exit(worker())
    except Exception:
        print("Managed Codex worker failed; check session configuration", file=sys.stderr)
        sys.exit(1)
