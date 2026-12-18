"""Native, one-shot idle compaction for the managed root (not saved agent context)."""
from __future__ import annotations

import asyncio
import time

IDLE_SECONDS = 30 * 60
SCAN_SECONDS = 15
PREFLIGHT_SECONDS = 10
MIN_CONTEXT_PERCENT = 20


# Native work evidence, excluding compaction and session/compact hook items.
WORK_ITEMS = frozenset({"userMessage", "agentMessage", "reasoning", "plan",
                        "commandExecution", "fileChange", "mcpToolCall",
                        "dynamicToolCall", "functionCallOutput", "webSearch",
                        "collabAgentToolCall", "subAgentActivity", "imageView",
                        "imageGeneration", "sleep"})


class IdleCompact:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.root = None
        self.revision = 0
        self.reset()

    def reset(self):
        self.idle_since = self.usage = self.active_turn = self.consumed_turn = None
        self.awaiting_turn = self.needs_work = self.compacting = False
        self.revision += 1

    def state(self, root, state):
        if root != self.root:
            self.root = root
            self.reset()
        if state != "idle" or root is None:
            if self.idle_since is not None:
                self.revision += 1
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = self.clock()
            self.revision += 1

    def event(self, method, params):
        if params.get("threadId") != self.root or self.root is None:
            return
        if method == "turn/started":
            turn = params.get("turn")
            tid = turn.get("id") if isinstance(turn, dict) else None
            if not isinstance(tid, str) or not tid or tid == self.active_turn:
                return
            self.active_turn = tid
            self.usage = None
            # The first turn after a compact request might be the compact
            # itself OR a normal turn after rejection. Wait for real work
            # rather than classifying it permanently by event order.
            self.needs_work = self.awaiting_turn
            self.awaiting_turn = self.compacting = False
            items = turn.get("items")
            if self.needs_work and isinstance(items, list) and any(
                    isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"] in WORK_ITEMS
                    for item in items):
                self.needs_work = False
            self.revision += 1
            return

        tid = params.get("turnId")
        if not isinstance(tid, str) or not tid:
            return
        item = params.get("item")
        item_type = item.get("type") if isinstance(item, dict) else None
        item_event = method in ("item/started", "item/completed")
        compact_event = method == "thread/compacted" or (item_event and item_type == "contextCompaction")
        if compact_event:
            if self.active_turn not in (None, tid) and not self.awaiting_turn:
                return
            self.active_turn = tid
            self.usage = None
            self.awaiting_turn = False
            self.needs_work = True
            if method == "item/started":
                self.compacting = True
            elif method == "item/completed":
                self.compacting = False
            self.revision += 1
        elif item_event and tid == self.active_turn and isinstance(item_type, str) and item_type in WORK_ITEMS:
            # A mixed ordinary turn may continue doing model work after
            # built-in compaction. New usage is then meaningful again.
            if self.needs_work and not self.compacting:
                self.needs_work = False
                self.revision += 1
        elif method == "thread/tokenUsage/updated":
            if (self.awaiting_turn or self.needs_work or self.compacting or
                    tid == self.consumed_turn or self.active_turn not in (None, tid)):
                return
            self.active_turn = tid
            data = params.get("tokenUsage")
            last = data.get("last") if isinstance(data, dict) else None
            used = last.get("totalTokens") if isinstance(last, dict) else None
            window = data.get("modelContextWindow") if isinstance(data, dict) else None
            self.usage = (tid, used, window) if (
                type(used) is int and used >= 0 and type(window) is int and window > 0
            ) else None
            self.revision += 1

    def eligible(self):
        return bool(self.root and self.idle_since is not None and self.usage and
                    not self.awaiting_turn and not self.needs_work and not self.compacting and
                    self.clock() - self.idle_since >= IDLE_SECONDS and
                    100 * self.usage[1] > MIN_CONTEXT_PERCENT * self.usage[2])

    def consume(self):
        # Never replay the same measurement. A later ordinary turn must
        # supply fresh token evidence even if this RPC was rejected.
        self.consumed_turn = self.usage[0]
        self.usage = None
        self.awaiting_turn = True
        self.revision += 1


def owner_idle(own):
    if not isinstance(own, dict):
        return False
    jobs = own.get("jobs")
    quota = own.get("codex_quota") or {}
    return (isinstance(quota, dict) and quota.get("resume_state") not in ("pending", "claimed") and
            own.get("pending_messages") == 0 and isinstance(jobs, list) and
            all(isinstance(j, dict) and j.get("status") not in (None, "running", "queued") for j in jobs))


async def try_compact(session, proxy, owner_snapshot, stop):
    from .codex_rpc import CodexRPCError
    from .codex_proxy import SwitchRejected
    from .codex_runtime import ManagedError

    tracker = session.idle_compact
    if not tracker.eligible() or stop.is_set() or proxy.native_work_pending():
        return False
    async with session.turn_lock:
        if not tracker.eligible() or proxy.native_work_pending() or stop.is_set():
            return False
        tid = session.thread_id
        revision = tracker.revision
        try:
            async with asyncio.timeout(PREFLIGHT_SECONDS):
                await session.refresh_quota(force=True)
                if not session.quota or session.quota.status != "available":
                    return False
                if await session.refresh() != "idle":
                    return False
                await proxy.ensure_quiescent()
                if proxy.native_work_pending() or not owner_idle(await owner_snapshot()):
                    return False
        except (CodexRPCError, SwitchRejected, ManagedError, OSError,
                ValueError, TypeError, AttributeError, TimeoutError):
            return False
        if (stop.is_set() or session.rpc.closed.is_set() or session.thread_id != tid or
                session.state != "idle" or tracker.revision != revision or not tracker.eligible() or
                proxy.native_work_pending() or session.quota.status != "available"):
            return False
        tracker.consume()
        session.set_state("busy")
        session.set_submitting(True)
        try:
            await session.rpc.request("thread/compact/start", {"threadId": tid})
            print("Managed Codex: idle compaction accepted", flush=True)
            return True
        except (CodexRPCError, OSError):
            session.set_state("unknown")
            print("Managed Codex: idle compaction outcome unavailable; not retrying", flush=True)
            return False
        finally:
            session.set_submitting(False)


async def run_idle_compact(session, proxy, owner_snapshot, stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), SCAN_SECONDS)
            return
        except TimeoutError:
            pass
        await try_compact(session, proxy, owner_snapshot, stop)
