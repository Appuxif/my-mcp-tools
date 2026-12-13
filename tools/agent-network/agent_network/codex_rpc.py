"""App Server JSON-RPC over a private local Unix WebSocket.

The native Codex TUI is a separate client. No terminal input emulation,
automatic approvals, or forwarding Agent Network message bodies.
"""
from __future__ import annotations

import asyncio
import contextlib
import json

from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed


class CodexRPCError(RuntimeError):
    pass


class AppClient:
    def __init__(self, socket_path, on_event=lambda message: None):
        self.path = socket_path
        self.on_event = on_event
        self.closed = asyncio.Event()
        self.pending = {}
        self.next_id = 0
        self.socket = None
        self.reader = None

    async def __aenter__(self):
        self.socket = await unix_connect(str(self.path), uri="ws://localhost",
                                         proxy=None, open_timeout=5,
                                         max_size=16 * 1024 * 1024)
        self.reader = asyncio.create_task(self._read())
        try:
            await self.request("initialize", {"clientInfo": {
                "name": "agent-network", "title": "Agent Network", "version": "0.1.0",
            }, "capabilities": {"experimentalApi": True}})
            await self.socket.send(json.dumps({"method": "initialized"}))
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc):
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.socket is not None:
            with contextlib.suppress(Exception):
                await self.socket.close()
        self.closed.set()

    async def _read(self):
        try:
            async for raw in self.socket:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise CodexRPCError("Invalid App Server frame")
                if "method" in msg:
                    # Server requests (including approvals and user input)
                    # belong to the native UI. Never answer automatically.
                    self.on_event(msg)
                    continue
                if type(msg.get("id")) is not int:
                    continue
                future = self.pending.get(msg["id"])
                if future is None or future.done():
                    continue
                if "error" in msg:
                    code = msg["error"].get("code") if isinstance(msg["error"], dict) else None
                    if type(code) is not int:
                        code = None
                    # Raw errors may contain private input or configuration.
                    future.set_exception(CodexRPCError(f"App Server rejected RPC (code {code})"))
                elif isinstance(msg.get("result"), dict):
                    future.set_result(msg["result"])
                else:
                    future.set_exception(CodexRPCError("Invalid App Server result"))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self.closed.set()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(CodexRPCError("App Server connection lost"))

    async def request(self, method, params, *, timeout=30):
        if self.closed.is_set():
            raise CodexRPCError("App Server disconnected")
        self.next_id += 1
        ident = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            async with asyncio.timeout(timeout):
                await self.socket.send(json.dumps({"id": ident, "method": method, "params": params}))
                return await future
        except TimeoutError:
            # A mutating RPC may have committed. Do not replay it.
            raise CodexRPCError(f"App Server {method} timed out; outcome unknown") from None
        except (ConnectionClosed, OSError):
            raise CodexRPCError("App Server connection lost; outcome unknown") from None
        finally:
            self.pending.pop(ident, None)
            if not future.done():
                future.cancel()


def channel_state(status):
    if not isinstance(status, dict):
        return "unknown"
    return {"idle": "idle", "active": "busy"}.get(status.get("type"), "unknown")


class Session:
    """Exactly one managed root thread. Ignore all other thread events."""

    def __init__(self):
        self.thread_id = None
        self.cwd = None
        self.switching = False
        self._state = "unknown"
        self.submitting = False
        self.network_state = "connecting"
        self.revision = 0
        self.changed = asyncio.Event()
        self.rpc = None
        self.turn_lock = asyncio.Lock()

    @property
    def state(self):
        return "busy" if self.submitting or self.switching else self._state

    def set_state(self, state):
        self.revision += 1
        if self._state != state:
            self._state = state
            self.changed.set()

    def set_submitting(self, value):
        self.submitting = value
        self.revision += 1
        self.changed.set()

    def set_switching(self, value):
        self.switching = value
        self.revision += 1
        self.changed.set()

    def on_event(self, message):
        params = message.get("params")
        if not self.thread_id or not isinstance(params, dict):
            return
        if params.get("threadId") != self.thread_id:
            return
        method = message.get("method")
        if "id" in message:
            self.set_state("busy")
        elif method == "thread/status/changed":
            self.set_state(channel_state(params.get("status")))
        elif method == "turn/started":
            self.set_state("busy")
        elif method == "turn/completed":
            # The authoritative status event also arrives. Never infer idle
            # from completion of an unrelated/older turn.
            self.changed.set()

    async def refresh(self, *, timeout=5):
        if not self.thread_id or self.rpc is None or self.rpc.closed.is_set():
            self.set_state("unknown")
            return self.state
        if self.submitting or self.switching:
            return "busy"
        revision, tid = self.revision, self.thread_id
        try:
            result = await self.rpc.request("thread/read", {
                "threadId": tid, "includeTurns": False,
            }, timeout=timeout)
            thread = result.get("thread", {})
            if thread.get("id") != tid:
                raise CodexRPCError("Unexpected thread identity")
        except (CodexRPCError, AttributeError, TypeError):
            if revision == self.revision and tid == self.thread_id:
                self.set_state("unknown")
            return self.state
        # A newer event or root switch observed while the read was in flight wins.
        if revision == self.revision and tid == self.thread_id:
            self.set_state(channel_state(thread.get("status")))
        return self.state

    async def start_turn(self, prompt, *, stop=None):
        async with self.turn_lock:
            return await self.start_turn_locked(prompt, stop=stop)

    async def start_turn_locked(self, prompt, *, stop=None):
        """Caller owns turn_lock (including during a root transition)."""
        if await self.refresh() != "idle" or (stop is not None and stop.is_set()):
            return False
        self.set_state("busy")
        self.set_submitting(True)
        try:
            result = await self.rpc.request("turn/start", {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": prompt}],
            })
            if not isinstance(result.get("turn"), dict) or not result["turn"].get("id"):
                raise CodexRPCError("Invalid turn acceptance")
            return True
        except (CodexRPCError, OSError):
            self.set_state("unknown")
            raise
        finally:
            self.set_submitting(False)

    async def queue_wake(self, wake_id, prompt, *, stop):
        """Use native FIFO queue; turn/start can steer an already-active turn."""
        async with self.turn_lock:
            if stop.is_set() or await self.refresh() != "idle":
                return "busy"
            result = await self.rpc.request("thread/queue/list", {
                "threadId": self.thread_id, "limit": 1,
            })
            items = result.get("data")
            if not isinstance(items, list):
                raise CodexRPCError("Invalid queue snapshot")
            if items or result.get("nextCursor") or self.state != "idle" or stop.is_set():
                return "busy"
            self.set_submitting(True)
            try:
                client_id = "agent-network-wake-" + wake_id
                result = await self.rpc.request("thread/queue/add", {
                    "threadId": self.thread_id,
                    "clientUserMessageId": client_id,
                    "input": [{"type": "text", "text": prompt}],
                })
                item = result.get("queuedSubmission")
                if not isinstance(item, dict) or item.get("clientUserMessageId") != client_id or not item.get("id"):
                    raise CodexRPCError("Invalid queue acceptance")
                # The verified Codex version drains its queue automatically.
                # Never steer, manually reorder, or retry an ambiguous write.
                return "queued"
            except (CodexRPCError, OSError):
                self.set_state("unknown")
                raise
            finally:
                self.set_submitting(False)
