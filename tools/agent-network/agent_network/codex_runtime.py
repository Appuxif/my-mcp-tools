"""Private local identity, binding and process-control helpers for managed Codex."""
from __future__ import annotations

import contextlib
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import tempfile
import uuid
from urllib.parse import urlencode

from . import cli

ID_KEY = "AGENT_NETWORK_AGENT_ID"
TOKEN_KEY = "AGENT_NETWORK_TOKEN"
NAME_KEY = "AGENT_NETWORK_AGENT_NAME"
CREDENTIAL_KEYS = (ID_KEY, TOKEN_KEY, NAME_KEY)
MAX_CONTROL = 32768
SKILL = Path(__file__).resolve().parents[3] / "skills/agent-network/SKILL.md"


class ManagedError(RuntimeError):
    pass


def identifier(value, label="agent ID"):
    try:
        result = str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ManagedError(f"Expected a UUID for {label}") from None
    if result != value:
        raise ManagedError(f"Expected a canonical UUID for {label}")
    return result


def resolve_agent_id(agent_id):
    """An explicit ID selects an agent, independently of inherited identity."""
    return identifier(agent_id or os.environ.get(ID_KEY, ""))


def admin_request(path, body=None, *, port=None):
    configured_port, admin = cli.load_config()
    if port is not None and port != configured_port:
        raise ManagedError("Port differs from the configured local Agent Network server")
    return cli.request_json(configured_port, admin, path, body, detailed_errors=False)


def codex_agents(port=None, *, include_chatgpt=False):
    path = "/api/v1/cli/runtime/agents" if include_chatgpt else "/api/v1/cli/codex/agents"
    result = admin_request(path, port=port)
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        raise ManagedError("Invalid Codex agent list")
    return result["items"]


def agent_record(agent_id, port=None):
    record = next((r for r in codex_agents(port, include_chatgpt=True)
                   if r.get("agent_id") == agent_id), None)
    if record is None:
        raise ManagedError("Unknown Codex agent; select or create one first")
    return record


def checked_binding(binding):
    if binding is None:
        return None
    if not isinstance(binding, dict):
        raise ManagedError("Invalid saved binding")
    identifier(binding.get("thread_id"), "saved thread ID")
    if not isinstance(binding.get("cwd"), str) or not Path(binding["cwd"]).is_absolute():
        raise ManagedError("Invalid saved working directory")
    return {"thread_id": binding["thread_id"], "cwd": binding["cwd"]}


def migrate_to_codex(record, port=None):
    snapshot = record.get("runtime")
    aid = identifier(record["agent_id"])
    if record.get("kind") != "chatgpt" or not isinstance(snapshot, dict):
        raise ManagedError("Select a ChatGPT agent from the current runtime catalogue")
    if snapshot.get("connected") or snapshot.get("codex_lease_id"):
        raise ManagedError("Stop the ChatGPT agent before migration")
    result = admin_request("/api/v1/cli/runtime/to-codex",
                           {"agent_id": aid, "expected": snapshot}, port=port)
    new = result.get("runtime", {})
    if (result.get("agent_id") != aid or new.get("kind") != "codex" or
            new.get("generation") != snapshot.get("generation", -1) + 1):
        raise ManagedError("Migration result uncertain; refresh the catalogue")
    return new


def mark_recovery_accepted(port, agent_id, generation, token_id):
    return admin_request("/api/v1/cli/runtime/codex-recovered", {
        "agent_id": agent_id, "generation": generation, "token_id": token_id,
    }, port=port).get("recovered") is True


def managed_credential(agent_id, port=None, *, expected_generation=None):
    """Only the trusted local admin CLI may issue a managed credential."""
    configured_port, admin = cli.load_config()
    if port is not None and port != configured_port:
        raise ManagedError("Port differs from the configured local Agent Network server")
    body = {"agent_id": agent_id}
    if expected_generation is not None:
        body["expected_generation"] = expected_generation
    issued = cli.request_json(configured_port, admin, "/api/v1/cli/codex/credentials",
                              body, detailed_errors=False)
    if not isinstance(issued, dict) or issued.get("agent_id") != agent_id:
        raise ManagedError("Unexpected managed credential identity")
    token_id = identifier(issued.get("token_id"), "credential ID")
    token = issued.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{40,256}", token):
        raise ManagedError("Invalid managed credential response")
    return configured_port, token_id, token, checked_binding(issued.get("binding"))


