"""Trusted local HTTP client for Agent Network operations and Jobs."""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import os
from pathlib import Path
import stat
import sys
from urllib.parse import quote


DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[1] / "data" / "admin-token"
CONFIG_FILE = Path.home() / ".config" / "agent-network" / "cli.json"


def read_private_file(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Expected a private user-owned regular file")
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("Configuration file too large")
    return data


def load_config():
    try:
        config = json.loads(read_private_file(CONFIG_FILE))
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict) or set(config) - {"port", "admin_token_file"}:
        raise ValueError("Invalid CLI configuration")
    port = config.get("port", 8787)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    path = Path(config.get("admin_token_file", DEFAULT_TOKEN_FILE)).expanduser()
    if not path.is_absolute():
        raise ValueError("Expected an absolute admin token file path")
    token = read_private_file(path).strip()
    if not 40 <= len(token) <= 256:
        raise ValueError("Invalid admin credential")
    return port, token


class CLIRequestError(RuntimeError):
    pass


class JobRequestError(CLIRequestError):
    pass


MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = 1024 * 1024


def request_json(port, token, path, body=None, *, detailed_errors=True,
                 max_response=MAX_RESPONSE_BYTES):
    """One direct loopback HTTP request, without retries, proxies or redirects."""
    auth = base64.b64encode(("admin:" + token).encode("utf-8")).decode("ascii")
    headers = {"Authorization": "Basic " + auth, "Accept": "application/json"}
    payload = None
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False, allow_nan=False)
        if token in raw:
            raise ValueError("Do not include credentials in arguments")
        payload = raw.encode("utf-8")
        if len(payload) > MAX_REQUEST_BYTES:
            raise ValueError("CLI request too large")
        headers["Content-Type"] = "application/json"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET" if body is None else "POST", path,
                           body=payload, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            message = f"HTTP {response.status}"
            if detailed_errors and 400 <= response.status < 600:
                try:
                    error = json.loads(response.read(16385))
                    detail = error.get("detail") if isinstance(error, dict) else None
                    if isinstance(detail, str):
                        # Only the local API's short error text, not raw body/traceback.
                        message += ": " + detail.replace(token, "[REDACTED]")[:1000]
                except (ValueError, UnicodeError, RecursionError):
                    pass
            raise CLIRequestError(message + "; check server before retrying")
        payload = response.read(max_response + 1)
        if len(payload) > max_response:
            raise ValueError("CLI response too large")
        return json.loads(payload)
    finally:
        connection.close()


def request_job(port: int, token: str, request: dict) -> dict:
    # Preserve the established standalone Jobs interface (including old servers).
    operation = request["op"]
    if operation not in ("run-job", "get-job", "cancel-job"):
        raise ValueError("Unknown job operation")
    body = {k: v for k, v in request.items() if k != "op"}
    try:
        result = request_json(port, token, "/api/v1/dashboard/jobs/" + operation,
                              body, detailed_errors=False, max_response=1024 * 1024)
    except CLIRequestError as exc:
        raise JobRequestError(str(exc)) from None
    if not isinstance(result, dict) or not result.get("job_id") or result.get("agent_id") != body["agent_id"]:
        raise ValueError("Invalid job response")
    if operation != "run-job" and result["job_id"] != body["job_id"]:
        raise ValueError("Unexpected job ID")
    return result


def tool_name(value):
    name = value.replace("-", "_")
    if not name or not name.isascii() or not all(c.isalnum() or c == "_" for c in name):
        raise ValueError("Invalid tool name")
    return name


def tool_schema(port, token, name):
    result = request_json(port, token, "/api/v1/cli/tools/" + quote(name, safe=""))
    if not isinstance(result, dict) or result.get("name") != name or not isinstance(result.get("inputSchema"), dict):
        raise ValueError("Invalid tool schema")
    return result


def read_arguments(value=None, filename=None):
    if filename is not None:
        with open(filename, "rb") as stream:
            data = stream.read(MAX_REQUEST_BYTES + 1)
    elif value == "-":
        data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    else:
        data = (value if value is not None else "{}").encode("utf-8")
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("CLI input too large")
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("Tool arguments must be a JSON object")
    return result


def schema_value_type(schema):
    kind = schema.get("type")
    if kind is None and "anyOf" in schema:
        options = [item for item in schema["anyOf"] if item.get("type") != "null"]
        if len(options) == 1:
            return schema_value_type(options[0])
    if kind == "integer":
        return int
    if kind == "number":
        return float
    if kind == "string":
        return str
    # Composite/boolean values use JSON. The server validates the real schema.
    return json.loads


def named_arguments(op, descriptor, argv):
    """Generate convenience flags from the live server schema, no duplicated signatures."""
    schema = descriptor["inputSchema"]
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    parser = argparse.ArgumentParser(prog="agent-network-cli " + op,
                                     description=descriptor.get("description", ""))
    for name, spec in properties.items():
        parser.add_argument("--" + name.replace("_", "-"), dest=name,
                            required=name in required, type=schema_value_type(spec),
                            default=argparse.SUPPRESS,
                            help=spec.get("description") or (
                                "default: " + str(spec["default"]) if "default" in spec else None))
    return vars(parser.parse_args(argv))


