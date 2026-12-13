"""Small transactional UI invalidation revisions, never message payloads.

Revisions are internal to the server. The opt-in Chrome adapter receives
only a hint to refresh its own authenticated view.
"""
from __future__ import annotations

from dataclasses import dataclass, field


def init_ui_revisions(store):
    def bump(expr):
        return (
            "INSERT INTO agent_ui_revisions(agent_id,revision) "
            f"SELECT agent_id,1 FROM agents WHERE agent_id IN ({expr}) "
            "ON CONFLICT(agent_id) DO UPDATE SET revision=revision+1;"
        )

    def trigger(name, event, table, expr, when=""):
        return (
            f"CREATE TRIGGER IF NOT EXISTS ui_rev_{name} AFTER {event} ON {table} "
            + (f"WHEN {when} " if when else "")
            + "BEGIN " + bump(expr) + " END"
        )

    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS agent_ui_revisions("
            "agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,"
            "revision INTEGER NOT NULL DEFAULT 0)"
        )
        # Presence-only channel heartbeats and token usage do not invalidate UI.
        store.db.execute(trigger(
            "agent_update", "UPDATE OF name,kind,role,current_task,task_status,"
            "last_wake_at,last_wake_result", "agents",
            "NEW.agent_id",
            "OLD.name IS NOT NEW.name OR OLD.kind IS NOT NEW.kind OR "
            "OLD.role IS NOT NEW.role OR OLD.current_task IS NOT NEW.current_task OR "
            "OLD.task_status IS NOT NEW.task_status OR OLD.last_wake_at IS NOT NEW.last_wake_at OR "
            "OLD.last_wake_result IS NOT NEW.last_wake_result",
        ))
        for table in ("agent_todos", "agent_tasks", "command_jobs",
                      "conversation_members", "agent_teams"):
            for event, ref in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
                store.db.execute(trigger(f"{table}_{event.lower()}", event, table, f"{ref}.agent_id"))
        for event, ref in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            store.db.execute(trigger(
                f"job_steps_{event.lower()}", event, "command_job_steps",
                f"SELECT agent_id FROM command_jobs WHERE job_id={ref}.job_id",
            ))
            store.db.execute(trigger(
                f"messages_{event.lower()}", event, "messages",
                f"{ref}.sender_id,{ref}.recipient_id",
            ))
            store.db.execute(trigger(
                f"receipts_{event.lower()}", event, "message_receipts",
                f"SELECT {ref}.recipient_id UNION SELECT sender_id FROM messages WHERE message_id={ref}.message_id",
            ))
        store.db.execute(trigger(
            "channel_update", "UPDATE OF connected,state,last_wake_result", "channels",
            "NEW.agent_id",
            "OLD.connected IS NOT NEW.connected OR OLD.state IS NOT NEW.state OR "
            "OLD.last_wake_result IS NOT NEW.last_wake_result",
        ))


@dataclass
class UiSubscription:
    agent_id: str
    credential_digest: str = field(repr=False)
    revision: int = -1


def channel_revisions(store, subscriptions: dict[str, UiSubscription]):
    """Read revisions only for currently authorized, connected subscriptions.

    Check the same primary/scoped credential conditions as Store.verify,
    without renewing a scoped lease merely because the server emits UI hints.
    The digest is held only in memory and never exposed by the UI protocol.
    """
    from .store import CHAT_TOKEN_IDLE_SECONDS, now

    entries = list(subscriptions.items())
    result = {}
    with store.lock:
        cutoff = now() - CHAT_TOKEN_IDLE_SECONDS
        for start in range(0, len(entries), 200):
            batch = entries[start:start+200]
            values = ",".join("(?,?,?)" for _ in batch)
            params = [value for cid, sub in batch
                      for value in (cid, sub.agent_id, sub.credential_digest)]
            result.update({
                row["channel_id"]: row["revision"]
                for row in store.db.execute(
                    f"WITH subscribed(channel_id,agent_id,credential_digest) AS (VALUES {values}) "
                    "SELECT c.channel_id,coalesce(r.revision,0) AS revision "
                    "FROM subscribed s JOIN channels c "
                    "ON c.channel_id=s.channel_id AND c.agent_id=s.agent_id "
                    "JOIN agents a ON a.agent_id=c.agent_id "
                    "LEFT JOIN agent_ui_revisions r ON r.agent_id=c.agent_id "
                    "WHERE c.connected=1 AND c.kind='chatgpt' AND a.kind='chatgpt' "
                    "AND (a.token_hash=s.credential_digest OR EXISTS ("
                    "SELECT 1 FROM agent_chat_tokens t WHERE t.agent_id=a.agent_id "
                    "AND t.token_hash=s.credential_digest AND t.last_used_at>?))",
                    (*params, cutoff),
                )
            })
    return result