def revoke_managed_credential(port, agent_id, token_id):
    return admin_request("/api/v1/cli/codex/credentials/revoke",
                         {"agent_id": agent_id, "token_id": token_id}, port=port)


def bind_thread(port, agent_id, token_id, thread_id, cwd):
    result = admin_request("/api/v1/cli/codex/binding",
        {"agent_id": agent_id, "token_id": token_id, "thread_id": thread_id, "cwd": cwd},
        port=port)
    if checked_binding(result) != {"thread_id": thread_id, "cwd": cwd}:
        raise ManagedError("Unexpected binding response")


def switch_binding(port, agent_id, token_id, expected_generation, expected_thread_id, thread_id, cwd):
    result = admin_request("/api/v1/cli/codex/binding/switch", {
        "agent_id": agent_id, "token_id": token_id,
        "expected_generation": expected_generation, "expected_thread_id": expected_thread_id,
        "thread_id": thread_id, "cwd": cwd,
    }, port=port)
    if (not isinstance(result, dict) or result.get("agent_id") != agent_id or
            result.get("kind") != "codex" or result.get("codex_lease_id") != token_id or
            result.get("generation") != expected_generation + 1 or
            result.get("codex_recovery_pending") is not True or
            checked_binding(result.get("binding")) != {"thread_id": thread_id, "cwd": cwd}):
        raise ManagedError("Unexpected root switch response; relaunch the agent")
    return result["generation"]


def reset_binding(port, agent_id, expected_thread_id, *, token_id=None):
    body = {"agent_id": agent_id, "expected_thread_id": expected_thread_id}
    if token_id is not None:
        body["token_id"] = token_id
    return admin_request("/api/v1/cli/codex/binding/reset", body, port=port).get("reset") is True