def call_tool(port, token, agent_id, name, arguments):
    return request_json(port, token, "/api/v1/cli/call",
                        {"agent_id": agent_id, "tool": name, "arguments": arguments})


def positive_timeout(value):
    try:
        result = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Timeout must be a positive finite number") from None
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("Timeout must be a positive finite number")
    return result


def job_arguments(op, argv):
    parser = argparse.ArgumentParser(prog="agent-network-cli " + op,
        description="Deprecated; use run-job-chain." if op == "run-job" else None)
    if op == "run-job":
        parser.add_argument("--command", required=True, help="Bash command or compound script")
        parser.add_argument("--cwd", type=Path, default=Path.cwd())
        parser.add_argument("--name", default="Shell command")
        parser.add_argument("--timeout", type=positive_timeout, default=600.0, help="Seconds (default: 600)")
    else:
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("job_id", nargs="?")
        group.add_argument("--job-id", dest="named_job_id", help="Job ID (alternative to positional ID)")
    args = vars(parser.parse_args(argv))
    if op == "run-job":
        args["cwd"] = str(args["cwd"].resolve())
    else:
        args["job_id"] = args.pop("named_job_id") or args["job_id"]
    return args


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="agent-network-cli",
        description="Local Agent Network fallback. JSON output; no agent token needed.",
        epilog="Commands: tools, schema TOOL, doctor, call TOOL [--json JSON|--file PATH], "
               "run-job-chain, get-job, cancel-job (legacy run-job is deprecated), or any tool name with hyphens and named flags "
               "(e.g. get-messages --limit 30). Use tools to discover all commands. "
               "Pass --agent-id before the command; use --json - to read stdin. "
               "Use codex --help for managed Codex sessions.")
    parser.add_argument("--agent-id", help="Your existing agent ID (required for calls)")
    parser.add_argument("op", metavar="COMMAND")
    parser.add_argument("args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    op = args.op
    if op == "codex":
        # The script may be invoked through PATH while an unrelated project
        # virtualenv is active. Use Agent Network's own interpreter, not
        # merely any interpreter whose prefix differs from base_prefix.
        # Compare environment directories: resolving the executable itself
        # would collapse venv symlinks to the same system Python.
        venv = Path(__file__).resolve().parents[1] / ".venv"
        python = venv / "bin/python"
        if python.is_file() and Path(sys.prefix).resolve() != venv.resolve():
            try:
                os.execv(str(python), [str(python), "-I", "-m", "agent_network.cli",
                    *(["--agent-id", args.agent_id] if args.agent_id else []),
                    "codex", *args.args])
            except OSError:
                print("Agent Network Codex: cannot start the project virtualenv; "
                      "check the Agent Network Python installation.", file=sys.stderr)
                return 1
        from .codex_managed import main as codex_main
        return codex_main(args.agent_id, args.args)
    try:
        if op in ("run-job", "get-job", "cancel-job"):
            values = job_arguments(op, args.args)
            if not args.agent_id:
                parser.error("--agent-id is required for calls")
            port, token = load_config()
            result = request_job(port, token, {"op": op, "agent_id": args.agent_id, **values})
        elif op in ("tools", "doctor"):
            sub = argparse.ArgumentParser(prog="agent-network-cli " + op)
            sub.parse_args(args.args)
            port, token = load_config()
            catalog = request_json(port, token, "/api/v1/cli/tools")
            if not isinstance(catalog, dict) or not isinstance(catalog.get("tools"), list):
                raise ValueError("Invalid tool catalog")
            result = catalog if op == "tools" else {
                "ok": True, "port": port, "tools": len(catalog["tools"]),
                "jobs_enabled": any(tool.get("name") in ("run_job_chain", "run_job") for tool in catalog["tools"]),
            }
        elif op == "schema":
            sub = argparse.ArgumentParser(prog="agent-network-cli schema")
            sub.add_argument("tool")
            parsed = sub.parse_args(args.args)
            port, token = load_config()
            result = tool_schema(port, token, tool_name(parsed.tool))
        elif op == "call":
            sub = argparse.ArgumentParser(prog="agent-network-cli call")
            sub.add_argument("tool")
            group = sub.add_mutually_exclusive_group()
            group.add_argument("--json", help="JSON object; '-' reads stdin")
            group.add_argument("--file", help="Read a JSON object from a file")
            parsed = sub.parse_args(args.args)
            if not args.agent_id:
                parser.error("--agent-id is required for calls")
            values = read_arguments(parsed.json, parsed.file)
            port, token = load_config()
            result = call_tool(port, token, args.agent_id, tool_name(parsed.tool), values)
        else:
            port, token = load_config()
            name = tool_name(op)
            values = named_arguments(op, tool_schema(port, token, name), args.args)
            if not args.agent_id:
                parser.error("--agent-id is required for calls")
            result = call_tool(port, token, args.agent_id, name, values)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except CLIRequestError as error:
        print(f"Agent Network CLI: {error}.", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, RuntimeError, EOFError, http.client.HTTPException, KeyboardInterrupt):
        print("Agent Network CLI request failed. Check local configuration, server and arguments. "
              "If a write was attempted, check its result before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
