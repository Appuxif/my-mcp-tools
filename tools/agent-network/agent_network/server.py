"""One native MCP server, one durable inbox, optional sidecar wake channels.

The WebSocket adapter protocol is intentionally independent from MCP:
agents call MCP directly; adapters only report UI state and receive wake hints.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import functools
import inspect
import json
import math
import os
import re
import secrets
import stat
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Request, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from mcp.server.mcpserver import MCPServer, Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .store import InvalidAgentToken, LocalAgentAccess, Store, digest, opaque_id
from .operations import build_operations, mcp_wire_signature
from .job_runner import JobRunner
from .telegram_bot import TelegramConfig, run_telegram


class JobStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str = Field(min_length=1, max_length=100000)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    fail_fast: bool = True


@dataclass
class Config:
    database: str = "data/agent-network.db"
    inactive_seconds: float = 10.0
    wake_cooldown_seconds: float = 90.0
    wake_scan_seconds: float = 2.0
    maintenance_seconds: float = 300.0
    admin_token_file: str = ""  # default: alongside the private SQLite database
    enable_local_jobs: bool = False
    telegram: TelegramConfig | None = None


class AgentCreate(BaseModel):
    name: str
    role: str
    kind: str = "chatgpt"
    purpose: str = ""
    description: str = ""
    agent_id: str = ""
    token: str = ""


class AdminAgentCreate(BaseModel):
    name: str
    role: str
    kind: str = "other"
    purpose: str = ""
    description: str = ""
    instructions: str = ""
    teams: list[str]


class AgentInstructionsUpdate(BaseModel):
    instructions: str
    expected_revision: int


class AgentChatCredentialRequest(BaseModel):
    chat_url: str
    replace_existing: bool = False


class RuntimeMigrationRequest(BaseModel):
    expected: dict
    chat_url: str


class AgentChatTransferRequest(BaseModel):
    source_token_id: str = ""
    old_chat_url: str
    new_chat_url: str
    legacy_primary_token: str = ""
    admin_recovery: bool = False
    expected_source_token_id: str | None = None
    expected_source_chat_url: str | None = None


class ExtensionChatAgentCreate(BaseModel):
    name: str
    role: str
    purpose: str = ""
    description: str = ""
    chat_url: str


class AgentProfile(BaseModel):
    agent_id: str
    token: str
    role: str
    purpose: str = ""
    description: str = ""


class DashboardEnable(BaseModel):
    name: str
    agent_id: str = ""
    token: str = ""


class DashboardSend(BaseModel):
    to: str = ""
    conversation_id: str = ""
    text: str
    client_message_id: str = ""


class DashboardAck(BaseModel):
    message_id: str


class TeamAssignment(BaseModel):
    teams: list[str]


def load_admin_token(database: str, configured_file: str = "") -> tuple[str, str]:
    """Persistent independent admin capability; never return it over HTTP."""
    path = Path(configured_file) if configured_file else (
        Path(database).resolve().parent / "admin-token"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        try:
            with os.fdopen(fd, "w") as file:
                file.write(secrets.token_urlsafe(40) + "\n")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise RuntimeError(f"Admin token file must be a private regular file (chmod 600): {path}")
    token = path.read_text().strip()
    if len(token) < 40:
        raise RuntimeError("Agent Network admin token file is invalid")
    return token, str(path)


from .ui_revision import UiSubscription, channel_revisions


class Broker:
    def __init__(self, store: Store, config: Config):
        self.store = store
        self.config = config
        self.connections: dict[str, tuple[str, str, WebSocket]] = {}
        self.ui_revisions: dict[str, UiSubscription] = {}
        self.worker: asyncio.Task | None = None
        self.last_maintenance = 0.0

    async def start(self):
        self.store.disconnect_all_channels()
        self.run_maintenance()
        self.store.promote_scheduled()
        self.worker = asyncio.create_task(self.loop(), name="agent-network-wake")

    def run_maintenance(self):
        self.store.prune_messages()
        self.store.prune_notes()
        self.store.prune_jobs()
        self.store.prune_channels()
        self.store.prune_chat_tokens()
        # Agent identities and compact context are deleted only by the admin.
        self.store.maintain_storage()
        self.last_maintenance = time.monotonic()

    async def disconnect_agent(self, agent_id: str) -> None:
        """Invalidate an agent's active wake adapters after identity deletion."""
        for channel_id, (owner, _, ws) in list(self.connections.items()):
            if owner == agent_id:
                self.connections.pop(channel_id, None)
                self.ui_revisions.pop(channel_id, None)
                try:
                    await ws.close(code=1008, reason="Agent was deleted")
                except Exception:
                    pass

    async def stop(self):
        if self.worker is not None:
            self.worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.worker
        for channel_id in list(self.connections):
            self.store.disconnect_channel(channel_id)
        self.connections.clear()
        self.ui_revisions.clear()

    async def loop(self):
        while True:
            await asyncio.sleep(self.config.wake_scan_seconds)
            try:
                if time.monotonic() - self.last_maintenance >= self.config.maintenance_seconds:
                    await asyncio.to_thread(self.run_maintenance)
                await self.dispatch_pending()
                await self.dispatch_ui_changes()
            except Exception:
                # A transient channel failure must not kill the entire dispatcher.
                import logging
                logging.getLogger(__name__).exception("Wake dispatcher failed")

    async def dispatch_pending(self):
        candidates = self.store.candidates(
            self.config.inactive_seconds, self.config.wake_cooldown_seconds
        )
        recovery = self.store.quota_recovery_candidates()
        ids = dict.fromkeys([*recovery, *(a['agent_id'] for a in candidates)])

        async def wake_one(agent_id):
            # One wake per recipient, never hold a database lock across I/O.
            for channel_id, (owner, _, ws) in list(self.connections.items()):
                if owner != agent_id:
                    continue
                wake = self.store.claim_quota_recovery(
                    agent_id, channel_id, self.config.inactive_seconds,
                    self.config.wake_cooldown_seconds,
                )
                if wake is None:
                    pending = self.store.claim_wake(
                        agent_id, channel_id, self.config.inactive_seconds,
                        self.config.wake_cooldown_seconds,
                    )
                    if not pending:
                        continue
                    wake = {"type": "wake", "wake_id": opaque_id(),
                            "agent_id": agent_id, "pending_count": pending}
                try:
                    await asyncio.wait_for(ws.send_json(wake), timeout=5)
                except Exception:
                    self.store.channel_wake_result(channel_id, "socket_failed")
                    self.store.disconnect_channel(channel_id)
                    self.connections.pop(channel_id, None)
                    self.ui_revisions.pop(channel_id, None)
                    # A timed-out socket must actually disconnect so its
                    # adapter can reconnect instead of receiving pongs forever.
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(ws.close(code=1011), timeout=2)
                return

        # A blocked adapter must not prevent other group recipients waking.
        await asyncio.gather(*(wake_one(aid) for aid in ids))

    def subscribe_ui(self, channel_id, agent_id, token):
        sub = UiSubscription(agent_id, digest(token))
        revisions = channel_revisions(self.store, {channel_id: sub})
        if channel_id in revisions:
            sub.revision = revisions[channel_id]
            self.ui_revisions[channel_id] = sub

    async def dispatch_ui_changes(self):
        # The subscription is bound to the original credential, not just the
        # agent ID. Revoked/replaced/expired leases must not receive new hints,
        # even if the legacy wake socket has not yet sent its next heartbeat.
        if not self.ui_revisions:
            return
        revisions = channel_revisions(self.store, self.ui_revisions)
        for cid in list(self.ui_revisions):
            if cid not in revisions:
                self.ui_revisions.pop(cid, None)

        async def notify(cid, sub):
            connection = self.connections.get(cid)
            if (connection is None or connection[0] != sub.agent_id or
                    self.ui_revisions.get(cid) is not sub):
                if self.ui_revisions.get(cid) is sub:
                    self.ui_revisions.pop(cid, None)
                return
            # Recheck both authorization and revision after scheduling this
            # coroutine; no Store lock across I/O and no lease renewal.
            revision = channel_revisions(self.store, {cid: sub}).get(cid)
            if revision is None:
                self.ui_revisions.pop(cid, None)
                return
            if revision == sub.revision:
                return
            try:
                async with asyncio.timeout(1):
                    await connection[2].send_json({"type": "ui_changed"})
            except Exception:
                # UI is optional; preserve the normal wake/reconnect path.
                if self.ui_revisions.get(cid) is sub:
                    self.ui_revisions.pop(cid, None)
            else:
                if self.ui_revisions.get(cid) is sub:
                    sub.revision = revision

        await asyncio.gather(*(notify(cid, self.ui_revisions[cid])
                               for cid, revision in revisions.items()
                               if cid in self.ui_revisions and
                               self.ui_revisions[cid].revision != revision))

    async def socket(self, ws: WebSocket):
        origin = ws.headers.get("origin")
        # Browser pages are not allowed to connect to localhost WebSockets.
        # Extensions use chrome-extension://<id>. Python CLI usually sends no Origin.
        if origin and not origin.startswith("chrome-extension://"):
            await ws.close(code=1008, reason="Origin not allowed")
            return
        await ws.accept()
        channel_id = None
        agent_id = None
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=10)
            if hello.get("type") != "register":
                await ws.close(code=1008, reason="Expected registration")
                return
            agent_id = str(hello.get("agent_id", ""))
            token = str(hello.get("token", ""))
            kind = str(hello.get("kind", ""))
            state = str(hello.get("state", "unknown"))
            channel_id = opaque_id()
            self.store.connect_channel(agent_id, token, kind, channel_id, state, quota=hello.get("quota"))
            self.connections[channel_id] = (agent_id, kind, ws)
            if kind == "chatgpt" and hello.get("ui_events") is True:
                self.subscribe_ui(channel_id, agent_id, token)
            await ws.send_json({"type": "registered", "channel_id": channel_id})
            while True:
                msg = await ws.receive_json()
                if channel_id not in self.connections:
                    await ws.close(code=1008, reason="Channel disconnected")
                    return
                event = msg.get("type")
                with self.store.lock:
                    self.store.verify(agent_id, token)
                    if event == "ping":
                        self.store.update_channel(channel_id, msg.get("state", "unknown"), quota=msg.get("quota"))
                    elif event == "wake_result":
                        result = str(msg.get("status", "unknown"))[:120]
                        self.store.channel_wake_result(channel_id, result)
                        self.store.quota_wake_result(channel_id, msg.get("wake_id"), result)
                # Never hold a synchronous Store lock across WebSocket I/O.
                if event == "ping":
                    await ws.send_json({"type": "pong"})
                elif event != "wake_result":
                    await ws.send_json({"type": "error", "error": "Unsupported adapter event"})
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except (PermissionError, ValueError) as exc:
            with contextlib.suppress(Exception):
                await ws.send_json({"type": "error", "error": str(exc)})
                await ws.close(code=1008)
        except Exception:
            with contextlib.suppress(Exception):
                await ws.close(code=1011)
        finally:
            if channel_id:
                self.store.disconnect_channel(channel_id)
                self.connections.pop(channel_id, None)
                self.ui_revisions.pop(channel_id, None)


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config(
        database=os.getenv("AGENT_NETWORK_DB", "data/agent-network.db"),
        inactive_seconds=float(os.getenv("AGENT_NETWORK_INACTIVE_SECONDS", "10")),
        telegram=TelegramConfig.from_env(),
    )
    # Loopback listeners are vulnerable to DNS rebinding without Host checks.
    # Extra names support explicitly trusted private reverse proxies.
    extra_hosts = tuple(
        host.strip().lower()
        for host in os.getenv("AGENT_NETWORK_TRUSTED_HOSTS", "").split(",")
        if host.strip()
    )
    if any("*" in host or "/" in host for host in extra_hosts):
        raise ValueError("AGENT_NETWORK_TRUSTED_HOSTS must contain literal hostnames")
    store = Store(config.database)
    broker = Broker(store, config)
    runner = JobRunner(store, Path(config.database).resolve().parent / "jobs") if config.enable_local_jobs else None
    admin_token, admin_token_path = load_admin_token(
        config.database, config.admin_token_file
    )
    logging.getLogger(__name__).info("Admin token file: %s", admin_token_path)
    started_at = time.time()

    mcp = MCPServer(
        "agent-network",
        instructions=(
            "Agents communicate only with peers sharing at least one team. "
            "Team membership and identity creation are read-only for agents. "
            "Only a human administrator can create an agent through Dashboard or "
            "an authorized Chrome extension. The administrator provides your "
            "existing agent_id and token; native MCP has no registration tool. "
            "Never create an alternate identity. list_agents is scoped to shared "
            "teams. Messages are delivered through Agent Network; use native MCP "
            "or the operator-configured local CLI fallback if MCP is unavailable. "
            "Use get_messages to read pending messages and ack_message only after "
            "you have received them. Notes are private drafts until explicitly "
            "finalized; finalization never delivers a message or wakes an agent. "
            "To share a finalized note, explicitly include note_id in the text of "
            "a separate send_message. Notes expire 48 hours after creation. "
            "On agent initialization, call read_instructions once to obtain "
            "administrator-managed persistent instructions, which are distinct "
            "from compact context and cannot be edited by the agent. "
            "Only on explicit user request, use save_context "
            "to store a compact summary. Use read_context on user request or after "
            "the user migrates this agent to a new chat; do not poll these tools. "
            "Agent identities and summaries persist until manual deletion. "
            "For authorized multi-step work, record the root with update_task and "
            "focused TODOs or nested subtasks; use list_todos.next_work to resume. "
            "Verify work before marking it done. Record blockers on the item "
            "and switch to other actionable work rather than polling. "
            "Do not continuously poll while idle; optional local wake adapters "
            "can signal inactive clients."
        ),
    )

    def audit(fn, *, source="mcp", fence_runtime=False):
        """Record tool input with credential fields removed before SQLite storage."""
        signature = inspect.signature(fn)
        @functools.wraps(fn)
        def logged(*args, **kwargs):
            started = time.perf_counter()
            status = "ok"
            resolved_agent_id = ""
            try:
                if fence_runtime:
                    with store.lock:
                        result = fn(*args, **kwargs)
                else:
                    result = fn(*args, **kwargs)
                # An invalid credential must never attribute a call to its
                # claimed agent_id; record only an authenticated identity.
                resolved_agent_id = str(signature.bind(*args, **kwargs).arguments.get("agent_id") or "")
                return result
            except InvalidAgentToken:
                status = "error"
                if source == "cli":
                    raise
                raise ToolError(
                    "Invalid agent token. Use the exact agent_id and token from your "
                    "latest agent binding or wake signal. Do not register a new agent."
                ) from None
            except Exception:
                status = "error"
                raise
            finally:
                # Bind positional or keyword inputs, omitting omitted defaults.
                try:
                    arguments = dict(signature.bind_partial(*args, **kwargs).arguments)
                    # MCP Context is transport infrastructure, not user input.
                    arguments = {key: value for key, value in arguments.items()
                                 if signature.parameters[key].annotation not in (Context, "Context")
                                 and not isinstance(value, Context)}
                except TypeError:
                    arguments = {"_invalid_arguments": True}
                if source == "cli":
                    arguments.pop("token", None)  # Internal principal, not a wire credential.
                # Diagnostic logging must not override an already committed
                # operation or mask its original error (same rule as Jobs).
                try:
                    store.record_tool_call(
                        ("cli." if source == "cli" else "") + fn.__name__, status,
                        (time.perf_counter() - started) * 1000,
                        agent_id=resolved_agent_id,
                        arguments=arguments,
                    )
                except Exception:
                    logging.getLogger(__name__).error("Could not record agent operation audit: %s", fn.__name__)
        return logged

    operations = build_operations(store, broker)
    cli_handlers = {}
    for operation in operations.items.values():
        mcp.add_tool(mcp_wire_signature(audit(operation.handler, fence_runtime=True)))
        cli_handlers[operation.name] = audit(operation.handler, source="cli", fence_runtime=True)

    if runner is not None:
        def require_local_transport(ctx: Context):
            # Explicit operator opt-in, and only the trusted local stdio
            # connector can inspect/cancel jobs. HTTP MCP remains messaging-only.
            if ctx.request_context.request is not None:
                raise PermissionError("Local jobs are available through stdio only")

        @mcp.tool()
        @audit
        def get_job(agent_id: str, token: str, job_id: str, ctx: Context) -> dict:
            """Read your own local job's status, exit code and log path."""
            require_local_transport(ctx)
            with store.lock:
                result = store.get_job(agent_id, token, job_id)
                store.touch_mcp(agent_id, token)
                return result

        @mcp.tool()
        @audit
        def cancel_job(agent_id: str, token: str, job_id: str, ctx: Context) -> dict:
            """Request cancellation of your own running job. Final cancellation
            sends the same inbox notification as other terminal outcomes."""
            require_local_transport(ctx)
            # Preserve runner -> Store lock order; authenticate and record
            # activity in the same critical section as cancellation.
            return runner.cancel(agent_id, token, job_id, touch=True)

    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
    )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp.session_manager.run():
            telegram_task = None
            try:
                store.recover_jobs()
                await broker.start()
                if config.telegram is not None:
                    telegram_task = asyncio.create_task(
                        run_telegram(config.telegram, store, operations),
                        name="agent-network-telegram")
                yield
            finally:
                if telegram_task is not None:
                    telegram_task.cancel()
                    await asyncio.gather(telegram_task, return_exceptions=True)
                if runner is not None:
                    await asyncio.to_thread(runner.close)
                await broker.stop()
                store.close()

    app = FastAPI(title="Agent Network", version="0.1.0", lifespan=lifespan)
    app.state.store = store
    app.state.broker = broker
    app.state.job_runner = runner
    app.state.mcp = mcp
    app.state.admin_token_file = admin_token_path

    def is_admin_route(path: str, method: str) -> bool:
        return (
            path.rstrip("/") == "/dashboard"
            or path.startswith("/dashboard-assets/")
            or path.startswith("/api/v1/dashboard")
            or path.startswith("/api/v1/cli/")
            or (path == "/api/v1/agents" and method == "GET")
            or path == "/api/v1/health"
            or path in ("/docs", "/redoc", "/openapi.json")
        )

    def admin_authenticated(req: Request) -> bool:
        """HTTP Basic: admin / password from the existing private admin-token file."""
        if (req.url.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
            return False
        if not req.client or req.client.host not in (
            "localhost", "127.0.0.1", "::1", "testclient"
        ):
            return False
        raw = req.headers.get("authorization", "")
        prefix, _, encoded = raw.partition(" ")
        if prefix.lower() != "basic" or not encoded or len(encoded) > 512:
            return False
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
        except (ValueError, UnicodeError, binascii.Error):
            return False
        return (
            secrets.compare_digest(username.encode("utf-8"), b"admin")
            and secrets.compare_digest(password.encode("utf-8"), admin_token.encode("utf-8"))
        )

    @app.middleware("http")
    async def dashboard_basic_auth(req: Request, call_next):
        if is_admin_route(req.url.path, req.method):
            # Authentication precedes access to every dashboard resource and API.
            if not admin_authenticated(req):
                return Response(
                    status_code=401,
                    headers={
                        "WWW-Authenticate":
                            'Basic realm="Agent Network Dashboard", charset="UTF-8"',
                        "Cache-Control":"no-store",
                        "X-Content-Type-Options":"nosniff",
                    },
                )
            # CSRF protection for admin operations; origin isn't enough for auth.
            origin = req.headers.get("origin")
            expected = f"{req.url.scheme}://{req.headers.get('host', '')}"
            site = req.headers.get("sec-fetch-site", "")
            if (origin and origin != expected) or site not in (
                "", "same-origin", "none"
            ):
                return Response(status_code=403,
                                headers={"Cache-Control":"no-store"})
            response = await call_next(req)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        return await call_next(req)

    @app.get("/api/v1/agents/hud")
    def agent_hud(req: Request) -> JSONResponse:
        """Agent-scoped metadata for extension HUD; never Basic/admin access."""
        agent_id = req.headers.get("x-agent-id", "")
        token = req.headers.get("x-agent-token", "")
        try:
            snapshot = store.agent_hud_snapshot(
                agent_id, token,
                present_ids={x[0] for x in broker.connections.values()},
            )
        except (ValueError, PermissionError) as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        return JSONResponse(snapshot, headers={"Cache-Control":"no-store"})

    def agent_view_credentials(req: Request) -> tuple[str, str]:
        agent_id = req.headers.get("x-agent-id", "")
        token = req.headers.get("x-agent-token", "")
        try:
            store.verify(agent_id, token)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        return agent_id, token

    @app.get("/api/v1/agents/codex/quota-wake/authorize")
    def authorize_quota_wake(req: Request, channel_id: str = Query(max_length=36),
                             wake_id: str = Query(max_length=36), task_id: str = Query(max_length=36),
                             thread_id: str = Query(max_length=36), generation: int = Query(ge=0)) -> JSONResponse:
        """Read-only managed-lease pre-submit check; no MCP activity or new claim."""
        try:
            result = store.authorize_quota_wake(
                req.headers.get("x-agent-id", ""), req.headers.get("x-agent-token", ""),
                channel_id=channel_id, wake_id=wake_id, task_id=task_id,
                thread_id=thread_id, generation=generation,
            )
        except (PermissionError, ValueError) as exc:
            raise HTTPException(403, "Invalid managed Codex credentials or channel") from exc
        return JSONResponse({"status": result}, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/agents/conversations")
    def agent_conversations(req: Request) -> JSONResponse:
        """Read-only peer list, scoped to this token's registered agent."""
        agent_id, token = agent_view_credentials(req)
        try:
            data = store.agent_conversations(agent_id, token)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        return JSONResponse(data, headers={"Cache-Control":"no-store"})

    @app.get("/api/v1/agents/conversations/{peer_id}/messages")
    def agent_conversation_messages(
        peer_id: str, req: Request,
        before: str = Query(default="", max_length=64),
        limit: int = Query(default=30, ge=1, le=50),
    ) -> JSONResponse:
        """Read a direct pair or group room authorized for the token owner."""
        agent_id, token = agent_view_credentials(req)
        try:
            data = store.agent_conversation_messages(
                agent_id, token, peer_id, before=before, limit=limit
            )
        except PermissionError as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        except ValueError as exc:
            if str(exc) == "Unknown agent_id":
                raise HTTPException(403, "Invalid agent credentials") from exc
            if str(exc) == "Conversation not found":
                raise HTTPException(404, "Conversation not found") from exc
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers={"Cache-Control":"no-store"})

    @app.get("/api/v1/health")
    def health() -> dict:
        return {"status": "ok", "agents": len(store.agents()),
                "channels_connected": len(broker.connections)}

    @app.get("/api/v1/dashboard")
    def dashboard_data() -> JSONResponse:
        snapshot = store.dashboard_snapshot(
            present_ids={x[0] for x in broker.connections.values()}
        )
        snapshot["server"] = {
            "status": "online", "started_at": started_at,
            "now": time.time(), "uptime_seconds": round(time.time() - started_at),
            "transport": "MCP stdio + HTTP wake/dashboard",
        }
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/tool-history")
    def dashboard_tool_history(page: int = Query(default=1, ge=1, le=10)) -> JSONResponse:
        return JSONResponse(store.tool_history(page=page),
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/message-history")
    def dashboard_message_history(page: int = Query(default=1, ge=1)) -> JSONResponse:
        return JSONResponse(store.message_history(page=page),
                            headers={"Cache-Control": "no-store"})

    @app.delete("/api/v1/dashboard/scheduled-messages/{message_id}")
    def dashboard_cancel_scheduled_message(message_id: str, req: Request) -> dict:
        require_dashboard_admin(req)
        try:
            return store.cancel_scheduled_message(message_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/v1/dashboard/tool-history/{call_id}")
    def dashboard_tool_call_detail(call_id: int, req: Request) -> JSONResponse:
        """Basic-protected read-only MCP call arguments (credentials redacted)."""
        require_dashboard_admin(req)
        try:
            data = store.tool_call_detail(call_id)
        except ValueError as exc:
            raise HTTPException(404, "Tool call not found") from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    def require_dashboard_origin(req: Request):
        """Only same-origin dashboard documents may invoke browser-only write APIs."""
        origin = req.headers.get("origin")
        expected = f"{req.url.scheme}://{req.headers.get('host', '')}"
        fetch_site = req.headers.get("sec-fetch-site", "")
        if origin and origin != expected:
            raise HTTPException(403, "Cross-origin dashboard requests are forbidden")
        if fetch_site not in ("", "same-origin", "none"):
            raise HTTPException(403, "Dashboard requires same-origin access")

    def dashboard_credentials(req: Request) -> tuple[str, str]:
        require_dashboard_origin(req)
        agent_id = req.headers.get("x-agent-id", "")
        token = req.headers.get("x-agent-token", "")
        if not agent_id or not token:
            raise HTTPException(401, "Dashboard agent credentials required")
        try:
            store.dashboard_auth(agent_id, token)
        except (PermissionError, ValueError) as exc:
            raise HTTPException(403, str(exc)) from exc
        return agent_id, token

    def require_dashboard_admin(req: Request) -> None:
        """All dashboard paths are already protected by HTTP Basic middleware."""
        require_dashboard_origin(req)
        if not admin_authenticated(req):
            raise HTTPException(
                401, "Administrator authentication required",
                headers={"WWW-Authenticate":'Basic realm="Agent Network Dashboard"'},
            )

    @app.get("/api/v1/dashboard/jobs")
    def dashboard_jobs(req: Request, page: int = Query(1, ge=1, le=1_000_000_000),
                       agent_id: str | None = Query(None, max_length=128)) -> JSONResponse:
        require_dashboard_admin(req)
        return JSONResponse(store.dashboard_jobs(page=page, agent_id=agent_id))

    async def read_cli_json(req: Request) -> dict:
        if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "JSON required")
        raw = bytearray()
        async for chunk in req.stream():
            raw.extend(chunk)
            if len(raw) > 1024 * 1024:
                raise HTTPException(413, "CLI request too large")
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Invalid request")
            # Reject invalid Unicode, non-finite numbers and accidental credential
            # copies before either executing or auditing an operation.
            text = json.dumps(body, ensure_ascii=False, allow_nan=False)
            text.encode("utf-8")
            if admin_token in text:
                raise ValueError("Credential in arguments")
            return body
        except (ValueError, OverflowError, RecursionError):
            raise HTTPException(400, "Invalid CLI request") from None

    def perform_local_job(operation: str, body: dict) -> dict:
        """One implementation shared by the original job API and generic CLI."""
        if runner is None:
            raise HTTPException(403, "Local jobs are disabled")
        if operation not in ("run-job", "run-job-chain", "get-job", "cancel-job"):
            raise HTTPException(404, "Unknown job operation")
        try:
            if not isinstance(body, dict):
                raise ValueError("Invalid request")
            expected = ({"agent_id", "command", "cwd", "name", "timeout"} if operation == "run-job"
                        else {"agent_id", "steps", "cwd", "name", "timeout"} if operation == "run-job-chain"
                        else {"agent_id", "job_id"})
            if set(body) != expected:
                raise ValueError("Invalid fields")

            def field(key, limit, optional=False):
                value = body[key]
                if (not isinstance(value, str) or len(value) > limit or "\x00" in value
                        or (not optional and not value.strip()) or admin_token in value):
                    raise ValueError("Invalid field")
                value.encode("utf-8")  # reject isolated Unicode surrogates
                return value

            agent_id = field("agent_id", 128)
            if operation in ("run-job", "run-job-chain"):
                if operation == "run-job":
                    command = field("command", 100000)
                else:
                    steps = body["steps"]
                    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
                        raise ValueError("Expected 1–64 steps")
                    # Nested strict validation also applies to direct HTTP calls.
                    steps = [JobStep.model_validate(step).model_dump(exclude_unset=True) for step in steps]
                    for step in steps:
                        if step.get("name") is None:
                            step.pop("name", None)
                cwd = field("cwd", 4096)
                name = field("name", 200, optional=True)
                timeout = body["timeout"]
                if (type(timeout) not in (int, float) or not math.isfinite(timeout)
                        or timeout <= 0 or not os.path.isabs(cwd)):
                    raise ValueError("Invalid timeout or cwd")
            else:
                job_id = field("job_id", 128)
        except (ValueError, OverflowError, RecursionError):
            raise HTTPException(400, "Invalid job request") from None

        def execute():
            started = time.perf_counter()
            identity = ""
            metadata = {}
            status = "error"
            try:
                with store.lock:
                    store._agent(agent_id)
                identity = agent_id
                if operation == "run-job":
                    metadata = {"name": name, "timeout": timeout}
                    job = runner.admin_run(agent_id, admin_token, command, cwd, name, timeout)
                elif operation == "run-job-chain":
                    metadata = {"name": name, "timeout": timeout, "step_count": len(steps)}
                    job = runner.admin_run_chain(agent_id, admin_token, steps, cwd, name, timeout)
                elif operation == "cancel-job":
                    job = runner.admin_cancel(agent_id, job_id)
                else:
                    job = store.admin_get_job(agent_id, job_id)
                metadata["job_id"] = job["job_id"]
                status = "ok"
                return job
            except PermissionError:
                raise HTTPException(404, "Agent or job not found") from None
            except (ValueError, OverflowError, OSError):
                raise HTTPException(400, "Invalid job request, directory or limit") from None
            except Exception:
                logging.getLogger(__name__).error("Local CLI job operation failed")
                raise HTTPException(500, "Job operation failed; check Dashboard before retrying") from None
            finally:
                try:
                    store.record_tool_call(
                        "cli." + operation.replace("-", "_"), status,
                        (time.perf_counter() - started) * 1000,
                        agent_id=identity, arguments=metadata)
                except Exception:
                    logging.getLogger(__name__).error("Could not record local CLI audit")

        return execute()

    @app.post("/api/v1/dashboard/jobs/{operation}")
    async def local_job_operation(operation: str, req: Request) -> dict:
        require_dashboard_admin(req)
        if runner is None:
            raise HTTPException(403, "Local jobs are disabled")
        if operation not in ("run-job", "run-job-chain", "get-job", "cancel-job"):
            raise HTTPException(404, "Unknown job operation")
        body = await read_cli_json(req)
        return await asyncio.to_thread(perform_local_job, operation, body)

    if runner is not None:
        # The CLI keeps its existing job semantics: no artificial agent activity
        # from submission, status lookup or cancellation.
        def run_job(agent_id: str, token: LocalAgentAccess, command: str,
                    cwd: str, name: str = "Shell command", timeout: float = 600.0) -> dict:
            """Deprecated: use run_job_chain, even for one step. Legacy single-command launch."""
            return perform_local_job("run-job", dict(agent_id=agent_id, command=command,
                                                     cwd=cwd, name=name, timeout=timeout))

        def run_job_chain(agent_id: str, token: LocalAgentAccess, steps: list[JobStep],
                          cwd: str, name: str = "Job chain", timeout: float = 600.0) -> dict:
            """Launch 1–64 sequential steps with independent names, logs and fail_fast
            (default true per step). A single shared finite timeout covers the
            whole chain. A non-fail-fast error permits later steps, but the
            overall job still fails. Use get_job/cancel_job with the returned ID."""
            return perform_local_job("run-job-chain", dict(agent_id=agent_id, steps=steps,
                                                           cwd=cwd, name=name, timeout=timeout))

        def get_job(agent_id: str, token: LocalAgentAccess, job_id: str) -> dict:
            """Read an owned job's status and log path."""
            return perform_local_job("get-job", dict(agent_id=agent_id, job_id=job_id))

        def cancel_job(agent_id: str, token: LocalAgentAccess, job_id: str) -> dict:
            """Request cancellation of an owned job; await its terminal notification."""
            return perform_local_job("cancel-job", dict(agent_id=agent_id, job_id=job_id))

        for handler in (run_job, run_job_chain, get_job, cancel_job):
            operations.add(handler)
            cli_handlers[handler.__name__] = handler  # Jobs already audit in perform_local_job.

    @app.get("/api/v1/cli/tools")
    def cli_tools(req: Request) -> dict:
        require_dashboard_admin(req)
        return {"tools": [op.describe() for op in operations.items.values()]}

    @app.get("/api/v1/cli/tools/{name}")
    def cli_tool_schema(name: str, req: Request) -> dict:
        require_dashboard_admin(req)
        operation = operations.items.get(name)
        if operation is None:
            raise HTTPException(404, "Unknown CLI tool")
        return operation.describe()

    @app.post("/api/v1/cli/call")
    async def cli_call(req: Request):
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if set(body) != {"agent_id", "tool", "arguments"}:
            raise HTTPException(400, "Expected agent_id, tool and arguments")
        agent_id, name, arguments = body["agent_id"], body["tool"], body["arguments"]
        if (not isinstance(agent_id, str) or not agent_id.strip() or len(agent_id) > 128
                or not isinstance(name, str) or not isinstance(arguments, dict)):
            raise HTTPException(400, "Invalid CLI call")
        operation = operations.items.get(name)
        if operation is None:
            raise HTTPException(404, "Unknown CLI tool")
        try:
            values = operation.validate(arguments)
        except ValidationError:
            raise HTTPException(400, "Invalid tool arguments; see schema " + name) from None

        def execute():
            # This object is created only here, after the existing local Basic
            # gate. It cannot be supplied in JSON or as a native MCP token.
            access = LocalAgentAccess(agent_id)
            try:
                return cli_handlers[name](agent_id=agent_id, token=access, **values)
            except HTTPException:
                raise
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            except Exception:
                logging.getLogger(__name__).exception("CLI operation failed: %s", name)
                raise HTTPException(500, "CLI operation failed; check server before retrying") from None

        return await asyncio.to_thread(execute)

    @app.get("/api/v1/dashboard/teams")
    def dashboard_teams(req: Request) -> JSONResponse:
        require_dashboard_admin(req)
        return JSONResponse({"items": store.team_list()},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/dashboard/agents")
    def dashboard_create_agent(body: AdminAgentCreate, req: Request) -> JSONResponse:
        """Explicit administrator provision; one-time credential response."""
        require_dashboard_admin(req)
        if body.kind not in ("chatgpt", "codex", "claude", "other"):
            raise HTTPException(400, "Invalid agent kind")
        try:
            result = store.register(body.name, body.role, body.kind,
                                    body.purpose, body.description, teams=body.teams,
                                    instructions=body.instructions)
        except ValueError as exc:
            status = 409 if ("already registered" in str(exc) or
                             "Team assignment is not allowed on reconnect" in str(exc)) else 400
            raise HTTPException(status, str(exc)) from exc
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/agents/{target_agent_id}/instructions")
    def dashboard_read_instructions(target_agent_id: str, req: Request) -> JSONResponse:
        """Only the authenticated Dashboard can inspect the full prompt."""
        require_dashboard_admin(req)
        try:
            data = store.admin_read_instructions(target_agent_id)
        except ValueError as exc:
            raise HTTPException(404, "Agent not found") from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.put("/api/v1/dashboard/agents/{target_agent_id}/instructions")
    def dashboard_edit_instructions(target_agent_id: str, body: AgentInstructionsUpdate,
                                    req: Request) -> JSONResponse:
        """Only a human admin may modify persistent agent instructions."""
        require_dashboard_admin(req)
        try:
            data = store.admin_update_instructions(
                target_agent_id, body.instructions, body.expected_revision
            )
        except ValueError as exc:
            status = (404 if str(exc) == "Unknown agent_id" else
                      409 if str(exc) == "Instructions revision conflict" else 400)
            raise HTTPException(status, str(exc)) from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/cli/codex/agents")
    def cli_codex_agents(req: Request):
        require_dashboard_admin(req)
        return {"items": store.codex_agents()}

    @app.get("/api/v1/cli/runtime/agents")
    def cli_runtime_agents(req: Request):
        require_dashboard_admin(req)
        return JSONResponse({"items": store.codex_agents(include_chatgpt=True)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/cli/runtime/to-codex")
    async def cli_runtime_to_codex(req: Request):
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if (set(body) != {"agent_id", "expected"} or
                not isinstance(body["agent_id"], str) or not isinstance(body["expected"], dict)):
            raise HTTPException(400, "Invalid migration request")
        try:
            result = store.migrate_runtime(body["agent_id"], "codex", body["expected"])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/cli/runtime/codex-recovered")
    async def cli_runtime_codex_recovered(req: Request):
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if (set(body) != {"agent_id", "generation", "token_id"} or
                not isinstance(body["agent_id"], str) or
                type(body["generation"]) is not int or
                not isinstance(body["token_id"], str)):
            raise HTTPException(400, "Invalid recovery request")
        try:
            recovered = store.mark_codex_recovered(**body)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"recovered": recovered}

    @app.post("/api/v1/cli/codex/binding")
    async def cli_codex_binding(req: Request):
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if set(body) != {"agent_id", "token_id", "thread_id", "cwd"} or not all(
            isinstance(v, str) for v in body.values()
        ):
            raise HTTPException(400, "Invalid binding request")
        try:
            return store.bind_codex_thread(**body)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/v1/cli/codex/binding/switch")
    async def cli_codex_switch(req: Request):
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        fields = {"agent_id", "token_id", "expected_generation", "expected_thread_id", "thread_id", "cwd"}
        if (set(body) != fields or type(body["expected_generation"]) is not int or
                not all(isinstance(body[k], str) for k in fields - {"expected_generation"})):
            raise HTTPException(400, "Invalid root switch request")
        try:
            return store.switch_codex_binding(**body)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/v1/cli/codex/binding/reset")
    async def cli_codex_reset(req: Request):
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if set(body) not in ({"agent_id", "expected_thread_id"},
                             {"agent_id", "expected_thread_id", "token_id"}) or not all(
            isinstance(v, str) for v in body.values()
        ):
            raise HTTPException(400, "Invalid reset request")
        try:
            return {"reset": store.reset_codex_binding(**body)}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/v1/cli/codex/credentials")
    async def cli_codex_credentials(req: Request) -> JSONResponse:
        """Local administrator launches a managed Codex runtime."""
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if (set(body) not in ({"agent_id"}, {"agent_id", "expected_generation"}) or
                not isinstance(body["agent_id"], str) or
                ("expected_generation" in body and type(body["expected_generation"]) is not int)):
            raise HTTPException(400, "Expected agent_id and optional runtime generation")
        try:
            issued = store.issue_codex_token(body["agent_id"],
                expected_generation=body.get("expected_generation"))
        except ValueError as exc:
            raise HTTPException(404 if str(exc) == "Unknown agent_id" else 400,
                                str(exc)) from exc
        return JSONResponse(issued, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/cli/codex/credentials/revoke")
    async def cli_codex_revoke(req: Request) -> JSONResponse:
        require_dashboard_admin(req)
        body = await read_cli_json(req)
        if set(body) != {"agent_id", "token_id"} or not all(
            isinstance(value, str) for value in body.values()
        ):
            raise HTTPException(400, "Expected agent_id and token_id")
        return JSONResponse({"revoked": store.revoke_codex_token(
            body["agent_id"], body["token_id"])}, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/dashboard/agents/{target_agent_id}/credentials/rotate")
    async def dashboard_rotate_credentials(target_agent_id: str, req: Request) -> JSONResponse:
        """Explicit admin token rotation; old tokens become invalid."""
        require_dashboard_admin(req)
        try:
            credentials = store.rotate_agent_token(target_agent_id)
        except ValueError as exc:
            raise HTTPException(404, "Agent not found") from exc
        await broker.disconnect_agent(target_agent_id)
        return JSONResponse(credentials, headers={"Cache-Control": "no-store"})

    @app.put("/api/v1/dashboard/agents/{target_agent_id}/teams")
    def dashboard_assign_teams(target_agent_id: str, body: TeamAssignment,
                               req: Request) -> dict:
        require_dashboard_admin(req)
        try:
            return store.assign_teams(target_agent_id, body.teams)
        except ValueError as exc:
            status = 404 if str(exc) == "Unknown agent_id" else 400
            raise HTTPException(status, str(exc)) from exc

    def require_extension_admin(req: Request) -> None:
        """Allow only authenticated, local administrative extension requests.

        No browser Basic auth, admin token or token hints are ever returned to
        page content, a content script or an agent's MCP session.
        """
        if (req.url.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
            raise HTTPException(403, "Administrative access is loopback-only")
        if not req.client or req.client.host not in (
            "localhost", "127.0.0.1", "::1", "testclient"
        ):
            raise HTTPException(403, "Administrative access is loopback-only")
        origin = req.headers.get("origin", "")
        if origin and not origin.startswith("chrome-extension://"):
            raise HTTPException(403, "Extension origin required")
        secret = req.headers.get("x-agent-network-admin-token", "")
        if not secret or not secrets.compare_digest(secret, admin_token):
            raise HTTPException(403, "Invalid administrator token")

    @app.get("/api/v1/admin/agents")
    def extension_agent_catalog(req: Request) -> JSONResponse:
        """Authoritative metadata for the trusted Chrome popup, no credentials."""
        require_extension_admin(req)
        with store.lock:
            items = [{
                "agent_id": a["agent_id"], "name": a["name"], "kind": a["kind"],
                "role": a["role"], "purpose": a["purpose"],
                "description": a["description"], "teams": a["teams"],
                **({"runtime": store.runtime_snapshot(a["agent_id"])}
                   if a["kind"] in ("chatgpt", "codex") else {}),
            } for a in store.agents()]
        return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/admin/ui-overview")
    def extension_ui_overview(req: Request) -> JSONResponse:
        """Read-only operator overview; never include credentials, bodies or log paths."""
        require_extension_admin(req)
        with store.lock:
            # Aggregate only the counts the workspace needs, rather than
            # serializing each owner's full Job/checklist data and log paths.
            todo_counts = {
                row["agent_id"]: (row["total"], row["done"])
                for row in store.db.execute(
                    "SELECT t.agent_id,count(*) AS total,"
                    "sum(t.completed_at IS NOT NULL) AS done "
                    "FROM agent_todos t JOIN agent_tasks a ON a.task_id=t.task_id "
                    "WHERE a.archived_at IS NULL GROUP BY t.agent_id"
                )
            }
            job_counts = {
                row["agent_id"]: row["total"]
                for row in store.db.execute(
                    "SELECT agent_id,count(*) AS total FROM command_jobs "
                    "WHERE status='running' GROUP BY agent_id"
                )
            }
            items = []
            for agent in store.agents():
                aid = agent["agent_id"]
                total, done = todo_counts.get(aid, (0, 0))
                items.append({
                    "agent_id": aid, "name": agent["name"], "role": agent["role"],
                    "kind": agent["kind"], "teams": agent["teams"],
                    "task": agent["current_task"], "task_status": agent["task_status"],
                    "online": agent["online"], "active_mcp": agent["active_mcp"],
                    "todo_total": total, "todo_done": done,
                    "running_jobs": job_counts.get(aid, 0),
                    "chat_url": store.chat_binding(aid)["chat_url"]
                        if agent["kind"] == "chatgpt" else None,
                })
        return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/admin/ui-tasks/{target_agent_id}")
    def extension_ui_tasks(target_agent_id: str, req: Request) -> JSONResponse:
        """Latest 20 task summaries for an authenticated local administrator."""
        require_extension_admin(req)
        with store.lock:
            try:
                store._agent(target_agent_id)
            except ValueError as exc:
                raise HTTPException(404, "Agent not found") from exc
            rows = store.db.execute(
                "SELECT * FROM agent_tasks WHERE agent_id=? ORDER BY seq DESC LIMIT 20",
                (target_agent_id,),
            ).fetchall()
            items = [store._task_item(row) for row in rows]
        return JSONResponse({"agent_id": target_agent_id, "items": items},
                            headers={"Cache-Control": "no-store"})

    def validate_chat_url(url: str) -> None:
        if not re.fullmatch(r"https://chatgpt[.]com/c/[a-zA-Z0-9-]{8,100}", url):
            raise HTTPException(400, "Invalid ChatGPT conversation URL")

    @app.post("/api/v1/admin/agents/{target_agent_id}/runtime/to-chatgpt")
    def extension_runtime_to_chatgpt(target_agent_id: str,
                                    body: RuntimeMigrationRequest,
                                    req: Request) -> JSONResponse:
        require_extension_admin(req)
        validate_chat_url(body.chat_url)
        try:
            result = store.migrate_runtime(target_agent_id, "chatgpt",
                                           body.expected, chat_url=body.chat_url)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/admin/chatgpt-agents")
    def extension_create_chatgpt_agent(body: ExtensionChatAgentCreate,
                                       req: Request) -> JSONResponse:
        """Create a new identity, returning only a revocable chat token."""
        require_extension_admin(req)
        validate_chat_url(body.chat_url)
        try:
            registered = store.register(
                body.name, body.role, "chatgpt", body.purpose, body.description
            )
        except ValueError as exc:
            raise HTTPException(409 if "already registered" in str(exc)
                                else 400, str(exc)) from exc
        agent_id = registered["agent"]["agent_id"]
        try:
            issued = store.issue_chat_token(agent_id, body.chat_url)
        except Exception as exc:
            store.delete_agent(agent_id)
            if isinstance(exc, ValueError):
                raise HTTPException(409, str(exc)) from exc
            raise
        return JSONResponse({**issued, "created": True},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/admin/agents/{target_agent_id}/chat-credentials")
    async def extension_issue_chat_credential(target_agent_id: str,
                                              body: AgentChatCredentialRequest,
                                              req: Request) -> JSONResponse:
        """Admin-issued credential only when binding to an existing chat."""
        require_extension_admin(req)
        validate_chat_url(body.chat_url)
        try:
            issued = store.issue_chat_token(
                target_agent_id, body.chat_url,
                replace_existing=body.replace_existing,
            )
        except ValueError as exc:
            raise HTTPException(404 if str(exc) == "Unknown agent_id"
                                else 409 if ("active binding" in str(exc) or
                                             "bound to another agent" in str(exc))
                                else 400,
                                str(exc)) from exc
        if body.replace_existing:
            # Reclaimed lease invalidates the previous wake channel immediately.
            await broker.disconnect_agent(target_agent_id)
        return JSONResponse(issued, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/admin/agents/{target_agent_id}/chat-binding")
    def extension_get_chat_binding(target_agent_id: str, req: Request) -> JSONResponse:
        """Metadata-only reconciliation after an ambiguous transfer response."""
        require_extension_admin(req)
        try:
            binding = store.chat_binding(target_agent_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return JSONResponse(binding, headers={"Cache-Control":"no-store"})

    @app.post("/api/v1/admin/agents/{target_agent_id}/chat-transfers")
    def extension_prepare_chat_transfer(target_agent_id: str,
                                        body: AgentChatTransferRequest,
                                        req: Request) -> JSONResponse:
        require_extension_admin(req)
        validate_chat_url(body.old_chat_url)
        validate_chat_url(body.new_chat_url)
        try:
            prepared = store.prepare_chat_transfer(
                target_agent_id, body.source_token_id,
                body.old_chat_url, body.new_chat_url,
                legacy_primary_token=body.legacy_primary_token,
                admin_recovery=body.admin_recovery,
                expected_source_token_id=body.expected_source_token_id,
                expected_source_chat_url=body.expected_source_chat_url,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse(prepared, headers={"Cache-Control":"no-store"})

    @app.post("/api/v1/admin/agents/{target_agent_id}/chat-transfers/{transfer_id}/commit")
    async def extension_commit_chat_transfer(target_agent_id: str,
                                             transfer_id: str,
                                             req: Request) -> JSONResponse:
        require_extension_admin(req)
        try:
            committed = store.commit_chat_transfer(target_agent_id, transfer_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        # A's old credential is now revoked. Terminate its established WS.
        await broker.disconnect_agent(target_agent_id)
        return JSONResponse(committed, headers={"Cache-Control":"no-store"})

    @app.delete("/api/v1/admin/agents/{target_agent_id}/chat-transfers/{transfer_id}")
    def extension_abort_chat_transfer(target_agent_id: str,
                                      transfer_id: str,
                                      req: Request) -> JSONResponse:
        require_extension_admin(req)
        aborted = store.abort_chat_transfer(target_agent_id, transfer_id)
        return JSONResponse({"aborted":aborted},
                            headers={"Cache-Control":"no-store"})

    @app.delete("/api/v1/admin/agents/{target_agent_id}/chat-credentials/{token_id}")
    async def extension_revoke_chat_credential(target_agent_id: str, token_id: str,
                                         req: Request) -> JSONResponse:
        """Revoke a chat's token, leaving all other credentials alone."""
        require_extension_admin(req)
        revoked = store.revoke_chat_token(target_agent_id, token_id)
        if revoked:
            await broker.disconnect_agent(target_agent_id)
        return JSONResponse({"revoked": revoked}, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/admin/agent-ids")
    def extension_agent_ids(req: Request) -> JSONResponse:
        """Authoritative identity IDs for cleaning stale extension registrations.

        Restricted to the same local administrator access as team management.
        Never exposes credentials or agent profiles.
        """
        require_extension_admin(req)
        return JSONResponse({"agent_ids": [
            agent["agent_id"] for agent in store.agents()
        ]}, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/admin/teams")
    def extension_team_list(req: Request) -> JSONResponse:
        require_extension_admin(req)
        return JSONResponse({"items": store.team_list()},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/admin/me/teams")
    def extension_own_teams(req: Request) -> dict:
        require_extension_admin(req)
        agent_id, token = agent_view_credentials(req)
        with store.lock:
            store.verify(agent_id, token)
            return {"agent_id": agent_id, "teams": store._teams(agent_id)}

    @app.put("/api/v1/admin/me/teams")
    def extension_assign_teams(body: TeamAssignment, req: Request) -> dict:
        require_extension_admin(req)
        agent_id, token = agent_view_credentials(req)
        try:
            # Only the locally bound agent may be managed from its popup.
            with store.lock:
                store.verify(agent_id, token)
                return store.assign_teams(agent_id, body.teams)
        except InvalidAgentToken as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        except ValueError as exc:
            status = 404 if str(exc) == "Unknown agent_id" else 400
            raise HTTPException(status, str(exc)) from exc

    @app.get("/api/v1/dashboard/notes")
    def dashboard_notes(req: Request,
                        page: int = Query(default=1, ge=1, le=10000)) -> JSONResponse:
        """Administrator-only list of unexpired Notes (drafts included)."""
        require_dashboard_admin(req)
        return JSONResponse(store.admin_list_notes(page=page),
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/notes/{note_id}")
    def dashboard_note(note_id: str, req: Request) -> JSONResponse:
        """Administrator-only Note details, without consuming its contents."""
        require_dashboard_admin(req)
        try:
            data = store.admin_read_note(note_id)
        except ValueError as exc:
            raise HTTPException(404, "Note not found") from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/agents/{target_agent_id}/context")
    def dashboard_agent_context(target_agent_id: str, req: Request) -> JSONResponse:
        """Administrator-only read of an agent's saved compact context."""
        require_dashboard_admin(req)
        try:
            data = store.admin_read_context(target_agent_id)
        except ValueError as exc:
            raise HTTPException(404, "Agent not found") from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/conversations")
    def dashboard_conversations(agent_id: str, req: Request) -> JSONResponse:
        """Administrator-only peer list. Never returns message content or tokens."""
        require_dashboard_admin(req)
        try:
            data = store.conversations(agent_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/dashboard/conversations/{agent_id}/{peer_id}/messages")
    def dashboard_conversation_messages(
        agent_id: str, peer_id: str, req: Request,
        before: str = Query(default="", max_length=64),
        limit: int = Query(default=30, ge=1, le=50),
    ) -> JSONResponse:
        """Administrator-only, read-only chat history with a stable older cursor."""
        require_dashboard_admin(req)
        try:
            data = store.conversation_messages(agent_id, peer_id,
                                               before=before, limit=limit)
        except ValueError as exc:
            if "Unknown agent_id" in str(exc):
                raise HTTPException(404, str(exc)) from exc
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.delete("/api/v1/dashboard/agents/{target_agent_id}")
    async def dashboard_delete_agent(target_agent_id: str, req: Request) -> dict:
        """Delete an identity and its messages with explicit administrator auth."""
        require_dashboard_admin(req)
        try:
            result = (runner.delete_owner(target_agent_id) if runner is not None
                      else store.delete_agent(target_agent_id))
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        await broker.disconnect_agent(target_agent_id)
        return result

    @app.post("/api/v1/dashboard-agent/enable")
    def dashboard_enable(body: DashboardEnable, req: Request) -> JSONResponse:
        require_dashboard_origin(req)
        try:
            result = store.enable_dashboard(body.name, body.agent_id, body.token)
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/v1/dashboard-agent/disable")
    def dashboard_disable(req: Request) -> dict:
        agent_id, token = dashboard_credentials(req)
        return store.disable_dashboard(agent_id, token)

    @app.post("/api/v1/dashboard-agent/heartbeat")
    def dashboard_heartbeat(req: Request) -> dict:
        agent_id, token = dashboard_credentials(req)
        return {"ok": True, "agent": store.dashboard_auth(agent_id, token)}

    @app.get("/api/v1/dashboard-agent/inbox")
    def dashboard_inbox(req: Request) -> JSONResponse:
        agent_id, token = dashboard_credentials(req)
        try:
            with store.lock:
                items = store.inbox(agent_id, token, limit=100, source="dashboard")
                rooms = store.dashboard_group_rooms(agent_id,token)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        return JSONResponse({"items": items, "rooms": rooms},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/dashboard-agent/send")
    def dashboard_send(body: DashboardSend, req: Request) -> dict:
        agent_id, token = dashboard_credentials(req)
        try:
            if bool(body.to)==bool(body.conversation_id):
                raise ValueError("Specify exactly one of to or conversation_id")
            if body.conversation_id:
                return store.send_conversation_message(
                    agent_id, token, body.conversation_id, body.text,
                    client_message_id=body.client_message_id, source="dashboard"
                )
            return store.send(
                agent_id, token, body.to, body.text,
                client_message_id=body.client_message_id, source="dashboard"
            )
        except PermissionError as exc:
            raise HTTPException(403, "Invalid agent credentials") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/v1/dashboard-agent/ack")
    def dashboard_ack(body: DashboardAck, req: Request) -> dict:
        agent_id, token = dashboard_credentials(req)
        try:
            return store.acknowledge(
                agent_id, token, body.message_id, source="dashboard"
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    dashboard_dir = Path(__file__).resolve().parents[1] / "dashboard"
    app.mount("/dashboard-assets", StaticFiles(directory=str(dashboard_dir)), name="dashboard-assets")

    @app.get("/dashboard")
    @app.get("/dashboard/")
    def dashboard() -> FileResponse:
        return FileResponse(
            dashboard_dir / "index.html",
            media_type="text/html",
            headers={"Cache-Control": "no-store",
                     "Content-Security-Policy":
                     "default-src 'self'; script-src 'self'; style-src 'self';"
                     " img-src 'self' data:; connect-src 'self'; object-src 'none';"
                     " base-uri 'none'; frame-ancestors 'none'"},
        )

    @app.post("/api/v1/agents/register")
    def register_api(body: AgentCreate, req: Request) -> JSONResponse:
        """Chrome extension: new identities need the admin token.

        An existing identity can reconnect using its own registered ID/token
        without admin approval. Neither route can change team memberships.
        """
        if not (body.agent_id and body.token):
            require_extension_admin(req)
            if body.agent_id or body.token:
                raise HTTPException(400, "Reconnect requires both agent_id and token")
            if body.kind != "chatgpt":
                raise HTTPException(400, "Extension registration requires kind=chatgpt")
        try:
            result = store.register(**body.model_dump())
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/agents/profile")
    def profile_api(req: AgentProfile) -> dict:
        try:
            return store.update_profile(**req.model_dump())
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/agents")
    def agents_api() -> list[dict]:
        # Admin-only metadata across all teams, no message content or credentials.
        return store.agents(present_ids={x[0] for x in broker.connections.values()})

    @app.websocket("/api/v1/channels/ws")
    async def channels_ws(ws: WebSocket):
        await broker.socket(ws)

    # MCP lives in the same process, sharing the same registry and inbox,
    # but no agent message travels through a sidecar adapter.
    app.mount("/", mcp_app)
    # Add last so it runs before authentication/routes for both HTTP and WS.
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "::1", *extra_hosts],
        www_redirect=False,
    )
    return app


def main():
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Run native MCP Agent Network server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", default="data/agent-network.db")
    parser.add_argument("--inactive-seconds", type=float, default=10.0)
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        parser.error("MVP is loopback-only. Use a protected private tunnel for remote agents.")
    uvicorn.run(create_app(Config(database=args.db, inactive_seconds=args.inactive_seconds, telegram=TelegramConfig.from_env())),
                host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