def owner_snapshot(port, agent_id, token):
    """Token-scoped, non-activity metadata; no administrator credential."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/api/v1/agents/hud",
                     headers={"X-Agent-Id": agent_id, "X-Agent-Token": token})
        response = conn.getresponse()
        if response.status != 200:
            raise ManagedError("Agent Network credentials or local server rejected the request")
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ManagedError("Agent metadata too large")
        data = json.loads(raw)
        agents = data.get("agents", [])
        own = next((a for a in agents if a.get("agent_id") == agent_id), None)
        if not own or own.get("kind") != "codex":
            raise ManagedError("Use an existing Dashboard-provisioned Codex agent")
        return own
    finally:
        conn.close()


def authorize_quota_wake(port, agent_id, token, *, channel_id, wake):
    """Check the exact claim over the authenticated loopback HTTP API."""
    generation = wake.get("recovery_generation")
    if type(generation) is not int or generation < 0:
        return "cancelled"
    query = urlencode({
        "channel_id": identifier(channel_id, "wake channel"),
        "wake_id": identifier(wake.get("wake_id"), "wake ID"),
        "task_id": identifier(wake.get("recovery_task_id"), "task ID"),
        "thread_id": identifier(wake.get("recovery_thread_id"), "thread ID"),
        "generation": generation,
    })
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/api/v1/agents/codex/quota-wake/authorize?" + query,
                     headers={"X-Agent-Id": agent_id, "X-Agent-Token": token})
        response = conn.getresponse()
        if response.status == 403:
            return "cancelled"
        if response.status != 200:
            raise ManagedError("Quota recovery authorization unavailable")
        raw = response.read(1025)
        if len(raw) > 1024:
            raise ManagedError("Invalid quota recovery authorization")
        try:
            result = json.loads(raw).get("status")
        except (ValueError, AttributeError, TypeError):
            raise ManagedError("Invalid quota recovery authorization") from None
        if result not in ("authorized", "cancelled", "rate_limited"):
            raise ManagedError("Invalid quota recovery authorization")
        return result
    finally:
        conn.close()


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ManagedError("Expected a private, user-owned runtime directory")
    return path


def state_root():
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return private_dir(root / "agent-network/codex")


def private_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ManagedError("Unsafe session lock")
    return os.fdopen(fd, "r+b")


def read_json(path, default=None):
    try:
        value = json.loads(cli.read_private_file(path))
    except FileNotFoundError:
        return default
    if not isinstance(value, dict):
        raise ManagedError("Invalid local session metadata")
    return value


def write_json(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def runtime_dir(record):
    path = Path(record.get("socket_dir", ""))
    if not path.is_absolute() or not path.name.startswith("an-codex-"):
        raise ManagedError("Invalid runtime directory")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ManagedError("Unsafe runtime directory")
    return path


def read_runtime(root, aid):
    return read_json(root / aid / "runtime.json")


def control(root, aid, action, *, force=False, expected_nonce=None):
    record = read_runtime(root, aid)
    if not record:
        return None
    if expected_nonce is not None and record.get("nonce") != expected_nonce:
        raise ManagedError("Session changed; refresh and select again")
    try:
        directory = runtime_dir(record)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(8 if action == "stop" else 3)
            sock.connect(str(directory / "ctl.sock"))
            sock.sendall(json.dumps({"action": action, "force": force}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                raw = stream.readline(MAX_CONTROL + 1)
        if not raw or len(raw) > MAX_CONTROL:
            raise ManagedError("Invalid local control response")
        result = json.loads(raw)
        if (result.get("agent_id") != aid or result.get("nonce") != record.get("nonce")
                or result.get("socket") != str(directory / "app.sock")):
            raise ManagedError("Unexpected local session identity")
        return result
    except (FileNotFoundError, ConnectionRefusedError):
        return None


def require_stopped(root, aid):
    previous = read_runtime(root, aid)
    if not previous:
        return
    try:
        directory = runtime_dir(previous)
    except FileNotFoundError:
        return
    # A crashed supervisor can leave its native child holding the lock.
    # Check both the new private native socket and the legacy/public one.
    for name in ("native.sock", "app.sock"):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                probe.connect(str(directory / name))
        except (FileNotFoundError, ConnectionRefusedError):
            continue
        raise ManagedError("Stop the existing App Server before resetting or launching")


def reset_stopped_binding(root, aid, thread_id, port=None):
    folder = private_dir(root / aid)
    with private_lock(folder / "run.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ManagedError("Stop the managed Codex runtime before resetting its thread") from None
        require_stopped(root, aid)
        return reset_binding(port, aid, thread_id)


def codex_home():
    """Resolve once in the launcher's cwd, before any change of directory."""
    value = os.environ.get("CODEX_HOME")
    return str((Path(value).expanduser() if value else Path.home() / ".codex").resolve())


def safe_env(aid, token, *, home=None):
    env = {k: v for k, v in os.environ.items() if k not in CREDENTIAL_KEYS}
    return {**env, ID_KEY: aid, TOKEN_KEY: token, "CODEX_HOME": home if home is not None else codex_home()}


def developer_instruction(base, skill=SKILL, *, mcp_name="agent-network"):
    if not skill.is_file():
        raise ManagedError("Agent Network skill file not found")
    text = (
        f"Agent Network: follow the skill at {skill.resolve()}. "
        f"Use the configured {mcp_name} MCP. "
        "For your own Agent Network identity, use only the launcher-provided current "
        "AGENT_NETWORK_AGENT_ID and AGENT_NETWORK_TOKEN environment variables. "
        "Never load, source, search for, or reuse Agent Network credentials from "
        "working-directory files (including .agent.env and .env), other agents, "
        "configuration files, or chat history. Do not override these variables. "
        "If either variable is missing or authentication fails, report the problem "
        "and stop Agent Network operations; never fall back to another identity. "
        "Keep the credentials private. "
        "Use native Codex tools for local code access, file edits, terminal commands, "
        "Git, and tests. Do not use MyMCP for these operations or to bypass native "
        "sandbox or approval restrictions. Use the configured Agent Network MCP "
        "for agent coordination; reserve other MCP tools for capabilities not "
        "provided by native Codex tools. "
        "Load the skill at initialization and on relevant wake events."
    )
    if base is not None and not isinstance(base, str):
        raise ManagedError("Unexpected developer instructions configuration")
    return base if base and text in base else "\n\n".join(x for x in (base, text) if x)
