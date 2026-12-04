"""Trusted local HTTP client for the existing Agent Network JobRunner."""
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


class JobRequestError(RuntimeError):
    pass


def request_job(port: int, token: str, request: dict) -> dict:
    # Direct loopback HTTP: no proxies, redirects, remote hosts or retries.
    operation = request["op"]
    if operation not in ("run-job", "get-job", "cancel-job"):
        raise ValueError("Unknown job operation")
    body = {k: v for k, v in request.items() if k != "op"}
    auth = base64.b64encode(("admin:" + token).encode("utf-8")).decode("ascii")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("POST", "/api/v1/dashboard/jobs/" + operation,
                           body=json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                           headers={"Authorization": "Basic " + auth,
                                    "Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise JobRequestError(f"HTTP {response.status}; check local server configuration and Dashboard before retrying")
        payload = response.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise ValueError("Job response too large")
        result = json.loads(payload)
        if not isinstance(result, dict) or not result.get("job_id") or result.get("agent_id") != body["agent_id"]:
            raise ValueError("Invalid job response")
        if operation != "run-job" and result["job_id"] != body["job_id"]:
            raise ValueError("Unexpected job ID")
        return result
    finally:
        connection.close()


def positive_timeout(value):
    try:
        result = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Timeout must be a positive finite number") from None
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("Timeout must be a positive finite number")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-network-cli",
                                     description="Local supervised job client")
    parser.add_argument("--agent-id", required=True, help="Existing notification owner ID")
    sub = parser.add_subparsers(dest="op", required=True)
    run = sub.add_parser("run-job", help="Start a supervised job (returns immediately)")
    run.add_argument("--command", required=True, help="Bash command or compound script")
    run.add_argument("--cwd", type=Path, default=Path.cwd())
    run.add_argument("--name", default="Shell command")
    run.add_argument("--timeout", type=positive_timeout, default=600.0, help="Seconds (default: 600)")
    get = sub.add_parser("get-job", help="Read job status and log path")
    get.add_argument("job_id")
    cancel = sub.add_parser("cancel-job", help="Request cancellation of an owned job")
    cancel.add_argument("job_id")
    args = parser.parse_args(argv)
    try:
        port, token = load_config()
        request = {"op": args.op, "agent_id": args.agent_id}
        if args.op == "run-job":
            request.update(command=args.command, cwd=str(args.cwd.resolve()),
                           name=args.name, timeout=args.timeout)
        else:
            request["job_id"] = args.job_id
        if any(token in value for value in request.values() if isinstance(value, str)):
            raise ValueError("Do not include credentials in job arguments")
        result = request_job(port, token, request)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except JobRequestError as error:
        print(f"Agent Network CLI: {error}.", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, RuntimeError, EOFError, http.client.HTTPException, KeyboardInterrupt):
        print("Agent Network CLI request failed. Check local configuration, server opt-in and arguments. "
              "If launch was attempted, check Dashboard before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
