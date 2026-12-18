"""Private, single-client native TUI relay with explicit root replacement.

The App Server credential is runtime-wide, not thread-scoped. This guards
the supported managed UI path; it is not isolation against the local OS user
or arbitrary tools/subprocesses that already hold that runtime credential.
Never log JSON-RPC payloads or answer native approval requests.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import uuid

from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import unix_serve
from websockets.exceptions import ConnectionClosed

from .codex_rpc import CodexRPCError
from .codex_runtime import (
    ManagedError, identifier, switch_binding, mark_recovery_accepted,
)

MAX_FRAME = 16 * 1024 * 1024
MAX_LOADED = 128
MAX_PENDING = 256
MAX_BUFFERED = 256
SWITCH_TIMEOUT = 90

# Native reads and unsubscribe are safe for old threads. Do not allow
# launching or mutating another root (even a retired root of this agent).
READ_METHODS = frozenset({
    "thread/read", "thread/list", "thread/loaded/list", "thread/search",
    "thread/search/stream", "thread/search/cancel", "thread/searchOccurrences",
    "thread/search/stream/cancel", "thread/turns/list", "thread/items/list",
    "thread/items/read", "thread/metadata/list", "thread/queue/list",
    "thread/goal/get", "thread/backgroundTerminals/list", "thread/attachment/list",
    "thread/attachmentOwner/list", "thread/timeline/list", "thread/readState/update",
    "thread/unsubscribe", "mcpServerStatus/list",
})

RECOVERY_PROMPT = (
    "The operator started a fresh conversation for this existing Agent Network identity. "
    "Follow the installed Agent Network skill's initialization and task-history recovery procedure. "
    "Use the current runtime identity, read permanent instructions and restore the saved context, "
    "reconcile the current task and TODOs, and read and acknowledge pending messages. "
    "Read relevant retained conversation history only as needed. "
    "Continue only authorized unfinished work; do not assume the old chat transcript was copied."
)


class SwitchRejected(RuntimeError):
    """A safe precondition rejection before creating a destination."""


def is_id(value):
    return type(value) in (str, int)


def root_start(params):
    # Observed native TUI /new in 0.177.4. Auxiliary title threads have
    # threadSource=thread_title, ephemeral=true; neither events nor a
    # missing/unknown source are evidence of a user root switch.
    return (params.get("threadSource") == "user" and params.get("ephemeral") is False
            and params.get("sessionStartSource") in (None, "clear"))


def title_start(params):
    return params.get("threadSource") == "thread_title" and params.get("ephemeral") is True


def empty_page(result):
    return isinstance(result, dict) and result.get("data") == [] and not result.get("nextCursor")


@dataclass
class Pending:
    method: str
    target: str | None = None
    future: asyncio.Future | None = None


class TuiProxy:
    def __init__(self, session, spec, token_id, stop, instructions, native_path):
        self.session = session
        self.spec = spec
        self.token_id = token_id
        self.stop = stop
        self.instructions = instructions
        self.native_path = native_path
        self.attached = False
        self.relay = None
        self.native_waiting = 0
        self.recovering = None

    async def listen(self, path):
        return await unix_serve(self.handle, str(path), max_size=MAX_FRAME, close_timeout=2)

    async def handle(self, front):
        # Multiple independent TUI clients could select different roots.
        # Native detach/re-attach is supported, concurrent UI attachments aren't.
        if self.attached or self.stop.is_set():
            await front.close(code=1013, reason="Managed session already attached or stopping")
            return
        self.attached = True
        try:
            async with unix_connect(str(self.native_path), uri="ws://localhost",
                                    proxy=None, max_size=MAX_FRAME, close_timeout=2) as back:
                self.relay = Relay(self, front, back)
                await self.relay.run()
        except (ConnectionClosed, OSError, TimeoutError, CodexRPCError, ValueError, TypeError, AttributeError):
            pass
        finally:
            self.relay = None
            self.attached = False

    def native_work_pending(self):
        return bool(self.native_waiting or (self.relay and any(
            p.method not in READ_METHODS for p in self.relay.pending.values())))

    async def ensure_quiescent(self):
        """No executing/queued old work or background terminals; never kill them."""
        rpc = self.session.rpc
        old = self.session.thread_id
        loaded = await rpc.request("thread/loaded/list", {"limit": MAX_LOADED})
        ids = loaded.get("data")
        if (not isinstance(ids, list) or len(ids) > MAX_LOADED or loaded.get("nextCursor")
                or old not in ids or not all(isinstance(t, str) for t in ids)):
            raise SwitchRejected("Cannot verify all loaded threads; finish work or restart the session.")
        async def check(tid):
            info = (await rpc.request("thread/read", {"threadId": tid, "includeTurns": False})).get("thread", {})
            if info.get("id") != tid:
                raise SwitchRejected("Cannot verify loaded thread identity.")
            status = (info.get("status") or {}).get("type")
            if status == "notLoaded" and tid != old:
                return
            if status != "idle":
                raise SwitchRejected("Finish active turns and subagents before /new.")
            for method in ("thread/queue/list", "thread/backgroundTerminals/list"):
                result = await rpc.request(method, {"threadId": tid, "limit": 1})
                if not empty_page(result):
                    raise SwitchRejected("Finish queued work and background terminals before /new.")
            # An idle snapshot alone doesn't exclude autonomous goal continuation.
            if info.get("ephemeral") is not True:
                result = await rpc.request("thread/goal/get", {"threadId": tid})
                if not isinstance(result, dict) or "goal" not in result:
                    raise SwitchRejected("Cannot verify the old thread's goal.")
                goal = result["goal"]
                if goal is not None and (not isinstance(goal, dict) or goal.get("threadId") != tid or
                        goal.get("status") not in ("paused", "blocked", "usageLimited", "budgetLimited", "complete")):
                    raise SwitchRejected("Pause or finish active goals before /new.")

        for tid in set(ids) - {old}:
            await check(tid)
        await check(old)
        final = await rpc.request("thread/loaded/list", {"limit": MAX_LOADED})
        if (not isinstance(final.get("data"), list) or final.get("nextCursor") or
                old not in final["data"] or not set(final["data"]) <= set(ids)):
            raise SwitchRejected("Loaded threads changed during /new; retry when idle.")
        # Include descendants and auxiliaries. This App Server belongs to
        # one agent; unsubscribe only these two managed client connections.
        return [old, *sorted(set(ids) - {old})]

    async def descendant(self, tid):
        # Read metadata, not events, and require a parent chain to this root.
        # Unknown or unloaded unrelated threads cannot be resumed/mutated.
        seen = set()
        for _ in range(16):
            if tid == self.session.thread_id:
                return True
            if not isinstance(tid, str) or tid in seen:
                return False
            seen.add(tid)
            try:
                row = (await self.session.rpc.request("thread/read", {
                    "threadId": tid, "includeTurns": False,
                })).get("thread", {})
            except CodexRPCError:
                return False
            if row.get("id") != tid:
                return False
            tid = row.get("parentThreadId")
        return False

    def durable_root(self, result, old):
        thread = result.get("thread")
        if not isinstance(thread, dict):
            raise ManagedError("Invalid new root response")
        tid = identifier(thread.get("id"), "new Codex root")
        cwd = thread.get("cwd")
        path = thread.get("path")
        if (tid == old or thread.get("ephemeral") is not False or thread.get("parentThreadId")
                or thread.get("attachedToThreadId") or thread.get("forkedFromId")
                or isinstance(thread.get("source"), dict) and "subAgent" in thread["source"]
                or not isinstance(cwd, str) or not Path(cwd).is_absolute()
                or not isinstance(path, str) or not Path(path).is_absolute()
                or not Path(path).resolve().is_relative_to(Path(self.spec["codex_home"]).resolve())):
            raise ManagedError("App Server did not create a fresh persistent root")
        return tid, cwd, Path(path)

    async def commit(self, result, old, retired):
        """Materialize first, then reserve the new root atomically; old stays durable."""
        tid, cwd, path = self.durable_root(result, old)
        rpc = self.session.rpc
        # Empty persistent threads are not resumable until materialized. On
        # the tested native version name/set saves it without a model turn.
        await rpc.request("thread/name/set", {"threadId": tid, "name": "Agent Network · New chat"})
        if not path.is_file() or path.stat().st_size == 0:
            raise ManagedError("New thread was not persisted; old binding retained")
        resumed = await rpc.request("thread/resume", {
            "threadId": tid, "excludeTurns": True,
            "developerInstructions": self.instructions,
        })
        if (resumed.get("thread", {}).get("id") != tid or
                resumed["thread"].get("cwd") != cwd):
            raise ManagedError("Could not subscribe to the durable new root")
        if self.stop.is_set():
            raise ManagedError("Managed session is stopping")
        self.spec["generation"] = await asyncio.to_thread(
            switch_binding, self.spec["port"], self.spec["agent_id"], self.token_id,
            self.spec["generation"], old, tid, cwd,
        )
        # No await between the durable CAS and changing the live root.
        self.session.thread_id = tid
        self.session.cwd = cwd
        self.session.set_state("unknown")
        for tid in retired:
            reply = await rpc.request("thread/unsubscribe", {"threadId": tid})
            if reply.get("status") not in ("unsubscribed", "notSubscribed", "notLoaded"):
                raise ManagedError("Old supervisor subscription could not be released")

    async def recover_locked(self):
        # Pending recovery is set in the same transaction as the new binding.
        # On a crash or uncertain turn acceptance, launch can recover it again.
        self.session.set_switching(False)
        self.recovering = self.session.thread_id
        if not await self.session.start_turn_locked(RECOVERY_PROMPT, stop=self.stop):
            raise ManagedError("Could not start the new root's recovery turn")
        try:
            accepted = await asyncio.to_thread(
                mark_recovery_accepted, self.spec["port"], self.spec["agent_id"],
                self.spec["generation"], self.token_id,
            )
            if not accepted:
                print("Root recovery acknowledgement unavailable; relaunch may repeat it", flush=True)
        except Exception:
            print("Root recovery acknowledgement unavailable; relaunch may repeat it", flush=True)


class Relay:
    def __init__(self, proxy, front, back):
        self.proxy = proxy
        self.front, self.back = front, back
        self.pending = {}
        self.title_threads = set()
        self.root_attached = False
        self.buffering = False
        self.buffer = []
        self.buffer_bytes = 0
        self.send_lock = asyncio.Lock()

    @property
    def session(self):
        return self.proxy.session

    async def send_front(self, raw):
        async with self.send_lock:
            await self.front.send(raw)

    async def error(self, ident, message):
        await self.send_front(json.dumps({"id": ident, "error": {"code": -32000, "message": message}}))

    async def forward(self, raw):
        # Closing a WebSocket doesn't discard its already buffered frames.
        # This fence must be immediately before every new upstream send,
        # including requests whose validation awaited an RPC and native
        # approval responses. In-flight sends cannot be recalled.
        if self.proxy.stop.is_set():
            raise CodexRPCError("Managed session is stopping")
        await self.back.send(raw)

    async def exchange(self, msg):
        ident = msg["id"]
        if ident in self.pending:
            raise CodexRPCError("Duplicate request ID")
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = Pending(msg["method"], future=future)
        try:
            await self.forward(json.dumps(msg))
            return await future
        finally:
            self.pending.pop(ident, None)

    async def flush_response(self, response):
        async with self.send_lock:
            await self.front.send(json.dumps(response))
            for raw in self.buffer:
                await self.front.send(raw)
            self.buffer.clear()
            self.buffer_bytes = 0
            self.buffering = False

    async def switch(self, msg):
        ident = msg["id"]
        if not self.root_attached or self.proxy.stop.is_set():
            await self.error(ident, "Attach to the managed root before starting a new chat.")
            return
        # Already-forwarded native mutations might still be in flight even
        # when an idle snapshot is observed; do not race them.
        if any(p.method not in READ_METHODS for p in self.pending.values()):
            await self.error(ident, "Wait for existing Codex requests to settle before /new.")
            return
        attempted = False
        async with self.session.turn_lock:
            if self.proxy.stop.is_set():
                return
            self.session.set_switching(True)
            try:
                async with asyncio.timeout(SWITCH_TIMEOUT):
                    try:
                        retired = await self.proxy.ensure_quiescent()
                    except (SwitchRejected, CodexRPCError, TimeoutError) as exc:
                        message = str(exc) if isinstance(exc, SwitchRejected) else "Cannot confirm the old root is idle; retry /new later."
                        await self.error(ident, message)
                        return
                    if self.proxy.stop.is_set():
                        await self.error(ident, "Managed session is stopping.")
                        return
                    old = self.session.thread_id
                    msg["params"]["developerInstructions"] = self.proxy.instructions
                    self.buffering = True
                    attempted = True
                    response = await self.exchange(msg)
                    if "error" in response:
                        attempted = False
                        await self.flush_response(response)
                        return
                    await self.proxy.commit(response.get("result", {}), old, retired)
                    # The native UI will also unsubscribe after processing
                    # the start response. Releasing its subscription here
                    # guarantees no stale subscriber even on a fast detach.
                    for tid in retired:
                        reply = await self.exchange({
                            "id": "agent-network-unsubscribe-" + str(uuid.uuid4()),
                            "method": "thread/unsubscribe", "params": {"threadId": tid},
                        })
                        if reply.get("result", {}).get("status") not in ("unsubscribed", "notSubscribed", "notLoaded"):
                            raise ManagedError("Old UI subscription could not be released")
                    self.title_threads.clear()
                    await self.flush_response(response)
                    await self.proxy.recover_locked()
                    print("Managed Codex root switched; recovery turn accepted", flush=True)
            except asyncio.CancelledError:
                if attempted:
                    self.proxy.stop.set()
                raise
            except Exception:
                if attempted:
                    # Unknown mutation outcome, or committed binding whose
                    # subscription/recovery failed: stop this runtime and
                    # resume from the authoritative durable binding next time.
                    self.proxy.stop.set()
                    print("Managed root switch interrupted; relaunch to recover the saved binding", flush=True)
                    await self.front.close(code=1011, reason="Root switch interrupted; relaunch the managed session")
                else:
                    await self.error(ident, "Could not verify safe root switching.")
            finally:
                self.session.set_switching(False)

    async def client(self):
        async for raw in self.front:
            if self.proxy.stop.is_set():
                return
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                raise ValueError("Invalid TUI frame")
            method = msg.get("method")
            ident = msg.get("id")
            if not isinstance(method, str):
                # Native approval/user-input responses pass through unchanged.
                await self.forward(raw)
                continue
            if not is_id(ident):
                # Only protocol notifications, not request-shaped thread/turn
                # mutations with a missing ID, can bypass the request guard.
                if method.startswith(("thread/", "turn/")):
                    raise ValueError("Thread request requires an ID")
                await self.forward(raw)
                continue
            params = msg.get("params") or {}
            if not isinstance(params, dict) or ident in self.pending or len(self.pending) >= MAX_PENDING:
                raise ValueError("Invalid or excessive TUI requests")
            if method == "thread/start":
                if root_start(params):
                    msg["params"] = params
                    self.proxy.native_waiting += 1
                    try:
                        await self.switch(msg)
                    finally:
                        self.proxy.native_waiting -= 1
                    if self.proxy.stop.is_set():
                        return
                    continue
                if not title_start(params):
                    await self.error(ident, "Unsupported thread creation in managed Codex; use /new.")
                    continue
            elif method == "thread/fork":
                await self.error(ident, "Forking a managed root is not supported; use /new.")
                continue
            elif method not in READ_METHODS:
                tid = params.get("threadId")
                if method == "thread/resume" and (params.get("path") is not None or params.get("history") is not None):
                    await self.error(ident, "Managed resume must use a verified thread ID.")
                    continue
                if tid is not None or method.startswith(("thread/", "turn/")):
                    if (not isinstance(tid, str) or
                            (tid != self.session.thread_id and tid not in self.title_threads and
                             not await self.proxy.descendant(tid))):
                        await self.error(ident, "Cannot execute in another root thread; use /new or relaunch the agent.")
                        continue
                if method in ("turn/start", "turn/steer") and tid == self.proxy.recovering:
                    # Do not accidentally steer the wrapper's recovery turn
                    # with a first user message buffered during the switch.
                    if await self.session.refresh() != "idle":
                        await self.error(ident, "Wait for recovery or use the native message queue.")
                        continue
                    self.proxy.recovering = None
                if method == "thread/resume" and tid == self.session.thread_id:
                    params["developerInstructions"] = self.proxy.instructions
                    msg["params"] = params
                    raw = json.dumps(msg)
            if method in READ_METHODS:
                self.pending[ident] = Pending(method, params.get("threadId"))
                await self.forward(raw)
            else:
                # Serialize native mutations with the idle compaction preflight.
                # The pending marker survives until the upstream response.
                self.proxy.native_waiting += 1
                try:
                    async with self.session.turn_lock:
                        self.pending[ident] = Pending(method, params.get("threadId"))
                        await self.forward(raw)
                finally:
                    self.proxy.native_waiting -= 1

    async def server(self):
        async for raw in self.back:
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                raise ValueError("Invalid App Server frame")
            ident = msg.get("id")
            if "method" not in msg and is_id(ident):
                pending = self.pending.pop(ident, None)
                if pending:
                    if pending.future is not None:
                        if not pending.future.done():
                            pending.future.set_result(msg)
                        continue
                    if pending.method in ("thread/resume", "thread/start"):
                        result = msg.get("result")
                        thread = result.get("thread") if isinstance(result, dict) else None
                        thread = thread if isinstance(thread, dict) else {}
                    if pending.method == "thread/resume" and pending.target == self.session.thread_id:
                        if thread.get("id") == self.session.thread_id:
                            self.root_attached = True
                    if pending.method == "thread/start" and "error" not in msg:
                        # Only the explicitly allowed ephemeral title request
                        # reaches this path, never an operator root switch.
                        if thread.get("ephemeral") is not True or not isinstance(thread.get("id"), str):
                            self.proxy.stop.set()
                            raise CodexRPCError("Unexpected auxiliary thread")
                        self.title_threads.add(thread["id"])
                    if pending.method == "thread/unsubscribe" and "error" not in msg:
                        self.title_threads.discard(pending.target)
            # Delay notifications during the switch so native TUI receives
            # its start response before the new thread's lifecycle events.
            # Requests for human approval are never answered by the relay.
            if self.buffering and "method" in msg and "id" not in msg:
                async with self.send_lock:
                    if self.buffering:
                        self.buffer_bytes += len(raw.encode("utf-8") if isinstance(raw, str) else raw)
                        if len(self.buffer) >= MAX_BUFFERED or self.buffer_bytes > MAX_FRAME:
                            self.proxy.stop.set()
                            raise CodexRPCError("Root switch notification buffer exceeded")
                        self.buffer.append(raw)
                        continue
            await self.send_front(raw)

    async def run(self):
        tasks = [asyncio.create_task(self.client()), asyncio.create_task(self.server()),
                 asyncio.create_task(self.front.wait_closed())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
