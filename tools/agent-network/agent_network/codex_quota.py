"""Sanitized Codex account quota evidence; never infer permission from time."""
from __future__ import annotations

import time
import uuid

BLOCKED = frozenset({"rate_limited", "blocked"})
SPEND_ERRORS = frozenset({"apiKeySpendLimitExceeded", "projectSpendLimitExceeded",
                          "organizationSpendLimitExceeded"})
SPEND_REASONS = frozenset({"workspace_owner_credits_depleted", "workspace_member_credits_depleted",
                           "workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached"})
REASONS = frozenset({"usage_limit", "spend_limit", "account_permission", "unknown", "available"})


def canonical_id(value):
    try:
        return value if str(uuid.UUID(value)) == value else None
    except (ValueError, TypeError, AttributeError):
        return None


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def windows(snapshot):
    result = []
    for key in ("primary", "secondary"):
        item = snapshot.get(key)
        if not isinstance(item, dict) or not integer(item.get("usedPercent"), 0, 10000):
            continue
        mins, reset = item.get("windowDurationMins"), item.get("resetsAt")
        result.append({"window": key, "used_percent": item["usedPercent"],
                       "duration_minutes": mins if integer(mins, 1, 525600) else None,
                       "reset_at": reset if integer(reset, 1, 4102444800) else None})
    return result


class QuotaTracker:
    def __init__(self):
        self.status = "unknown"
        self.reason = "unknown"
        self.windows = []
        self.reset_at = None
        self.revision = 0
        self.next_read = 0.0
        self.cycle_id = None
        self.completed_turn_id = None
        self.completed_thread_id = None
        self.interrupted_after_turn_id = None
        self.active_turn_id = None
        self.blocked_turn_id = None

    def block(self, status, reason):
        if self.status not in BLOCKED:
            self.cycle_id = str(uuid.uuid4())
            self.interrupted_after_turn_id = self.completed_turn_id
            self.blocked_turn_id = self.active_turn_id
        self.status, self.reason = status, reason
        saturated = [w for w in self.windows if w["used_percent"] >= 100]
        self.reset_at = (max(w["reset_at"] for w in saturated)
                         if status == "rate_limited" and saturated and all(w["reset_at"] for w in saturated)
                         else None)

    def invalidate(self):
        self.revision += 1
        self.next_read = 0.0
        if self.status not in BLOCKED:
            self.status, self.reason = "unknown", "unknown"

    def unavailable(self):
        if self.status not in BLOCKED:
            self.status, self.reason = "unknown", "unknown"

    def observe(self, payload, *, authoritative):
        if not isinstance(payload, dict):
            self.unavailable()
            return
        snap = payload.get("rateLimits")
        buckets = payload.get("rateLimitsByLimitId")
        if isinstance(buckets, dict) and isinstance(buckets.get("codex"), dict):
            snap = buckets["codex"]
        if not isinstance(snap, dict) or snap.get("limitId") not in (None, "codex"):
            if authoritative:
                self.unavailable()
            return
        new = windows(snap)
        if authoritative:
            self.windows = new
        else:
            merged = {w["window"]: w for w in self.windows}
            merged.update({w["window"]: w for w in new})
            self.windows = list(merged.values())
        reached = snap.get("rateLimitReachedType")
        allowed = payload.get("ordinaryUsageAllowed") if authoritative else None
        saturated = any(w["used_percent"] >= 100 for w in self.windows)
        if (isinstance(reached, str) and reached in SPEND_REASONS) or snap.get("spendControlReached") is True:
            self.block("blocked", "spend_limit")
        elif reached == "rate_limit_reached" or saturated:
            self.block("rate_limited", "usage_limit")
        elif allowed is False:
            self.block("blocked", "account_permission")
        elif authoritative and allowed is True:
            self.status, self.reason, self.reset_at = "available", "available", None
        elif authoritative:
            self.unavailable()
        # Sparse notifications and reset timestamps never unlock a block.

    def error(self, info):
        if info == "usageLimitExceeded":
            self.block("rate_limited", "usage_limit")
        elif isinstance(info, str) and info in SPEND_ERRORS:
            self.block("blocked", "spend_limit")
        else:
            return False
        self.revision += 1
        self.next_read = 0.0
        return True

    def schedule_read(self):
        # Slow metadata-only polling, with a prompt check near the reset.
        delay = 120 if self.status in BLOCKED else 60
        if self.status == "rate_limited" and self.reset_at:
            delay = min(delay, max(30, self.reset_at - time.time() + 2))
        self.next_read = time.monotonic() + delay

    def report(self, thread_id):
        return {"status": self.status, "reason": self.reason,
                "windows": self.windows, "reset_at": self.reset_at,
                "thread_id": thread_id, "cycle_id": self.cycle_id,
                "completed_turn_id": self.completed_turn_id if self.completed_thread_id == thread_id else None,
                "interrupted_after_turn_id": self.interrupted_after_turn_id}
