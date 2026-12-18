"""Durable agent registry and inbox. The server never interprets or executes messages."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from dataclasses import dataclass
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .mcp_debug import is_secret_field, redact
from .jobs import JobsMixin, SCHEMA as JOB_SCHEMA
from .ui_revision import init_ui_revisions
from .conversations import ConversationsMixin
from .todos import TodosMixin
from .tasks import TasksMixin
from .runtime_migration import RuntimeMigrationMixin
from .quota_recovery import QuotaRecoveryMixin
from .profile_validation import (validate_agent_name, validate_team_names,
                                 MAX_ROLE_LENGTH, MAX_PURPOSE_LENGTH)



MESSAGE_TTL_SECONDS = 24 * 60 * 60
MAX_SCHEDULE_DELAY = 30 * MESSAGE_TTL_SECONDS
MAX_SCHEDULED_PER_SENDER = 100
NOTE_TTL_SECONDS = 48 * 60 * 60
CHAT_TOKEN_IDLE_SECONDS = 30 * 24 * 60 * 60
MAX_NOTE_BYTES = 128 * 1024
MAX_SUBNOTES = 100
MAX_CONTEXT_BYTES = 128 * 1024
MAX_INSTRUCTIONS_BYTES = 128 * 1024
MAX_TOOL_ARGUMENT_BYTES = 256 * 1024


@dataclass(frozen=True)
class LocalAgentAccess:
    """Internal identity supplied only by the authenticated local CLI adapter."""
    agent_id: str


AgentCredential = str | LocalAgentAccess


class InvalidAgentToken(PermissionError):
    """Expected authentication rejection, distinct from OS permission errors."""


def now() -> float:
    return time.time()


def opaque_id() -> str:
    return str(uuid.uuid4())


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def public_agent(row: sqlite3.Row, *, present: bool = False, active_window: float = 90.0) -> dict:
    data = dict(row)
    data.pop("token_hash", None)
    last_mcp = data.get("last_mcp_activity") or 0
    last_channel = data.get("last_channel_activity") or 0
    if data["kind"] == "dashboard":
        data["online"] = bool(data["dashboard_enabled"] and
                              (data["last_dashboard_seen"] or 0) > now() - 35)
    else:
        data["online"] = bool(present or max(last_mcp, last_channel) > now() - active_window)
    data["active_mcp"] = bool(last_mcp > now() - 60)
    return data


class Store(JobsMixin, ConversationsMixin, TodosMixin, TasksMixin, RuntimeMigrationMixin, QuotaRecoveryMixin):
    message_ttl_seconds = MESSAGE_TTL_SECONDS

    @staticmethod
    def _conversation_now():
        return now()

    def __init__(self, path: str | Path):
        path = str(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock, self.db:
            # Backfill legacy agents once, recorded transactionally after DDL.
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA busy_timeout=5000;
                CREATE TABLE IF NOT EXISTS agents(
                    agent_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    role TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    current_task TEXT NOT NULL DEFAULT '',
                    task_status TEXT NOT NULL DEFAULT 'idle',
                    token_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_mcp_activity REAL,
                    last_poll_at REAL,
                    last_channel_activity REAL,
                    last_wake_at REAL,
                    last_wake_result TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS messages(
                    message_id TEXT PRIMARY KEY,
                    sender_id TEXT NOT NULL REFERENCES agents(agent_id),
                    recipient_id TEXT NOT NULL REFERENCES agents(agent_id),
                    body TEXT NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    client_message_id TEXT,
                    created_at REAL NOT NULL,
                    acknowledged_at REAL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE UNIQUE INDEX IF NOT EXISTS msg_dedup
                  ON messages(sender_id, client_message_id)
                  WHERE client_message_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS inbox_pending
                  ON messages(recipient_id, status, created_at);
                CREATE INDEX IF NOT EXISTS messages_expiration
                  ON messages(created_at);
                CREATE INDEX IF NOT EXISTS messages_sender_time
                  ON messages(sender_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS messages_recipient_time
                  ON messages(recipient_id, created_at DESC);
                -- Remove indexes used by the previous per-status retention policy.
                DROP INDEX IF EXISTS pending_expiration;
                DROP INDEX IF EXISTS acknowledged_by_recipient;
                CREATE TABLE IF NOT EXISTS channels(
                    channel_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                    kind TEXT NOT NULL,
                    connected INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'unknown',
                    connected_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    last_wake_result TEXT NOT NULL DEFAULT '',
                    codex_token_id TEXT
                );
                CREATE INDEX IF NOT EXISTS channels_agent ON channels(agent_id, connected);
                -- Revocable per-chat credentials, separate from the agent's
                -- original primary token. Only hashes are ever persisted.
                CREATE TABLE IF NOT EXISTS agent_chat_tokens (
                    token_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                    token_hash TEXT NOT NULL UNIQUE,
                    chat_url TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    last_used_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS chat_tokens_agent ON agent_chat_tokens(agent_id);
                -- One independently revocable managed Codex credential per agent.
                CREATE TABLE IF NOT EXISTS agent_runtime_state (
                    agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
                    generation INTEGER NOT NULL DEFAULT 0,
                    last_chat_url TEXT,
                    codex_recovery_pending INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS agent_codex_tokens (
                    agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
                    token_id TEXT NOT NULL UNIQUE,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL
                );
                -- Current binding plus retired thread ownership: reset never
                -- deletes the conversation or allows its adoption by another agent.
                CREATE TABLE IF NOT EXISTS agent_codex_threads (
                    thread_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                    cwd TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
                );
                CREATE UNIQUE INDEX IF NOT EXISTS codex_current_thread
                    ON agent_codex_threads(agent_id) WHERE active=1;
                -- Staged migration credentials are NOT accepted by verify().
                -- The source remains authorized until an acknowledged bootstrap
                -- commits the transfer. Aborts never expose a live token to B.
                CREATE TABLE IF NOT EXISTS agent_chat_transfers (
                    transfer_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL UNIQUE REFERENCES agents(agent_id) ON DELETE CASCADE,
                    source_token_id TEXT NOT NULL,
                    source_chat_url TEXT NOT NULL,
                    dest_chat_url TEXT NOT NULL UNIQUE,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS teams (
                    team_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE
                );
                CREATE TABLE IF NOT EXISTS agent_teams (
                    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                    team_id TEXT NOT NULL REFERENCES teams(team_id),
                    PRIMARY KEY (agent_id, team_id)
                );
                CREATE INDEX IF NOT EXISTS team_members ON agent_teams(team_id, agent_id);
                CREATE TABLE IF NOT EXISTS migrations(
                    name TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS agent_contexts(
                    agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
                    context TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_instructions(
                    agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
                    instructions TEXT NOT NULL DEFAULT '',
                    updated_at REAL,
                    revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS notes(
                    note_id TEXT PRIMARY KEY,
                    author_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'draft'
                        CHECK(status IN ('draft','finalized')),
                    created_at REAL NOT NULL,
                    finalized_at REAL
                );
                CREATE INDEX IF NOT EXISTS notes_expiration ON notes(created_at);
                CREATE INDEX IF NOT EXISTS notes_author ON notes(author_id);
                CREATE TABLE IF NOT EXISTS subnotes(
                    subnote_id TEXT PRIMARY KEY,
                    note_id TEXT NOT NULL REFERENCES notes(note_id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS subnotes_parent ON subnotes(note_id);
            """)
            channel_columns = {r["name"] for r in self.db.execute("PRAGMA table_info(channels)")}
            if "codex_token_id" not in channel_columns:
                self.db.execute("ALTER TABLE channels ADD COLUMN codex_token_id TEXT")
            message_columns = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            for column in ("deliver_at", "delay_seconds"):
                if column not in message_columns:
                    self.db.execute(f"ALTER TABLE messages ADD COLUMN {column} REAL")
            self.db.execute("CREATE INDEX IF NOT EXISTS messages_scheduled_due "
                            "ON messages(deliver_at) WHERE status='scheduled'")
            self.db.executescript(JOB_SCHEMA)
            # Pre-timing jobs did not persist their original timeout. NULL
            # plus timeout_known=0 deliberately means unknown, not unlimited.
            job_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(command_jobs)")}
            if "timeout_seconds" not in job_columns:
                self.db.execute("ALTER TABLE command_jobs ADD COLUMN timeout_seconds REAL")
            if "timeout_known" not in job_columns:
                self.db.execute("ALTER TABLE command_jobs ADD COLUMN timeout_known INTEGER NOT NULL DEFAULT 0")
            chat_columns = {row["name"] for row in self.db.execute(
                "PRAGMA table_info(agent_chat_tokens)")}
            if "chat_url" not in chat_columns:
                self.db.execute("ALTER TABLE agent_chat_tokens ADD COLUMN "
                                "chat_url TEXT NOT NULL DEFAULT ''")
            if "last_used_at" not in chat_columns:
                self.db.execute("ALTER TABLE agent_chat_tokens ADD COLUMN "
                                "last_used_at REAL NOT NULL DEFAULT 0")
                self.db.execute("UPDATE agent_chat_tokens SET last_used_at=created_at")
            # Old beta credentials lacked chat ownership; force a safe rebind.
            self.db.execute("DELETE FROM agent_chat_tokens WHERE chat_url=''")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS chat_tokens_agent_unique "
                            "ON agent_chat_tokens(agent_id)")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS chat_tokens_chat_unique "
                            "ON agent_chat_tokens(chat_url)")
            # Preserve pre-upgrade scoped chat bindings, even after lease expiry.
            self.db.execute(
                "INSERT OR IGNORE INTO agent_runtime_state(agent_id,last_chat_url) "
                "SELECT agent_id,chat_url FROM agent_chat_tokens"
            )
            # PRAGMA foreign_keys cannot be enabled inside an open transaction.
            self.db.commit()
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute(
                "INSERT OR IGNORE INTO teams(team_id, name) VALUES ('default', 'default')"
            )
            if self.db.execute(
                "SELECT 1 FROM migrations WHERE name='agent_teams_v1'"
            ).fetchone() is None:
                # Never add default to an already-assigned agent. Orphaned
                # agents can arise if an earlier schema upgrade was interrupted.
                self.db.execute(
                    "INSERT INTO agent_teams(agent_id,team_id) "
                    "SELECT a.agent_id,'default' FROM agents a "
                    "WHERE NOT EXISTS (SELECT 1 FROM agent_teams at "
                    "WHERE at.agent_id=a.agent_id)"
                )
                self.db.execute(
                    "INSERT INTO migrations(name) VALUES('agent_teams_v1')"
                )
            # Upgrade early versions of the instructions table in place.
            instruction_columns = {r["name"] for r in self.db.execute(
                "PRAGMA table_info(agent_instructions)"
            )}
            if "revision" not in instruction_columns:
                self.db.execute(
                    "ALTER TABLE agent_instructions ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
                )
            # Every pre-existing agent starts with empty administrator instructions.
            # This does not modify the separately stored compact summaries.
            self.db.execute(
                "INSERT OR IGNORE INTO agent_instructions(agent_id,instructions,updated_at) "
                "SELECT agent_id,'',NULL FROM agents"
            )
            # Compatible migration for existing agent-network.db files.
            columns = {r["name"] for r in self.db.execute("PRAGMA table_info(agents)")}
            if "dashboard_enabled" not in columns:
                self.db.execute("ALTER TABLE agents ADD COLUMN dashboard_enabled INTEGER NOT NULL DEFAULT 0")
            if "last_dashboard_seen" not in columns:
                self.db.execute("ALTER TABLE agents ADD COLUMN last_dashboard_seen REAL")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS tool_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tool_name TEXT NOT NULL,
                    agent_id TEXT,
                    status TEXT NOT NULL,
                    duration_ms REAL NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            # Existing tool history rows were metadata-only. Keep them and
            # migrate in place; legacy rows have NULL arguments_json.
            columns = {r["name"] for r in self.db.execute("PRAGMA table_info(tool_calls)")}
            if "arguments_json" not in columns:
                self.db.execute("ALTER TABLE tool_calls ADD COLUMN arguments_json TEXT")
            if "arguments_truncated" not in columns:
                self.db.execute(
                    "ALTER TABLE tool_calls ADD COLUMN arguments_truncated INTEGER NOT NULL DEFAULT 0"
                )
        self._init_conversations()
        self._init_todos()
        self._init_tasks()
        self._init_nested_work()
        self._init_quota_recovery()
        init_ui_revisions(self)
        # Enable incremental compaction on new and existing file-backed DBs.
        # Existing databases need a one-time VACUUM to change auto_vacuum mode.
        if path != ":memory:":
            with self.lock:
                if self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                    self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    self.db.execute("VACUUM")

    _team_names = staticmethod(validate_team_names)

    def _set_teams(self, agent_id: str, names: list[str]) -> None:
        """Use inside a locked transaction. Team names are case-insensitive."""
        team_ids = []
        for name in names:
            # SQLite NOCASE handles ASCII only; use Unicode casefold so
            # Russian/Serbian team names also reuse their existing team ID.
            row = next(
                (r for r in self.db.execute("SELECT team_id,name FROM teams")
                 if r["name"].casefold() == name.casefold()), None
            )
            if row is None:
                tid = opaque_id()
                self.db.execute("INSERT INTO teams(team_id,name) VALUES(?,?)", (tid,name))
            else:
                tid = row["team_id"]
            team_ids.append(tid)
        self.db.execute("DELETE FROM agent_teams WHERE agent_id=?", (agent_id,))
        self.db.executemany(
            "INSERT INTO agent_teams(agent_id,team_id) VALUES (?,?)",
            [(agent_id, tid) for tid in team_ids],
        )

    def assign_teams(self, agent_id: str, teams: list[str]) -> dict:
        """Administrator-only entry point. Never expose via agent credentials."""
        names = self._team_names(teams)
        with self.lock, self.db:
            self._agent(agent_id)
            self._set_teams(agent_id, names)
            self._reconcile_group_memberships(agent_id)
            self.db.execute(
                "UPDATE agents SET updated_at=? WHERE agent_id=?", (now(), agent_id)
            )
            return self._public(self._agent(agent_id))

    def team_list(self) -> list[dict]:
        """Team names/IDs for authenticated administrative selectors."""
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT team_id,name FROM teams ORDER BY name COLLATE NOCASE"
            )]

    def _teams(self, agent_id: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT t.team_id,t.name FROM teams t "
            "JOIN agent_teams a ON a.team_id=t.team_id "
            "WHERE a.agent_id=? ORDER BY t.name COLLATE NOCASE", (agent_id,)
        )]

    def _public(self, row: sqlite3.Row, *, present: bool = False,
                viewer_id: str | None = None) -> dict:
        data = public_agent(row, present=present)
        teams = self._teams(row["agent_id"])
        if viewer_id is not None and viewer_id != row["agent_id"]:
            visible = {t["team_id"] for t in self._teams(viewer_id)}
            teams = [t for t in teams if t["team_id"] in visible]
        data["teams"] = teams
        if row["kind"] == "codex":
            data["codex_quota"] = self._quota_public(row["agent_id"])
        return data

    def _shared(self, first: str, second: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM agent_teams a JOIN agent_teams b "
            "ON b.team_id=a.team_id WHERE a.agent_id=? AND b.agent_id=? LIMIT 1",
            (first,second)
        ).fetchone() is not None

    def _check_shared(self, sender: str, recipient: str,
                      *, source: str = "mcp") -> None:
        if self._shared(sender, recipient):
            return
        if source == "dashboard":
            # The Basic-authenticated administrator can already see all agents
            # and their teams. Explain the mismatch; never mutate memberships.
            recipient_agent = self._agent(recipient)
            team_names = [team["name"] for team in self._teams(recipient)]
            if team_names:
                detail = "Команды получателя: " + ", ".join(team_names) + ". "
            else:
                detail = "Получателю ещё не назначена команда. "
            raise ValueError(
                f"Получатель «{recipient_agent['name']}» не найден в командах "
                f"Dashboard-агента. {detail}"
                "Добавьте Dashboard-агента в одну из команд получателя через "
                "инспектор, затем повторите отправку."
            )
        # Ordinary MCP clients must not learn whether an invisible peer exists.
        raise ValueError("Recipient agent not found")

    def maintain_storage(self) -> dict:
        """Return unused SQLite pages to the OS without compacting every sweep."""
        with self.lock:
            free = self.db.execute("PRAGMA freelist_count").fetchone()[0]
            if free:
                self.db.execute(f"PRAGMA incremental_vacuum({min(free, 2048)})")
            # Keep WAL files from retaining a peak-size journal indefinitely.
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return {"free_pages_before": free}

    def prune_messages(self, *, at: float | None = None) -> dict:
        """Delete expired messages. Scheduled TTL starts at planned delivery.

        Immediate messages expire from creation, cancelled schedules from
        cancellation. Acknowledgment never extends retention.
        """
        cutoff = (now() if at is None else at) - MESSAGE_TTL_SECONDS
        with self.lock, self.db:
            removed = self.db.execute(
                "DELETE FROM messages WHERE (status='scheduled' AND deliver_at<=?1) OR (status!='scheduled' AND created_at<=?1)", (cutoff,)
            ).rowcount
            return {"expired_messages": removed}

    def prune_notes(self, *, at: float | None = None) -> dict:
        """Remove notes 48 hours after creation, regardless of draft/finalized."""
        cutoff = (now() if at is None else at) - NOTE_TTL_SECONDS
        with self.lock, self.db:
            removed = self.db.execute(
                "DELETE FROM notes WHERE created_at <= ?", (cutoff,)
            ).rowcount
            return {"expired_notes": removed}

    def delete_agent(self, agent_id: str) -> dict:
        """Delete one identity and its dependent queue/channel records atomically.

        Existing tokens become invalid immediately; the freed name can be reused
        by a fresh registration. Callers authorize this operation separately.
        """
        with self.lock, self.db:
            agent = self._agent(agent_id)
            messages = self.db.execute(
                "DELETE FROM messages WHERE sender_id=? OR recipient_id=?",
                (agent_id, agent_id)
            ).rowcount
            self._remove_agent_rooms(agent_id)
            channels = self.db.execute(
                "DELETE FROM channels WHERE agent_id=?", (agent_id,)
            ).rowcount
            contexts = self.db.execute(
                "DELETE FROM agent_contexts WHERE agent_id=?", (agent_id,)
            ).rowcount
            instructions = self.db.execute(
                "DELETE FROM agent_instructions WHERE agent_id=?", (agent_id,)
            ).rowcount
            # Foreign-key cascade removes this author's notes and subnotes.
            # Count explicitly so the deletion report is useful to the admin.
            notes = self.db.execute(
                "SELECT count(*) FROM notes WHERE author_id=?", (agent_id,)
            ).fetchone()[0]
            self.db.execute("DELETE FROM notes WHERE author_id=?", (agent_id,))
            self.db.execute("DELETE FROM agent_teams WHERE agent_id=?", (agent_id,))
            # Keep aggregate tool telemetry but unlink it from deleted identities.
            self.db.execute("UPDATE tool_calls SET agent_id=NULL WHERE agent_id=?",
                            (agent_id,))
            self.db.execute("DELETE FROM agents WHERE agent_id=?", (agent_id,))
            return {"agent_id": agent_id, "name": agent["name"],
                    "deleted_messages": messages, "deleted_channels": channels,
                    "deleted_context": bool(contexts),
                    "deleted_instructions": bool(instructions),
                    "deleted_notes": notes}

    def prune_chat_tokens(self, *, at: float | None = None) -> int:
        """Expire orphaned leases and abandoned provisional transfers."""
        with self.lock, self.db:
            self._prune_chat_transfers()
            return self.db.execute(
                "DELETE FROM agent_chat_tokens WHERE last_used_at<=?",
                ((at or now()) - CHAT_TOKEN_IDLE_SECONDS,),
            ).rowcount

    def prune_channels(self, *, at: float | None = None) -> int:
        """Discard old disconnected wake-channel sessions (not registered agents)."""
        cutoff = (now() if at is None else at) - MESSAGE_TTL_SECONDS
        with self.lock, self.db:
            return self.db.execute(
                "DELETE FROM channels WHERE connected=0 AND last_seen <= ?",
                (cutoff,)
            ).rowcount

    def dashboard_snapshot(self, *, present_ids: set[str] | None = None,
                           window_seconds: int = 86400) -> dict:
        """Local admin metadata and bounded scheduled previews; never credentials."""
        cutoff = now() - window_seconds
        with self.lock:
            agents = [self._public(r, present=r["agent_id"] in (present_ids or set()))
                      for r in self.db.execute("SELECT * FROM agents ORDER BY name")]
            pending = {
                row["recipient_id"]: row["total"]
                for row in self.db.execute(
                    "SELECT recipient_id, count(*) AS total FROM delivery_messages "
                    "WHERE status='pending' AND created_at>? GROUP BY recipient_id",
                    (cutoff,)
                )
            }
            job_counts = self.dashboard_job_counts()
            todo_lists = {}
            for row in self.db.execute(
                "SELECT t.* FROM agent_tasks a JOIN agent_todos t ON t.task_id=a.task_id "
                "WHERE a.archived_at IS NULL ORDER BY t.agent_id,t.created_at,t.rowid"
            ):
                todo_lists.setdefault(row["agent_id"], []).append(self._todo_item(row))
            for agent in agents:
                agent["pending_messages"] = pending.get(agent["agent_id"], 0)
                agent["job_counts"] = job_counts.get(agent["agent_id"], {"total": 0, "running": 0})
                agent["todos"] = todo_lists.get(agent["agent_id"], [])
                agent.update(self._work_view(agent["agent_id"], agent["todos"]))

            channels = [dict(r) for r in self.db.execute(
                "SELECT c.channel_id, c.agent_id, a.name AS agent_name, c.kind,"
                " c.connected, c.state, c.connected_at, c.last_seen, c.last_wake_result"
                " FROM channels c JOIN agents a ON a.agent_id=c.agent_id"
                " WHERE c.connected=1 ORDER BY c.last_seen DESC"
            )]
            edges = [dict(r) for r in self.db.execute(
                "SELECT sender_id AS source, recipient_id AS target,"
                " count(*) AS recent_count,"
                " sum(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_count,"
                " max(created_at) AS last_message_at "
                "FROM delivery_messages WHERE status IN ('pending','acknowledged') AND created_at>? "
                "GROUP BY sender_id,recipient_id "
                "ORDER BY last_message_at DESC LIMIT 100",
                (cutoff,)
            )]
            recent = self.message_history(page=1)["items"]
            totals = self.db.execute(
                "SELECT count(*) AS all_messages FROM messages WHERE "
                "status IN ('pending','acknowledged','group') AND created_at>?", (cutoff,)
            ).fetchone()
            pending_total = sum(pending.values())
            return {
                "agents": agents, "teams": self.team_list(),
                "channels": channels,
                "edges": edges, "recent": recent,
                "scheduled_messages": self.dashboard_scheduled_messages(),
                "metrics": {
                    "agents_total": len(agents),
                    "agents_online": sum(a["online"] for a in agents),
                    "agents_working": sum(a["task_status"] == "working" for a in agents),
                    "pending_messages": pending_total,
                    "messages_24h": totals["all_messages"] or 0,
                    "messages_total": totals["all_messages"] or 0,
                    "channels_connected": len(channels),
                },
            }

    def agent_hud_snapshot(self, agent_id: str, token: str,
                           *, present_ids: set[str] | None = None) -> dict:
        """A token-scoped view for one agent's extension HUD.

        Never return bodies, other agents' tasks/statuses, global audit,
        or credentials. Does not poll the inbox or acknowledge messages.
        """
        cutoff = now() - MESSAGE_TTL_SECONDS
        with self.lock:
            own = self.verify(agent_id, token)
            result = self._public(own, present=agent_id in (present_ids or set()))
            result["jobs"] = self.jobs_for_owner(agent_id)
            result["todos"] = self._todo_items(agent_id)
            result.update(self._work_view(agent_id, result["todos"]))
            result["pending_messages"] = self.db.execute(
                 "SELECT count(*) FROM eligible_deliveries WHERE recipient_id=? "
                "AND status='pending' AND created_at>?",
                (agent_id, cutoff),
            ).fetchone()[0]
            edge_rows = self.db.execute(
                "SELECT m.sender_id AS source,m.recipient_id AS target,"
                "count(*) AS recent_count,"
                "sum(CASE WHEN m.status='pending' THEN 1 ELSE 0 END) AS pending_count,"
                "max(m.created_at) AS last_message_at "
                "FROM messages m WHERE m.status IN ('pending','acknowledged') AND m.created_at>? AND "
                "(m.sender_id=? OR m.recipient_id=?) "
                "AND EXISTS (SELECT 1 FROM agent_teams src "
                "JOIN agent_teams dst ON src.team_id=dst.team_id "
                "WHERE src.agent_id=m.sender_id AND dst.agent_id=m.recipient_id) "
                "GROUP BY m.sender_id,m.recipient_id "
                "ORDER BY last_message_at DESC LIMIT 101",
                (cutoff, agent_id, agent_id),
            ).fetchall()
            truncated = len(edge_rows) > 100
            edges = [dict(r) for r in edge_rows[:100]]
            peers = {agent_id}
            for edge in edges:
                peers.add(edge["source"])
                peers.add(edge["target"])
            names = [
                {"agent_id":r["agent_id"], "name":r["name"]}
                for r in self.db.execute(
                    "SELECT agent_id,name FROM agents WHERE agent_id IN ("
                    + ",".join("?" for _ in peers) + ")",
                    tuple(peers),
                ) if r["agent_id"] != agent_id and self._shared(agent_id, r["agent_id"])
            ]
            recent = [
                dict(r) for r in self.db.execute(
                    "SELECT m.message_id,m.sender_id,s.name AS sender_name,"
                    "m.recipient_id,r.name AS recipient_name,m.created_at,"
                    "m.acknowledged_at,m.status "
                    "FROM messages m JOIN agents s ON s.agent_id=m.sender_id "
                    "JOIN agents r ON r.agent_id=m.recipient_id "
                    "WHERE m.status IN ('pending','acknowledged') AND m.created_at>? AND "
                    "(m.sender_id=? OR m.recipient_id=?) "
                    "AND EXISTS (SELECT 1 FROM agent_teams src "
                    "JOIN agent_teams dst ON src.team_id=dst.team_id "
                    "WHERE src.agent_id=m.sender_id AND dst.agent_id=m.recipient_id) "
                    "ORDER BY m.created_at DESC,m.rowid DESC LIMIT 10",
                    (cutoff, agent_id, agent_id),
                )
            ]
            channels = [
                dict(r) for r in self.db.execute(
                    "SELECT channel_id,agent_id,kind,connected,state,"
                    "connected_at,last_seen,last_wake_result "
                    "FROM channels WHERE agent_id=? AND connected=1 "
                    "ORDER BY last_seen DESC",
                    (agent_id,),
                )
            ]
            return {
                "agents": [result, *names],
                "channels": channels, "edges": edges, "edgesTruncated": truncated,
                "recent": recent, "server": {"now": now()},
                "group_activity": self._group_hud_activity(agent_id,cutoff),
            }

    @staticmethod
    def _safe_tool_arguments(arguments: dict | None) -> tuple[str | None, int]:
        """Serialize input arguments after masking secret fields, never raw tokens.

        Text values can contain arbitrary private information: access is
        administrator-only and intentionally supports debugging message bodies.
        """
        if arguments is None:
            return None, 0
        scrubbed = redact(arguments)
        # Avoid echoing the same raw credential copied into an ordinary
        # text argument in this call (e.g. send_message(text=agent_token)).
        secrets: set[str] = set()

        def extract_secret_strings(value):
            if isinstance(value, str):
                if len(value) >= 8:
                    secrets.add(value)
            elif isinstance(value, dict):
                for nested in value.values():
                    extract_secret_strings(nested)
            elif isinstance(value, (list, tuple)):
                for nested in value:
                    extract_secret_strings(nested)

        def find_secret_fields(value):
            if isinstance(value, dict):
                for key, nested in value.items():
                    if is_secret_field(key):
                        extract_secret_strings(nested)
                    else:
                        find_secret_fields(nested)
            elif isinstance(value, (list, tuple)):
                for nested in value:
                    find_secret_fields(nested)

        find_secret_fields(arguments)

        def mask_known(value):
            if isinstance(value, str):
                for secret in secrets:
                    value = value.replace(secret, "[REDACTED]")
            elif isinstance(value, dict):
                return {k: mask_known(v) for k, v in value.items()}
            elif isinstance(value, list):
                return [mask_known(v) for v in value]
            return value

        body = json.dumps(mask_known(scrubbed), ensure_ascii=False, default=str)
        if len(body.encode("utf-8")) <= MAX_TOOL_ARGUMENT_BYTES:
            return body, 0
        # Keep valid JSON for the detail endpoint and mark incompleteness.
        # Slice UTF-8 safely without losing the redaction already performed.
        original_bytes = len(body.encode("utf-8"))
        # The preview is itself JSON-encoded; escape-heavy input can expand
        # again. Binary-search a character prefix against the FINAL size.
        lower, upper = 0, len(body)
        while lower < upper:
            length = (lower + upper + 1) // 2
            candidate = json.dumps({
                "_truncated": True,
                "_original_bytes": original_bytes,
                "_preview": body[:length],
            }, ensure_ascii=False)
            if len(candidate.encode("utf-8")) <= MAX_TOOL_ARGUMENT_BYTES:
                lower = length
            else:
                upper = length - 1
        limited = json.dumps({
            "_truncated": True,
            "_original_bytes": original_bytes,
            "_preview": body[:lower],
        }, ensure_ascii=False)
        return limited, 1

    def record_tool_call(self, tool_name: str, status: str,
                         duration_ms: float, agent_id: str = "",
                         arguments: dict | None = None) -> None:
        """Keep 100 bounded MCP call records; input arguments are redacted."""
        safe_args, truncated = self._safe_tool_arguments(arguments)
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO tool_calls(tool_name, agent_id, status, duration_ms, "
                "created_at, arguments_json, arguments_truncated) "
                "VALUES(?,?,?,?,?,?,?)",
                (tool_name[:100], agent_id[:128] or None, status[:30],
                 round(max(0.0, duration_ms), 2), now(), safe_args, truncated)
            )
            self.db.execute(
                "DELETE FROM tool_calls WHERE id NOT IN "
                "(SELECT id FROM tool_calls ORDER BY id DESC LIMIT 100)"
            )

    def tool_call_detail(self, call_id: int) -> dict:
        """Admin-only call details; list endpoints remain metadata-only."""
        with self.lock:
            row = self.db.execute(
                "SELECT t.id,t.tool_name,t.agent_id,a.name AS agent_name,"
                "t.status,t.duration_ms,t.created_at,"
                "t.arguments_json,t.arguments_truncated "
                "FROM tool_calls t LEFT JOIN agents a ON a.agent_id=t.agent_id "
                "WHERE t.id=?", (call_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Tool call not found")
            data = dict(row)
            raw = data.pop("arguments_json")
            data["arguments"] = json.loads(raw) if raw is not None else None
            data["arguments_truncated"] = bool(data["arguments_truncated"])
            return data

    def tool_history(self, page: int = 1, page_size: int = 10) -> dict:
        if not 1 <= page <= 10 or page_size != 10:
            raise ValueError("Tool history supports pages 1..10, 10 rows each")
        with self.lock:
            total = self.db.execute("SELECT count(*) FROM tool_calls").fetchone()[0]
            rows = self.db.execute(
                "SELECT t.id,t.tool_name,t.agent_id,a.name AS agent_name,"
                " t.status,t.duration_ms,t.created_at "
                "FROM tool_calls t LEFT JOIN agents a ON a.agent_id=t.agent_id "
                "ORDER BY t.id DESC LIMIT ? OFFSET ?",
                (page_size, (page - 1) * page_size)
            ).fetchall()
            stats = self.db.execute(
                "SELECT avg(duration_ms) AS avg_ms,max(duration_ms) AS max_ms "
                "FROM tool_calls"
            ).fetchone()
            return {
                "items": [dict(r) for r in rows],
                "page": page, "page_size": page_size, "total": total,
                "pages": max(1, (total + page_size - 1) // page_size),
                "avg_ms": round(stats["avg_ms"] or 0, 2),
                "max_ms": round(stats["max_ms"] or 0, 2),
            }

    def message_history(self, page: int = 1, page_size: int = 10) -> dict:
        if page < 1 or page_size != 10:
            raise ValueError("Message history supports pages >= 1, 10 rows each")
        with self.lock:
            cutoff = now() - MESSAGE_TTL_SECONDS
            total = self.db.execute(
                "SELECT count(*) FROM delivery_messages WHERE status IN ('pending','acknowledged') AND created_at>?",
                (cutoff,)
            ).fetchone()[0]
            rows = self.db.execute(
                "SELECT m.message_id, m.sender_id, s.name AS sender_name,"
                " m.recipient_id, r.name AS recipient_name, m.created_at,"
                " m.acknowledged_at,m.status,m.conversation_id,m.conversation_kind,m.conversation_name "
                "FROM delivery_messages m JOIN agents s ON s.agent_id=m.sender_id "
                "JOIN agents r ON r.agent_id=m.recipient_id "
                "WHERE m.status IN ('pending','acknowledged') AND m.created_at>? "
                "ORDER BY m.created_at DESC,m.rowid DESC,m.recipient_id LIMIT ? OFFSET ?",
                (cutoff, page_size, (page-1)*page_size)
            ).fetchall()
            return {
                "items": [dict(row) for row in rows],
                "page": page, "page_size": page_size, "total": total,
                "pages": max(1, (total + page_size - 1) // page_size),
            }

    def conversations(self, agent_id: str) -> dict:
        """Admin-only list of peers with whom this agent exchanged messages.

        Read-only, restricted to unexpired messages. Does not update presence,
        consume queues or change ACK status. The caller must authorize access.
        """
        cutoff = now() - MESSAGE_TTL_SECONDS
        with self.lock:
            owner = self._agent(agent_id)
            peers = self.db.execute(
                """
                WITH exchanges AS (
                    SELECT CASE WHEN sender_id = ? THEN recipient_id
                                ELSE sender_id END AS peer_id,
                           created_at, status, recipient_id
                    FROM messages
                    WHERE (sender_id = ? OR recipient_id = ?)
                      AND status IN ('pending','acknowledged') AND created_at > ?
                )
                SELECT a.agent_id AS peer_id, a.name AS peer_name,
                       a.kind AS peer_kind,
                       COUNT(*) AS message_count,
                       SUM(CASE WHEN e.status = 'pending'
                                 AND e.recipient_id = ? THEN 1 ELSE 0 END)
                           AS pending_for_agent,
                       MAX(e.created_at) AS last_message_at
                FROM exchanges e
                JOIN agents a ON a.agent_id = e.peer_id
                GROUP BY a.agent_id
                ORDER BY last_message_at DESC, a.name ASC
                """,
                (agent_id, agent_id, agent_id, cutoff, agent_id),
            ).fetchall()
            items=[dict(row) for row in peers]+self._group_peer_rows(agent_id,admin=True)
            items.sort(key=lambda r:(-r["last_message_at"],r["peer_name"]))
            return {"agent_id": agent_id, "agent_name": owner["name"], "items":items}

    def conversation_messages(
        self, agent_id: str, peer_id: str, *,
        before: str = "", limit: int = 30,
    ) -> dict:
        """Cursor-based history for one pair, newest window in ascending order.

        The cursor is the oldest message ID from the previous page. By reading
        the cursor row's (created_at, rowid), pagination remains deterministic
        even when multiple messages share the same timestamp.
        """
        if not 1 <= limit <= 50:
            raise ValueError("Conversation page size must be 1..50")
        cutoff = now() - MESSAGE_TTL_SECONDS
        with self.lock:
            owner = self._agent(agent_id)
            if self.db.execute("SELECT 1 FROM conversations WHERE conversation_id=? AND kind='group'",
                               (peer_id,)).fetchone():
                return self._group_peer_history(agent_id,peer_id,before=before,limit=limit,admin=True)
            peer = self._agent(peer_id)
            pair_args = (agent_id, peer_id, peer_id, agent_id)
            pair_filter = ("((m.sender_id=? AND m.recipient_id=?) OR "
                           "(m.sender_id=? AND m.recipient_id=?))")
            cursor_clause = ""
            args: list = [*pair_args, cutoff]
            if before:
                cursor_row = self.db.execute(
                    "SELECT m.rowid, m.created_at FROM messages m "
                    f"WHERE m.message_id=? AND {pair_filter} AND m.status IN ('pending','acknowledged') AND m.created_at>?",
                    (before, *pair_args, cutoff),
                ).fetchone()
                if cursor_row is None:
                    raise ValueError("Conversation cursor is invalid or expired")
                cursor_clause = (
                    " AND (m.created_at < ? OR "
                    "(m.created_at = ? AND m.rowid < ?))"
                )
                args.extend((cursor_row["created_at"], cursor_row["created_at"],
                             cursor_row["rowid"]))
            args.append(limit + 1)
            rows = self.db.execute(
                """
                SELECT m.message_id, m.sender_id, m.recipient_id,
                       m.body, m.task_id, m.status,
                       m.created_at, m.acknowledged_at,
                       s.name AS sender_name, r.name AS recipient_name
                FROM messages m
                JOIN agents s ON s.agent_id=m.sender_id
                JOIN agents r ON r.agent_id=m.recipient_id
                WHERE """ + pair_filter + " AND m.status IN ('pending','acknowledged') AND m.created_at>?"
                + cursor_clause +
                " ORDER BY m.created_at DESC, m.rowid DESC LIMIT ?",
                args,
            ).fetchall()
            has_more = len(rows) > limit
            page = rows[:limit]
            return {
                "agent_id": agent_id, "agent_name": owner["name"],
                "peer_id": peer_id, "peer_name": peer["name"],
                "items": [dict(row) for row in reversed(page)],
                "has_more": has_more,
                "next_cursor": page[-1]["message_id"] if has_more else None,
            }

    def agent_conversations(self, agent_id: str, token: str) -> dict:
        """Peer list limited to the caller's own conversations, authenticated."""
        with self.lock:
            self.verify(agent_id, token)
            data = self.conversations(agent_id)
            direct = [p for p in data["items"]
                      if p["peer_kind"]!="group" and self._shared(agent_id,p["peer_id"])]
            data["items"] = sorted(direct+self._group_peer_rows(agent_id),
                                   key=lambda p:(-p["last_message_at"],p["peer_name"]))
            return data

    def agent_conversation_messages(
        self, agent_id: str, token: str, peer_id: str,
        *, before: str = "", limit: int = 30,
    ) -> dict:
        """Read ONLY messages exchanged by this authenticated agent and peer.

        An unrelated peer is not enumerable; a cursor cannot escape its pair.
        Reading does not touch presence, consume messages or acknowledge them.
        """
        with self.lock:
            self.verify(agent_id, token)
            if self.db.execute("SELECT 1 FROM conversations WHERE conversation_id=? AND kind='group'",
                               (peer_id,)).fetchone():
                return self._group_peer_history(agent_id,peer_id,before=before,limit=limit)
            if not self._shared(agent_id,peer_id):
                raise ValueError("Conversation not found")
            if not self.db.execute(
                "SELECT 1 FROM messages WHERE status IN ('pending','acknowledged') AND created_at > ? AND "
                "((sender_id=? AND recipient_id=?) OR "
                " (sender_id=? AND recipient_id=?)) LIMIT 1",
                (now() - MESSAGE_TTL_SECONDS,
                 agent_id, peer_id, peer_id, agent_id),
            ).fetchone():
                raise ValueError("Conversation not found")
            return self.conversation_messages(
                agent_id, peer_id, before=before, limit=limit
            )

    def enable_dashboard(self, name: str, agent_id: str = "", token: str = "") -> dict:
        result = self.register(
            name=name, role="Dashboard operator", kind="dashboard",
            purpose="Debugging agent messaging and delivery",
            description="Human-operated dashboard agent", agent_id=agent_id, token=token
        )
        aid = result["agent"]["agent_id"]
        with self.lock, self.db:
            agent = self._agent(aid)
            if agent["kind"] != "dashboard":
                raise ValueError("Agent identity is not a dashboard")
            self._transition_task(aid,agent["current_task"],"idle",False)
            self.db.execute(
                "UPDATE agents SET dashboard_enabled=1,last_dashboard_seen=?,"
                " task_status='idle',updated_at=? WHERE agent_id=?",
                (now(), now(), aid)
            )
            result["agent"] = self._public(self._agent(aid))
        return result

    def dashboard_auth(self, agent_id: str, token: str, *, touch: bool = True) -> dict:
        with self.lock, self.db:
            agent = self.verify(agent_id, token)
            if agent["kind"] != "dashboard":
                raise PermissionError("Dashboard agent credentials required")
            if not agent["dashboard_enabled"]:
                raise PermissionError("Dashboard agent is switched off")
            if touch:
                self.db.execute(
                    "UPDATE agents SET last_dashboard_seen=? WHERE agent_id=?",
                    (now(), agent_id)
                )
            return self._public(self._agent(agent_id))

    def disable_dashboard(self, agent_id: str, token: str) -> dict:
        self.dashboard_auth(agent_id, token, touch=False)
        with self.lock, self.db:
            self._transition_task(agent_id,self._agent(agent_id)["current_task"],"idle",False)
            self.db.execute(
                "UPDATE agents SET dashboard_enabled=0,task_status='idle',"
                " updated_at=? WHERE agent_id=?",
                (now(), agent_id)
            )
            return self._public(self._agent(agent_id))

    def _activity(self, agent_id: str, token: AgentCredential, polled: bool,
                  source: str) -> None:
        if source == "dashboard":
            self.dashboard_auth(agent_id, token)
        else:
            self.touch_mcp(agent_id, token, polled=polled)

    def close(self):
        with self.lock:
            self.db.close()

    def _agent(self, agent_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown agent_id")
        return row

    def verify(self, agent_id: str, token: AgentCredential) -> sqlite3.Row:
        with self.lock:
            row = self._agent(agent_id)
            if isinstance(token, LocalAgentAccess):
                if token.agent_id != agent_id:
                    raise InvalidAgentToken("Invalid agent identity")
                return row
            if not token:
                raise InvalidAgentToken("Invalid agent token")
            hashed = digest(token)
            if not secrets.compare_digest(row["token_hash"], hashed):
                if row["kind"] == "codex" and self.db.execute(
                    "SELECT 1 FROM agent_codex_tokens WHERE agent_id=? AND token_hash=?",
                    (agent_id, hashed),
                ).fetchone():
                    return row
                if row["kind"] != "chatgpt":
                    raise InvalidAgentToken("Invalid agent token")
                scoped = self.db.execute(
                    "SELECT token_id FROM agent_chat_tokens WHERE "
                    "agent_id=? AND token_hash=? AND last_used_at>?",
                    (agent_id, hashed, now() - CHAT_TOKEN_IDLE_SECONDS),
                ).fetchone()
                if scoped is None:
                    raise InvalidAgentToken("Invalid agent token")
                with self.db:
                    self.db.execute(
                        "UPDATE agent_chat_tokens SET last_used_at=? WHERE token_id=?",
                        (now(), scoped["token_id"]),
                    )
            return row

    def issue_chat_token(self, agent_id: str, chat_url: str,
                         *, replace_existing: bool = False) -> dict:
        """Issue one revocable credential; explicit reclaim rotates the old."""
        with self.lock, self.db:
            agent = self._agent(agent_id)
            if agent["kind"] != "chatgpt":
                raise ValueError("Only ChatGPT agents can be bound to ChatGPT")
            self.db.execute(
                "DELETE FROM agent_chat_tokens WHERE last_used_at<=?",
                (now() - CHAT_TOKEN_IDLE_SECONDS,),
            )
            self._prune_chat_transfers()
            if self.db.execute(
                "SELECT 1 FROM agent_chat_transfers "
                "WHERE agent_id=? OR dest_chat_url=?",
                (agent_id, chat_url),
            ).fetchone():
                raise ValueError("Agent or chat has an in-progress transfer")
            self._check_dormant_chat_owner(agent_id, chat_url)
            foreign = self.db.execute(
                "SELECT agent_id FROM agent_chat_tokens WHERE chat_url=?",
                (chat_url,),
            ).fetchone()
            if foreign and foreign["agent_id"] != agent_id:
                raise ValueError("Chat is bound to another agent")
            current = self.db.execute(
                "SELECT token_id FROM agent_chat_tokens WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
            if current and not replace_existing:
                raise ValueError("Agent or chat already has an active binding")
            if current:
                self.db.execute(
                    "DELETE FROM agent_chat_tokens WHERE token_id=?",
                    (current["token_id"],),
                )
            secret = secrets.token_urlsafe(32)
            token_id = opaque_id()
            stamp = now()
            self.db.execute(
                "INSERT INTO agent_chat_tokens"
                "(token_id,agent_id,token_hash,chat_url,created_at,last_used_at) "
                "VALUES(?,?,?,?,?,?)",
                (token_id, agent_id, digest(secret), chat_url, stamp, stamp),
            )
            self._remember_chat_url(agent_id, chat_url)
            agent_public = self._public(agent)
            return {"agent_id":agent_id, "token_id":token_id,
                    "token":secret, "runtime":self.runtime_snapshot(agent_id),
                    "agent":{key: agent_public[key] for key in (
                        "agent_id", "name", "kind", "role",
                        "purpose", "description", "teams")}}

    def _prune_chat_transfers(self) -> None:
        self.db.execute(
            "DELETE FROM agent_chat_transfers WHERE created_at<=?",
            (now() - 10 * 60,),
        )

    def prepare_chat_transfer(self, agent_id: str, source_token_id: str,
                              old_chat_url: str, new_chat_url: str,
                              *, legacy_primary_token: str = "",
                              admin_recovery: bool = False,
                              expected_source_token_id: str | None = None,
                              expected_source_chat_url: str | None = None) -> dict:
        """Reserve the destination and return an INACTIVE bearer for bootstrap."""
        if old_chat_url == new_chat_url:
            raise ValueError("Source and destination must be different")
        with self.lock, self.db:
            self._prune_chat_transfers()
            if self._agent(agent_id)["kind"] != "chatgpt":
                raise ValueError("Only ChatGPT agents can be transferred")
            self._check_dormant_chat_owner(agent_id, new_chat_url)
            if admin_recovery:
                # A stale browser credential is not an authorization failure
                # for an authenticated admin. The CURRENT server lease is
                # authoritative; preserve it until commit, then rotate it.
                if legacy_primary_token or source_token_id:
                    raise ValueError("Invalid administrator recovery source")
                agent = self._agent(agent_id)
                if agent["kind"] != "chatgpt":
                    raise ValueError("Only ChatGPT agents can be transferred")
                current = self.db.execute(
                    "SELECT token_id,chat_url FROM agent_chat_tokens WHERE agent_id=?",
                    (agent_id,),
                ).fetchone()
                # Only migrate the EXACT lease shown in the popup preview.
                # Never silently take over chat C after confirming chat A.
                current_id = current["token_id"] if current else None
                current_url = current["chat_url"] if current else None
                if (expected_source_token_id != current_id or
                        expected_source_chat_url != current_url):
                    raise ValueError("Server chat binding changed; repeat migration preview")
                if current is not None:
                    source_token_id = current_id
                    old_chat_url = current_url
                else:
                    # A stale scoped ChatGPT credential must never rotate the
                    # agent's unrelated PRIMARY token. Bind B while preserving
                    # the PRIMARY hash, and CAS that hash on commit.
                    source_token_id = "recovery-empty:" + agent["token_hash"]
            elif legacy_primary_token:
                # v0.7 and earlier injected the identity's permanent primary
                # bearer into ChatGPT. Never copy it to another chat. Reserve
                # a fresh INACTIVE scoped destination bearer, then atomically
                # rotate that old primary only when the bootstrap succeeds.
                agent = self._agent(agent_id)
                if agent["kind"] != "chatgpt" or source_token_id:
                    raise ValueError("Invalid legacy transfer source")
                hashed = digest(legacy_primary_token)
                if not secrets.compare_digest(agent["token_hash"], hashed):
                    raise ValueError("Legacy primary credential changed")
                if self.db.execute(
                    "SELECT 1 FROM agent_chat_tokens WHERE agent_id=?",
                    (agent_id,),
                ).fetchone():
                    raise ValueError("Agent already has a scoped chat binding")
                source_token_id = "primary:" + hashed
            else:
                source = self.db.execute(
                    "SELECT token_id FROM agent_chat_tokens "
                    "WHERE agent_id=? AND token_id=? AND chat_url=?",
                    (agent_id, source_token_id, old_chat_url),
                ).fetchone()
                if source is None:
                    raise ValueError("Source binding not found or token changed")
            if self.db.execute(
                "SELECT 1 FROM agent_chat_transfers "
                "WHERE source_chat_url=? AND agent_id<>?",
                (old_chat_url, agent_id),
            ).fetchone():
                raise ValueError("Source chat already has an in-progress transfer")
            if self.db.execute(
                "SELECT 1 FROM agent_chat_tokens WHERE chat_url=?",
                (new_chat_url,),
            ).fetchone():
                raise ValueError("Destination chat already bound")
            if self.db.execute(
                "SELECT 1 FROM agent_chat_transfers "
                "WHERE agent_id=? OR dest_chat_url=?",
                (agent_id, new_chat_url),
            ).fetchone():
                raise ValueError("Agent or destination has an in-progress transfer")
            transfer_id = opaque_id()
            pending_token = secrets.token_urlsafe(32)
            self.db.execute(
                "INSERT INTO agent_chat_transfers "
                "(transfer_id,agent_id,source_token_id,source_chat_url,"
                "dest_chat_url,token_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                (transfer_id, agent_id, source_token_id, old_chat_url,
                 new_chat_url, digest(pending_token), now()),
            )
            return {"agent_id":agent_id, "transfer_id":transfer_id,
                    "token_id":transfer_id, "token":pending_token,
                    "chat_url":new_chat_url, "status":"prepared",
                    "admin_recovery":admin_recovery}

    def commit_chat_transfer(self, agent_id: str, transfer_id: str) -> dict:
        """Atomically activate B's bearer and invalidate A's bearer."""
        with self.lock, self.db:
            self._prune_chat_transfers()
            pending = self.db.execute(
                "SELECT * FROM agent_chat_transfers "
                "WHERE agent_id=? AND transfer_id=?",
                (agent_id, transfer_id),
            ).fetchone()
            if pending is None:
                raise ValueError("Chat transfer missing or expired")
            if self._agent(agent_id)["kind"] != "chatgpt":
                raise ValueError("Source runtime changed during transfer")
            self._check_dormant_chat_owner(agent_id, pending["dest_chat_url"])
            legacy = pending["source_token_id"].startswith("primary:")
            empty_recovery = pending["source_token_id"].startswith("recovery-empty:")
            if legacy or empty_recovery:
                agent = self._agent(agent_id)
                # Check the *exact* primary used when the transfer was
                # prepared: an admin rotation invalidates the staged token.
                if not secrets.compare_digest(
                    agent["token_hash"],
                    pending["source_token_id"][8:] if legacy
                    else pending["source_token_id"][15:]
                ):
                    raise ValueError("Primary credential changed during transfer")
                if self.db.execute(
                    "SELECT 1 FROM agent_chat_tokens WHERE agent_id=?",
                    (agent_id,),
                ).fetchone():
                    raise ValueError("Agent acquired a new scoped binding")
            else:
                current = self.db.execute(
                    "SELECT 1 FROM agent_chat_tokens "
                    "WHERE agent_id=? AND token_id=? AND chat_url=?",
                    (agent_id, pending["source_token_id"], pending["source_chat_url"]),
                ).fetchone()
                if current is None:
                    raise ValueError("Source binding changed during transfer")
            if self.db.execute(
                "SELECT 1 FROM agent_chat_tokens WHERE chat_url=?",
                (pending["dest_chat_url"],),
            ).fetchone():
                raise ValueError("Destination chat already bound")
            if legacy or empty_recovery:
                # Rotate permanent primary only if this transfer originated
                # from an authenticated legacy PRIMARY bearer in chat A.
                # Expired SCOPED recovery must leave the global primary valid.
                if legacy:
                    self.db.execute(
                        "UPDATE agents SET token_hash=?,updated_at=? WHERE agent_id=?",
                        (digest(secrets.token_urlsafe(32)), now(), agent_id),
                    )
                stamp = now()
                self.db.execute(
                    "INSERT INTO agent_chat_tokens "
                    "(token_id,agent_id,token_hash,chat_url,created_at,last_used_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (transfer_id, agent_id, pending["token_hash"],
                     pending["dest_chat_url"], stamp, stamp),
                )
            else:
                self.db.execute(
                    "UPDATE agent_chat_tokens "
                    "SET token_id=?,token_hash=?,chat_url=?,created_at=?,last_used_at=? "
                    "WHERE agent_id=? AND token_id=?",
                    (transfer_id, pending["token_hash"], pending["dest_chat_url"],
                     now(), now(), agent_id, pending["source_token_id"]),
                )
            self.db.execute(
                "DELETE FROM agent_chat_transfers WHERE transfer_id=?",
                (transfer_id,),
            )
            self._remember_chat_url(agent_id, pending["dest_chat_url"])
            return {"agent_id":agent_id, "token_id":transfer_id,
                    "chat_url":pending["dest_chat_url"], "status":"committed"}

    def chat_binding(self, agent_id: str) -> dict:
        """Read authoritative lease metadata without disclosing credentials."""
        with self.lock:
            self._agent(agent_id)
            row = self.db.execute(
                "SELECT token_id,chat_url FROM agent_chat_tokens WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
            return {"agent_id":agent_id, "token_id":row["token_id"] if row else None,
                    "chat_url":row["chat_url"] if row else None}

    def abort_chat_transfer(self, agent_id: str, transfer_id: str) -> bool:
        """Discard an inactive transfer credential, preserving A's bearer."""
        with self.lock, self.db:
            return bool(self.db.execute(
                "DELETE FROM agent_chat_transfers "
                "WHERE agent_id=? AND transfer_id=?",
                (agent_id, transfer_id),
            ).rowcount)

    def revoke_chat_token(self, agent_id: str, token_id: str) -> bool:
        """Revoke this chat credential and any transfer staged from it."""
        with self.lock, self.db:
            revoked = bool(self.db.execute(
                "DELETE FROM agent_chat_tokens WHERE agent_id=? AND token_id=?",
                (agent_id, token_id),
            ).rowcount)
            if revoked:
                self.db.execute(
                    "DELETE FROM agent_chat_transfers "
                    "WHERE agent_id=? AND source_token_id=?",
                    (agent_id, token_id),
                )
            return revoked

    def codex_binding(self, agent_id):
        with self.lock:
            row = self.db.execute(
                "SELECT thread_id,cwd FROM agent_codex_threads WHERE agent_id=? AND active=1",
                (agent_id,),
            ).fetchone()
            return dict(row) if row else None

    def codex_agents(self, *, include_chatgpt=False):
        """Administrator's picker; no credentials or historical thread contents."""
        with self.lock:
            return [{**agent, "binding": self.codex_binding(agent["agent_id"]),
                     "runtime": self.runtime_snapshot(agent["agent_id"]),
                     "connected": bool(self.db.execute(
                         "SELECT 1 FROM channels WHERE agent_id=? AND kind='codex' AND connected=1",
                         (agent["agent_id"],),
                     ).fetchone())}
                    for agent in self.agents()
                    if agent["kind"] == "codex" or
                    (include_chatgpt and agent["kind"] == "chatgpt")]

    def bind_codex_thread(self, agent_id, token_id, thread_id, cwd):
        if not isinstance(cwd, str) or not 1 <= len(cwd) <= 4096 or not Path(cwd).is_absolute():
            raise ValueError("Expected absolute working directory")
        try:
            if str(uuid.UUID(thread_id)) != thread_id:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid Codex thread ID") from None
        with self.lock, self.db:
            if not self.db.execute(
                "SELECT 1 FROM agent_codex_tokens WHERE agent_id=? AND token_id=?",
                (agent_id, token_id),
            ).fetchone():
                raise InvalidAgentToken("Managed runtime credential was replaced")
            current = self.codex_binding(agent_id)
            if current and current["thread_id"] != thread_id:
                raise ValueError("Agent already bound to a different thread")
            owner = self.db.execute(
                "SELECT agent_id FROM agent_codex_threads WHERE thread_id=?", (thread_id,)
            ).fetchone()
            if owner and owner["agent_id"] != agent_id:
                raise ValueError("Thread belongs to another agent")
            self.db.execute(
                "INSERT INTO agent_codex_threads(thread_id,agent_id,cwd,active) VALUES(?,?,?,1) "
                "ON CONFLICT(thread_id) DO UPDATE SET cwd=excluded.cwd,active=1",
                (thread_id, agent_id, cwd),
            )
            return self.codex_binding(agent_id)

    def switch_codex_binding(self, agent_id, token_id, expected_generation,
                             expected_thread_id, thread_id, cwd):
        """Commit a fresh durable root; preserve the retired thread and agent data."""
        if type(expected_generation) is not int or expected_generation < 0:
            raise ValueError("Invalid runtime generation")
        if not isinstance(cwd, str) or not 1 <= len(cwd) <= 4096 or not Path(cwd).is_absolute():
            raise ValueError("Expected absolute working directory")
        try:
            if any(str(uuid.UUID(tid)) != tid for tid in (expected_thread_id, thread_id)):
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid Codex thread ID") from None
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.runtime_snapshot(agent_id)
            if current["kind"] != "codex" or current["codex_lease_id"] != token_id:
                raise InvalidAgentToken("Managed runtime credential was replaced")
            if (current["generation"] != expected_generation or
                    not current["binding"] or current["binding"]["thread_id"] != expected_thread_id):
                raise ValueError("Codex root changed; relaunch the selected agent")
            # This operation is for a freshly created root only. Never adopt
            # another agent's thread or reactivate any retired transcript.
            if self.db.execute("SELECT 1 FROM agent_codex_threads WHERE thread_id=?", (thread_id,)).fetchone():
                raise ValueError("Destination thread is already reserved")
            self.db.execute("UPDATE agent_codex_threads SET active=0 WHERE thread_id=?", (expected_thread_id,))
            self.db.execute(
                "INSERT INTO agent_codex_threads(thread_id,agent_id,cwd,active) VALUES(?,?,?,1)",
                (thread_id, agent_id, cwd),
            )
            self.db.execute(
                "INSERT INTO agent_runtime_state(agent_id,generation,codex_recovery_pending) VALUES(?,?,1) "
                "ON CONFLICT(agent_id) DO UPDATE SET generation=excluded.generation,codex_recovery_pending=1",
                (agent_id, expected_generation + 1),
            )
            return self.runtime_snapshot(agent_id)

    def reset_codex_binding(self, agent_id, expected_thread_id, *, token_id=None):
        """Compare-and-reset; only stopped runtimes or their startup cleanup."""
        with self.lock, self.db:
            if self._agent(agent_id)["kind"] != "codex":
                raise ValueError("Not a Codex agent")
            current = self.codex_binding(agent_id)
            if not current or current["thread_id"] != expected_thread_id:
                return False
            if self.db.execute(
                "SELECT 1 FROM channels WHERE agent_id=? AND kind='codex' AND connected=1",
                (agent_id,),
            ).fetchone():
                raise ValueError("Stop the Codex runtime before resetting its thread")
            if token_id is not None:
                if not self.db.execute(
                    "SELECT 1 FROM agent_codex_tokens WHERE agent_id=? AND token_id=?",
                    (agent_id, token_id),
                ).fetchone():
                    return False
            else:
                # Prevent a delayed startup from restoring a reset binding.
                self._disconnect_managed_codex_channels(agent_id)
                self.db.execute("DELETE FROM agent_codex_tokens WHERE agent_id=?", (agent_id,))
            self.db.execute("UPDATE agent_codex_threads SET active=0 WHERE thread_id=?",
                            (expected_thread_id,))
            return True

    def _disconnect_managed_codex_channels(self, agent_id, token_id=None):
        # Invoked inside the credential mutation transaction. A revoked
        # connection is immediately ineligible for new wake claims, even
        # before its next authenticated heartbeat closes the socket.
        self.db.execute(
            "UPDATE channels SET connected=0 WHERE agent_id=? AND codex_token_id IS NOT NULL "
            "AND (? IS NULL OR codex_token_id=?)", (agent_id, token_id, token_id),
        )

    def issue_codex_token(self, agent_id: str, *, expected_generation=None) -> dict:
        """Admin-issued runtime credential; never rotate the primary token."""
        with self.lock, self.db:
            row = self._agent(agent_id)
            if row["kind"] != "codex":
                raise ValueError("Only Codex agents can receive a managed credential")
            if expected_generation is not None and self.runtime_snapshot(agent_id)["generation"] != expected_generation:
                raise ValueError("Runtime changed; select the agent again")
            self._disconnect_managed_codex_channels(agent_id)
            token_id, secret = opaque_id(), secrets.token_urlsafe(32)
            self.db.execute(
                "INSERT INTO agent_codex_tokens(agent_id,token_id,token_hash,created_at) "
                "VALUES(?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                "token_id=excluded.token_id,token_hash=excluded.token_hash,created_at=excluded.created_at",
                (agent_id, token_id, digest(secret), now()),
            )
            return {"agent_id": agent_id, "token_id": token_id, "token": secret,
                    "binding": self.codex_binding(agent_id)}

    def revoke_codex_token(self, agent_id: str, token_id: str) -> bool:
        """A delayed cleanup cannot revoke a replacement runtime credential."""
        with self.lock, self.db:
            removed = bool(self.db.execute(
                "DELETE FROM agent_codex_tokens WHERE agent_id=? AND token_id=?",
                (agent_id, token_id),
            ).rowcount)
            if removed:
                self._disconnect_managed_codex_channels(agent_id, token_id)
            return removed

    def rotate_agent_token(self, agent_id: str) -> dict:
        """Explicit admin action; old credentials immediately stop working.

        Plaintext token is returned exactly once, never persisted or exposed
        through normal dashboard snapshots.
        """
        with self.lock, self.db:
            row = self._agent(agent_id)
            secret = secrets.token_urlsafe(32)
            self.db.execute(
                "UPDATE agents SET token_hash=?, updated_at=? WHERE agent_id=?",
                (digest(secret), now(), agent_id),
            )
            # Security rotation also invalidates all pending destination
            # credentials; neither a delayed commit nor a stale bootstrap
            # may regain agent access using a pre-rotation token.
            self.db.execute("DELETE FROM agent_chat_transfers WHERE agent_id=?", (agent_id,))
            self.db.execute("DELETE FROM agent_chat_tokens WHERE agent_id=?", (agent_id,))
            self._disconnect_managed_codex_channels(agent_id)
            self.db.execute("DELETE FROM agent_codex_tokens WHERE agent_id=?", (agent_id,))
            return {"agent_id": agent_id, "name": row["name"],
                    "kind": row["kind"], "token": secret}

    def register(self, name: str, role: str, kind: str, purpose: str = "",
                 description: str = "", agent_id: str = "", token: str = "",
                 *, teams: list[str] | None = None, instructions: str = "") -> dict:
        """Trusted internal registration. HTTP/MCP callers must authenticate first.

        Team assignment on creation is atomic; reconnect never changes teams.
        """
        names = self._team_names(teams)
        name = validate_agent_name(name)
        role = role.strip()
        kind = kind.strip().lower()
        if not role or len(role) > MAX_ROLE_LENGTH or kind not in ("chatgpt", "codex", "claude", "dashboard", "telegram", "other"):
            raise ValueError("Invalid role or kind")
        if len(purpose) > MAX_PURPOSE_LENGTH or len(description) > 2000:
            raise ValueError("Profile field too long")
        self._validate_instructions(instructions)
        with self.lock, self.db:
            existing = self.db.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            if existing:
                if teams is not None:
                    raise ValueError("Team assignment is not allowed on reconnect")
                if instructions:
                    raise ValueError("Instructions cannot be changed on reconnect")
                if not agent_id or existing["agent_id"] != agent_id:
                    raise ValueError("Agent name already registered; use its id and token to reconnect")
                self.verify(agent_id, token)
                self.db.execute(
                    "UPDATE agents SET last_mcp_activity=? WHERE agent_id=?",
                    (now(), agent_id),
                )
                return {"agent": self._public(self._agent(agent_id)), "token": token, "created": False}
            if agent_id:
                raise ValueError("Unknown agent identity; omit id to create a new agent")
            agent_id = opaque_id()
            secret = secrets.token_urlsafe(32)
            stamp = now()
            self.db.execute(
                "INSERT INTO agents(agent_id,name,kind,role,purpose,description,token_hash,created_at,updated_at,last_mcp_activity) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (agent_id, name, kind, role, purpose, description, digest(secret), stamp, stamp, stamp)
            )
            self._set_teams(agent_id, names)
            self.db.execute(
                "INSERT INTO agent_instructions(agent_id,instructions,updated_at) "
                "VALUES(?,?,?)",
                (agent_id, instructions, stamp if instructions else None),
            )
            return {"agent": self._public(self._agent(agent_id)), "token": secret, "created": True}

    def ensure_telegram_agent(self, name: str) -> dict:
        """Internal provisioning by the configured human-operated adapter.

        Reuse the same identity and teams across restarts. Never claim an
        existing non-Telegram identity or return an agent credential.
        """
        with self.lock:
            existing = self.db.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            if existing is not None:
                if existing["kind"] != "telegram":
                    raise ValueError("Telegram agent name is already used by another kind")
                return self._public(existing)
            return self.register(
                name, "Human operator", "telegram",
                purpose="Human-operated Telegram messaging interface",
                teams=["default"],
            )["agent"]

    def update_profile(self, agent_id: str, token: str, *, role: str = "",
                       purpose: str = "", description: str = "") -> dict:
        if not role.strip() or len(role) > MAX_ROLE_LENGTH or len(purpose) > MAX_PURPOSE_LENGTH or len(description) > 2000:
            raise ValueError("Invalid profile")
        with self.lock, self.db:
            self.verify(agent_id, token)
            self.db.execute(
                "UPDATE agents SET role=?, purpose=?, description=?, updated_at=? WHERE agent_id=?",
                (role.strip(), purpose, description, now(), agent_id))
            return self._public(self._agent(agent_id))

    def touch_mcp(self, agent_id: str, token: AgentCredential, *, polled: bool = False) -> None:
        with self.lock, self.db:
            self.verify(agent_id, token)
            stamp = now()
            if polled:
                self.db.execute(
                    "UPDATE agents SET last_mcp_activity=?, last_poll_at=? WHERE agent_id=?",
                    (stamp, stamp, agent_id))
            else:
                self.db.execute("UPDATE agents SET last_mcp_activity=? WHERE agent_id=?",
                                (stamp, agent_id))

    def agents(self, *, present_ids: set[str] | None = None,
               requester_id: str | None = None) -> list[dict]:
        with self.lock:
            if requester_id is not None:
                rows = self.db.execute(
                    "SELECT DISTINCT a.* FROM agents a "
                    "JOIN agent_teams member ON member.agent_id=a.agent_id "
                    "JOIN agent_teams mine ON mine.team_id=member.team_id "
                    "WHERE mine.agent_id=? ORDER BY a.name", (requester_id,)
                ).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM agents ORDER BY name").fetchall()
            return [self._public(r, present=r["agent_id"] in (present_ids or set()),
                                 viewer_id=requester_id)
                    for r in rows]

    def resolve(self, name_or_id: str) -> sqlite3.Row:
        with self.lock:
            # UUID addressing takes precedence over agent names. A malicious
            # or accidental name equal to another agent's ID cannot redirect
            # messages intended for that identity.
            row = self.db.execute(
                "SELECT * FROM agents WHERE agent_id=?", (name_or_id,)
            ).fetchone()
            if row is None:
                row = self.db.execute(
                    "SELECT * FROM agents WHERE name=?", (name_or_id,)
                ).fetchone()
            if row is None:
                raise ValueError("Recipient agent not found")
            return row

    @staticmethod
    def _schedule_spec(delay_seconds, deliver_at):
        if delay_seconds is not None and deliver_at is not None:
            raise ValueError("Specify delay_seconds or deliver_at, not both")
        if delay_seconds is not None:
            if not math.isfinite(delay_seconds) or not 0 < delay_seconds <= MAX_SCHEDULE_DELAY:
                raise ValueError("delay_seconds must be positive and at most 30 days")
            return float(delay_seconds), None
        if deliver_at is not None:
            try:
                date = datetime.fromisoformat(deliver_at)
                if date.tzinfo is None or date.utcoffset() is None:
                    raise ValueError()
                stamp = date.timestamp()
                if not math.isfinite(stamp):
                    raise ValueError()
                return None, stamp
            except (ValueError, OverflowError, OSError, TypeError):
                raise ValueError("deliver_at must be an ISO 8601 datetime with timezone") from None
        return None, None

    def promote_scheduled(self, *, at=None):
        """Atomically activate due rows. No message copies, no agent activity."""
        stamp = now() if at is None else at
        with self.lock, self.db:
            rows=self.db.execute(
                "UPDATE messages SET status='pending',created_at=deliver_at "
                "WHERE status='scheduled' AND deliver_at<=? AND deliver_at>? "
                "RETURNING message_id,deliver_at,rowid",
                (stamp,stamp-MESSAGE_TTL_SECONDS)).fetchall()
            for row in sorted(rows,key=lambda r:(r["deliver_at"],r["rowid"])):
                self._attach_direct_message(row["message_id"])
            return len(rows)

    def _send_result(self, row, duplicate):
        result = {"message_id": row["message_id"], "duplicate": duplicate}
        if row["deliver_at"] is not None:
            result.update(status=row["status"], deliver_at=row["deliver_at"])
        quota = self._quota_public(row["recipient_id"])
        if quota and quota["status"] in ("rate_limited", "blocked"):
            result["recipient_codex_quota"] = {key: quota[key] for key in ("status", "reset_at", "fresh")}
        return result

    def send(self, sender_id: str, token: AgentCredential, to: str, body: str,
             task_id: str = "", client_message_id: str = "",
             source: str = "mcp", *, delay_seconds=None, deliver_at=None) -> dict:
        with self.lock:
            self._activity(sender_id, token, polled=False, source=source)
            body = body.strip()
            if not body or len(body) > 16000 or len(task_id) > 128 or len(client_message_id) > 128:
                raise ValueError("Invalid message length or identifier")
            delay, absolute = self._schedule_spec(delay_seconds, deliver_at)
            self.promote_scheduled()
            with self.db:
                stamp = now()
                self.db.execute(
                    "DELETE FROM messages WHERE (status='scheduled' AND deliver_at<=?1) OR (status!='scheduled' AND created_at<=?1)",
                    (stamp - MESSAGE_TTL_SECONDS,))
                recipient = self.resolve(to)
                if client_message_id:
                    existing = self.db.execute(
                        "SELECT * FROM messages WHERE sender_id=? AND client_message_id=?",
                        (sender_id, client_message_id)).fetchone()
                    if existing:
                        # Relative-delay retries keep the original absolute deadline.
                        same_schedule = (existing["delay_seconds"] == delay and
                            (delay is not None or existing["deliver_at"] == absolute))
                        if (existing["status"] == "group" or
                            existing["recipient_id"] != recipient["agent_id"] or
                            existing["body"] != body or existing["task_id"] != task_id or
                            not same_schedule):
                            raise ValueError("Idempotency key reused with different message")
                        self._check_shared(sender_id, recipient["agent_id"], source=source)
                        return self._send_result(existing, True)
                self._check_shared(sender_id, recipient["agent_id"], source=source)
                due = stamp + delay if delay is not None else absolute
                if due is not None:
                    if not stamp < due <= stamp + MAX_SCHEDULE_DELAY:
                        raise ValueError("Delivery must be in the future, at most 30 days away")
                    count = self.db.execute(
                        "SELECT count(*) FROM messages WHERE sender_id=? AND status='scheduled'",
                        (sender_id,)).fetchone()[0]
                    if count >= MAX_SCHEDULED_PER_SENDER:
                        raise ValueError("At most 100 scheduled messages per sender")
                message_id = opaque_id()
                self.db.execute(
                    "INSERT INTO messages(message_id,sender_id,recipient_id,body,task_id,client_message_id,"
                    "created_at,status,deliver_at,delay_seconds) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (message_id, sender_id, recipient["agent_id"], body, task_id,
                     client_message_id or None, stamp, "scheduled" if due is not None else "pending",
                     due, delay))
                self._attach_direct_message(message_id)
                return self._send_result(self.db.execute(
                    "SELECT * FROM messages WHERE message_id=?", (message_id,)).fetchone(), False)

    def list_scheduled_messages(self, agent_id, token):
        self._activity(agent_id, token, polled=False, source="mcp")
        with self.lock:
            rows = self.db.execute(
                "SELECT message_id,recipient_id,body,task_id,created_at,deliver_at "
                "FROM messages WHERE sender_id=? AND status='scheduled' AND deliver_at>? "
                "ORDER BY deliver_at,message_id", (agent_id, now())).fetchall()
            return [dict(r) for r in rows]

    def cancel_scheduled_message(self, message_id, *, agent_id=None, token=None):
        """Sender or authenticated admin only; due messages cannot be recalled."""
        if agent_id is not None:
            self._activity(agent_id, token, polled=False, source="mcp")
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM messages WHERE message_id=?",(message_id,)).fetchone()
            if row is None or (agent_id is not None and row["sender_id"] != agent_id):
                raise ValueError("Scheduled message not found")
            if row["status"] == "cancelled":
                return {"message_id":message_id,"status":"cancelled"}
            stamp = now()
            if row["status"] != "scheduled" or row["deliver_at"] <= stamp:
                raise ValueError("Message is no longer scheduled")
            self.db.execute("UPDATE messages SET status='cancelled',created_at=? WHERE message_id=?",
                            (stamp,message_id))
            return {"message_id":message_id,"status":"cancelled"}

    def dashboard_scheduled_messages(self):
        with self.lock:
            stamp = now()
            rows = self.db.execute(
                "SELECT m.message_id,s.name AS sender_name,r.name AS recipient_name,"
                "m.deliver_at,substr(m.body,1,240) AS preview "
                "FROM messages m JOIN agents s ON s.agent_id=m.sender_id "
                "JOIN agents r ON r.agent_id=m.recipient_id "
                "WHERE m.status='scheduled' AND m.deliver_at>? ORDER BY m.deliver_at,m.message_id LIMIT 200",
                (stamp,)).fetchall()
            total = self.db.execute(
                "SELECT count(*) FROM messages WHERE status='scheduled' AND deliver_at>?",(stamp,)).fetchone()[0]
            return {"items":[dict(r) for r in rows],"total":total}

    def inbox(self, agent_id: str, token: AgentCredential, limit: int = 30,
              source: str = "mcp") -> list[dict]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be 1..100")
        with self.lock:
            self._activity(agent_id, token, polled=True, source=source)
            self.promote_scheduled()
            rows = self.db.execute(
                "SELECT m.*, a.name AS sender_name FROM eligible_deliveries m "
                "JOIN agents a ON a.agent_id=m.sender_id "
                "WHERE m.recipient_id=? AND m.status='pending' AND m.created_at > ? "
                "ORDER BY m.created_at,CASE WHEN m.conversation_kind='group' THEN m.sequence ELSE 0 END,m.message_id LIMIT ?",
                (agent_id, now() - MESSAGE_TTL_SECONDS, limit)).fetchall()
            items=[]
            for row in rows:
                item=dict(row)
                item.pop("rowid",None)
                if item["conversation_kind"]=="direct":
                    for field in ("conversation_id","conversation_kind","conversation_name","sequence"):
                        item.pop(field,None)
                items.append(item)
            return items

    def acknowledge(self, agent_id: str, token: AgentCredential, message_id: str,
                    source: str = "mcp") -> dict:
        with self.lock:
            self._activity(agent_id, token, polled=False, source=source)
            with self.db:
                self.db.execute(
                    "DELETE FROM messages WHERE (status='scheduled' AND deliver_at<=?1) OR (status!='scheduled' AND created_at<=?1)",
                    (now() - MESSAGE_TTL_SECONDS,)
                )
                msg = self.db.execute(
                    "SELECT * FROM eligible_deliveries WHERE message_id=? AND recipient_id=?",
                    (message_id,agent_id)).fetchone()
                if msg is None:
                    raise ValueError("Message not found in your inbox")
                if msg["status"] == "pending":
                    if msg["conversation_kind"]=="direct":
                        self.db.execute(
                            "UPDATE messages SET status='acknowledged', acknowledged_at=? WHERE message_id=?",
                            (now(), message_id))
                    else:
                        self.db.execute(
                            "UPDATE message_receipts SET status='acknowledged',acknowledged_at=? "
                            "WHERE message_id=? AND recipient_id=?",(now(),message_id,agent_id))
                        self.db.execute("UPDATE messages SET group_acknowledged_count=group_acknowledged_count+1 "
                                        "WHERE message_id=? AND status='group'",(message_id,))
                return {"message_id": message_id, "status": "acknowledged"}

    # Notes are short-lived handoff resources, not messages. Neither creation
    # nor finalization writes an inbox row or wakes an agent.
    @staticmethod
    def _note_fields(title: str, description: str) -> int:
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise ValueError("Note title must be 1..200 characters")
        if not isinstance(description, str) or len(description) > 12000:
            raise ValueError("Note description must be at most 12000 characters")
        return len(title.encode("utf-8")) + len(description.encode("utf-8"))

    def _note(self, note_id: str) -> sqlite3.Row:
        row = self.db.execute(
            "SELECT * FROM notes WHERE note_id=? AND created_at > ?",
            (note_id, now() - NOTE_TTL_SECONDS),
        ).fetchone()
        if row is None:
            raise ValueError("Note not found")
        return row

    def _editable_note(self, agent_id: str, note_id: str) -> sqlite3.Row:
        row = self._note(note_id)
        if row["author_id"] != agent_id:
            raise ValueError("Note not found")
        if row["status"] != "draft":
            raise ValueError("Note is finalized")
        return row

    def _note_usage(self, note: sqlite3.Row) -> tuple[int, int]:
        parts = self.db.execute(
            "SELECT count(*) AS total, "
            "coalesce(sum(length(cast(title as blob)) + "
            "length(cast(description as blob))), 0) AS used "
            "FROM subnotes WHERE note_id=?", (note["note_id"],)
        ).fetchone()
        used = (len(note["title"].encode("utf-8")) +
                len(note["description"].encode("utf-8")) + parts["used"])
        return parts["total"], used

    def create_note(self, agent_id: str, token: AgentCredential, title: str,
                    description: str) -> dict:
        """Create a private draft; caller must separately send its ID."""
        self.touch_mcp(agent_id, token)
        size = self._note_fields(title, description)
        if size > MAX_NOTE_BYTES:
            raise ValueError("Note exceeds maximum size")
        with self.lock, self.db:
            stamp = now()
            note_id = opaque_id()
            self.db.execute(
                "INSERT INTO notes(note_id,author_id,title,description,created_at)"
                " VALUES(?,?,?,?,?)",
                (note_id, agent_id, title, description, stamp),
            )
            return {"note_id": note_id, "status": "draft",
                    "expires_at": stamp + NOTE_TTL_SECONDS}

    def add_to_note(self, agent_id: str, token: AgentCredential, note_id: str,
                    title: str, description: str) -> dict:
        self.touch_mcp(agent_id, token)
        size = self._note_fields(title, description)
        with self.lock, self.db:
            note = self._editable_note(agent_id, note_id)
            count, used = self._note_usage(note)
            if count >= MAX_SUBNOTES:
                raise ValueError("Note has reached its subnote limit")
            if used + size > MAX_NOTE_BYTES:
                raise ValueError("Note exceeds maximum size")
            stamp = now()
            subnote_id = opaque_id()
            self.db.execute(
                "INSERT INTO subnotes(subnote_id,note_id,title,description,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (subnote_id, note_id, title, description, stamp, stamp),
            )
            return {"note_id": note_id, "subnote_id": subnote_id}

    def update_subnote(self, agent_id: str, token: AgentCredential, note_id: str,
                       subnote_id: str, title: str, description: str) -> dict:
        self.touch_mcp(agent_id, token)
        size = self._note_fields(title, description)
        with self.lock, self.db:
            note = self._editable_note(agent_id, note_id)
            old = self.db.execute(
                "SELECT * FROM subnotes WHERE note_id=? AND subnote_id=?",
                (note_id, subnote_id),
            ).fetchone()
            if old is None:
                raise ValueError("Subnote not found")
            _, used = self._note_usage(note)
            old_size = (len(old["title"].encode("utf-8")) +
                        len(old["description"].encode("utf-8")))
            if used - old_size + size > MAX_NOTE_BYTES:
                raise ValueError("Note exceeds maximum size")
            self.db.execute(
                "UPDATE subnotes SET title=?,description=?,updated_at=? "
                "WHERE note_id=? AND subnote_id=?",
                (title, description, now(), note_id, subnote_id),
            )
            return {"note_id": note_id, "subnote_id": subnote_id,
                    "updated": True}

    def remove_from_note(self, agent_id: str, token: AgentCredential, note_id: str,
                         subnote_id: str) -> dict:
        self.touch_mcp(agent_id, token)
        with self.lock, self.db:
            self._editable_note(agent_id, note_id)
            removed = self.db.execute(
                "DELETE FROM subnotes WHERE note_id=? AND subnote_id=?",
                (note_id, subnote_id),
            ).rowcount
            if not removed:
                raise ValueError("Subnote not found")
            return {"note_id": note_id, "subnote_id": subnote_id,
                    "removed": True}

    def finalize_note(self, agent_id: str, token: AgentCredential, note_id: str) -> dict:
        """Lock the note permanently. Explicit send_message is still required."""
        self.touch_mcp(agent_id, token)
        with self.lock, self.db:
            note = self._note(note_id)
            if note["author_id"] != agent_id:
                raise ValueError("Note not found")
            if note["status"] == "draft":
                stamp = now()
                self.db.execute(
                    "UPDATE notes SET status='finalized',finalized_at=? "
                    "WHERE note_id=?", (stamp, note_id)
                )
            else:
                stamp = note["finalized_at"]
            count, _ = self._note_usage(note)
            return {"note_id": note_id, "status": "finalized",
                    "finalized_at": stamp,
                    "subnote_count": count,
                    "expires_at": note["created_at"] + NOTE_TTL_SECONDS}

    def list_notes(self, agent_id: str, token: AgentCredential, status: str | None = None,
                   limit: int = 20, before: str | None = None) -> dict:
        """List own live Notes, newest first, with an exclusive Note ID cursor."""
        if status not in (None, "draft", "finalized"):
            raise ValueError("Invalid Note status")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Invalid Notes limit")
        with self.lock:
            self.touch_mcp(agent_id, token)
            cutoff = now() - NOTE_TTL_SECONDS
            where = "n.author_id=? AND n.created_at > ?"
            args = [agent_id, cutoff]
            if status is not None:
                where += " AND n.status=?"
                args.append(status)
            if before is not None:
                cursor = self.db.execute(
                    "SELECT created_at,note_id FROM notes WHERE note_id=? AND author_id=? AND created_at > ?",
                    (before, agent_id, cutoff),
                ).fetchone()
                if cursor is None:
                    raise ValueError("Invalid Notes cursor")
                where += " AND (n.created_at,n.note_id) < (?,?)"
                args.extend((cursor["created_at"], cursor["note_id"]))
            rows = self.db.execute(
                "SELECT n.note_id,n.title,n.status,n.created_at,n.finalized_at,"
                "(SELECT count(*) FROM subnotes s WHERE s.note_id=n.note_id) AS subnote_count "
                "FROM notes n WHERE " + where +
                " ORDER BY n.created_at DESC,n.note_id DESC LIMIT ?", (*args, limit+1),
            ).fetchall()
            items = [dict(row, expires_at=row["created_at"] + NOTE_TTL_SECONDS)
                     for row in rows[:limit]]
            more = len(rows) > limit
            return {"items": items, "has_more": more,
                    "next_before": items[-1]["note_id"] if more else None}

    def read_note(self, agent_id: str, token: AgentCredential, note_id: str) -> dict:
        """Read own draft or a finalized note by a currently shared-team peer."""
        self.touch_mcp(agent_id, token)
        with self.lock:
            note = self._note(note_id)
            author_id = note["author_id"]
            if author_id != agent_id:
                if note["status"] != "finalized" or not self._shared(agent_id, author_id):
                    raise ValueError("Note not found")
            author = self._agent(author_id)
            children = self.db.execute(
                "SELECT subnote_id,title,description,created_at,updated_at "
                "FROM subnotes WHERE note_id=? ORDER BY rowid",
                (note_id,),
            ).fetchall()
            return {
                "note_id": note_id,
                "author_id": author_id,
                "author_name": author["name"],
                "title": note["title"],
                "description": note["description"],
                "status": note["status"],
                "created_at": note["created_at"],
                "finalized_at": note["finalized_at"],
                "expires_at": note["created_at"] + NOTE_TTL_SECONDS,
                "subnotes": [dict(child) for child in children],
            }

    def admin_list_notes(self, *, page: int = 1, page_size: int = 20) -> dict:
        """Read-only admin listing of live drafts and finalized Notes.

        Keep description and subnotes out of this list: the administrator
        loads the selected Note separately by ID.
        """
        if not 1 <= page <= 10000 or page_size != 20:
            raise ValueError("Invalid Notes page")
        with self.lock:
            cutoff = now() - NOTE_TTL_SECONDS
            total = self.db.execute(
                "SELECT count(*) FROM notes WHERE created_at > ?", (cutoff,)
            ).fetchone()[0]
            rows = self.db.execute(
                "SELECT n.note_id,n.title,n.author_id AS agent_id,n.created_at,"
                "n.status,n.finalized_at, a.name AS agent_name,"
                "count(s.subnote_id) AS subnote_count "
                "FROM notes n JOIN agents a ON a.agent_id=n.author_id "
                "LEFT JOIN subnotes s ON s.note_id=n.note_id "
                "WHERE n.created_at > ? "
                "GROUP BY n.note_id ORDER BY n.created_at DESC,n.rowid DESC "
                "LIMIT ? OFFSET ?",
                (cutoff, page_size, (page - 1) * page_size)
            ).fetchall()
            return {"items": [dict(row) for row in rows],
                    "page": page, "page_size": page_size, "total": total}

    def admin_read_note(self, note_id: str) -> dict:
        """Read-only full Note for a Basic-authenticated administrator.

        Unlike agent-scoped read_note, administrators may inspect drafts
        and Notes from any team; this never touches agent presence.
        """
        with self.lock:
            note = self._note(note_id)
            author = self._agent(note["author_id"])
            children = self.db.execute(
                "SELECT subnote_id,title,description,created_at,updated_at "
                "FROM subnotes WHERE note_id=? ORDER BY rowid",
                (note_id,)
            ).fetchall()
            return {
                "note_id": note_id,
                "agent_id": note["author_id"],
                "agent_name": author["name"],
                "title": note["title"],
                "description": note["description"],
                "status": note["status"],
                "created_at": note["created_at"],
                "finalized_at": note["finalized_at"],
                "expires_at": note["created_at"] + NOTE_TTL_SECONDS,
                "subnotes": [dict(child) for child in children],
            }

    @staticmethod
    def _validate_instructions(instructions: str) -> int:
        if not isinstance(instructions, str):
            raise ValueError("Instructions must be text")
        try:
            size = len(instructions.encode("utf-8"))
        except UnicodeError as exc:
            raise ValueError("Instructions must be valid UTF-8 text") from exc
        if size > MAX_INSTRUCTIONS_BYTES:
            raise ValueError(f"Instructions exceed {MAX_INSTRUCTIONS_BYTES} bytes")
        return size

    def admin_read_instructions(self, agent_id: str) -> dict:
        """Dashboard-only read; never affects agent activity or public profiles."""
        with self.lock:
            agent = self._agent(agent_id)
            row = self.db.execute(
                "SELECT instructions,updated_at,revision FROM agent_instructions WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
            content = row["instructions"] if row else ""
            return {"agent_id": agent_id, "agent_name": agent["name"],
                    "instructions": content,
                    "updated_at": row["updated_at"] if row else None,
                    "revision": row["revision"] if row else 0,
                    "bytes": len(content.encode("utf-8"))}

    def admin_update_instructions(self, agent_id: str, instructions: str,
                                  expected_revision: int) -> dict:
        """Compare-and-swap: reject stale Dashboard tabs without losing prompts."""
        size = self._validate_instructions(instructions)
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Invalid instructions revision")
        with self.lock, self.db:
            agent = self._agent(agent_id)
            stamp = now()
            # A row is created at registration; this handles migrated or
            # previously interrupted state without abandoning optimistic locking.
            self.db.execute(
                "INSERT OR IGNORE INTO agent_instructions(agent_id,instructions,updated_at) "
                "VALUES(?, '', NULL)", (agent_id,),
            )
            updated = self.db.execute(
                "UPDATE agent_instructions SET instructions=?,updated_at=?,revision=revision+1 "
                "WHERE agent_id=? AND revision=?",
                (instructions, stamp, agent_id, expected_revision),
            ).rowcount
            if updated != 1:
                raise ValueError("Instructions revision conflict")
            return {"agent_id": agent_id, "agent_name": agent["name"],
                    "instructions": instructions, "updated_at": stamp,
                    "revision": expected_revision + 1, "bytes": size}

    def read_instructions(self, agent_id: str, token: AgentCredential) -> dict:
        """An agent can read its own instructions, but never change them."""
        self.touch_mcp(agent_id, token)
        with self.lock:
            row = self.db.execute(
                "SELECT instructions,updated_at FROM agent_instructions WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
            content = row["instructions"] if row else ""
            return {"instructions": content,
                    "updated_at": row["updated_at"] if row else None,
                    "bytes": len(content.encode("utf-8"))}

    def save_context(self, agent_id: str, token: AgentCredential, context: str) -> dict:
        """Replace this agent's long-lived compact summary, never its credentials."""
        self.touch_mcp(agent_id, token)
        if not isinstance(context, str) or not context.strip():
            raise ValueError("Context must be nonempty text")
        size = len(context.encode("utf-8"))
        if size > MAX_CONTEXT_BYTES:
            raise ValueError(f"Context exceeds {MAX_CONTEXT_BYTES} bytes")
        with self.lock, self.db:
            stamp = now()
            self.db.execute(
                "INSERT INTO agent_contexts(agent_id,context,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(agent_id) DO UPDATE SET context=excluded.context, "
                "updated_at=excluded.updated_at",
                (agent_id, context, stamp),
            )
            return {"saved": True, "updated_at": stamp, "bytes": size}

    def admin_read_context(self, agent_id: str) -> dict:
        """Read-only snapshot for the authenticated local Dashboard.

        The HTTP handler must enforce admin auth; this does not update an
        agent's activity or modify its saved context.
        """
        with self.lock:
            agent = self._agent(agent_id)
            row = self.db.execute(
                "SELECT context,updated_at FROM agent_contexts WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
            if row is None:
                return {"agent_id": agent_id, "agent_name": agent["name"],
                        "exists": False, "context": "", "updated_at": None, "bytes": 0}
            return {"agent_id": agent_id, "agent_name": agent["name"],
                    "exists": True, "context": row["context"],
                    "updated_at": row["updated_at"],
                    "bytes": len(row["context"].encode("utf-8"))}

    def read_context(self, agent_id: str, token: AgentCredential) -> dict:
        """Read only the caller's durable summary; no message TTL applies."""
        self.touch_mcp(agent_id, token)
        with self.lock:
            row = self.db.execute(
                "SELECT context,updated_at FROM agent_contexts WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
            if row is None:
                return {"exists": False, "context": "", "updated_at": None}
            return {"exists": True, "context": row["context"],
                    "updated_at": row["updated_at"]}

    def update_task(self, agent_id: str, token: AgentCredential, task: str, status: str,
                    rename_current: bool = False, parent_id: str | None = None,
                    task_id: str | None = None, description: str | None = None) -> dict:
        with self.lock:
            self.touch_mcp(agent_id, token)
            if (not isinstance(task,str) or len(task)>1000
                    or status not in ("idle","working","blocked","done","failed")
                    or not isinstance(rename_current,bool)
                    or (description is not None and (not isinstance(description,str) or len(description)>4000))):
                raise ValueError("Invalid task or status")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if parent_id is not None or task_id is not None:
                    if rename_current or not all(isinstance(i,str) and i for i in (parent_id,task_id) if i is not None):
                        raise ValueError("Invalid subtask identifier or rename_current")
                    return self._subtask_update(agent_id,task,status,parent_id,task_id,description)
                self._transition_task(agent_id,task,status,rename_current,description)
                self.db.execute(
                    "UPDATE agents SET current_task=?,task_status=?,updated_at=? WHERE agent_id=?",
                    (task,status,now(),agent_id))
                current = self._current_task(agent_id)
                quota = self._quota_row(agent_id)
                if quota and quota['resume_state'] in ('pending','claimed') and not self._quota_task_valid(quota):
                    self.db.execute("UPDATE agent_codex_quota SET resume_state='cancelled' WHERE agent_id=?", (agent_id,))
                return {**self._public(self._agent(agent_id)),
                        "task_id":current["task_id"] if current else None}

    def connect_channel(self, agent_id: str, token: str, kind: str, channel_id: str,
                        state: str, *, quota=None) -> None:
        if kind not in ("chatgpt", "codex", "other"):
            raise ValueError("Unsupported channel kind")
        if state not in ("idle", "busy", "draft", "unknown"):
            raise ValueError("Invalid adapter state")
        with self.lock, self.db:
            agent = self.verify(agent_id, token)
            state_snapshot = self.runtime_snapshot(agent_id)
            if state_snapshot["generation"] and kind != agent["kind"]:
                raise InvalidAgentToken("Adapter does not match the current runtime")
            lease = self.db.execute(
                "SELECT token_id FROM agent_codex_tokens WHERE agent_id=? AND token_hash=?",
                (agent_id, digest(token)),
            ).fetchone()
            stamp = now()
            if lease and kind == "codex":
                # Reconnection supersedes a half-open socket from the same lease.
                for prior in self.db.execute("SELECT channel_id FROM channels WHERE agent_id=? AND codex_token_id=? AND connected=1", (agent_id,lease['token_id'])).fetchall():
                    self._quota_disconnect(prior['channel_id'])
                self.db.execute("UPDATE channels SET connected=0 WHERE agent_id=? AND codex_token_id=?", (agent_id,lease['token_id']))
            self.db.execute(
                "INSERT INTO channels(channel_id,agent_id,kind,connected,state,connected_at,last_seen,codex_token_id) "
                "VALUES(?,?,?,1,?,?,?,?)",
                (channel_id, agent_id, kind, state, stamp, stamp, lease["token_id"] if lease else None))
            if quota is not None and not self._record_quota(channel_id, quota):
                self.db.execute("UPDATE channels SET state='unknown' WHERE channel_id=?", (channel_id,))
            self.db.execute("UPDATE agents SET last_channel_activity=? WHERE agent_id=?",
                            (stamp, agent_id))

    def update_channel(self, channel_id: str, state: str, *, quota=None):
        if state not in ("idle", "busy", "draft", "unknown"):
            raise ValueError("Invalid adapter state")
        with self.lock, self.db:
            stamp = now()
            if quota is not None and not self._record_quota(channel_id, quota):
                state = "unknown"
            self.db.execute("UPDATE channels SET last_seen=?, state=? WHERE channel_id=? AND connected=1",
                            (stamp, state, channel_id))
            self.db.execute(
                "UPDATE agents SET last_channel_activity=? "
                "WHERE agent_id=(SELECT agent_id FROM channels WHERE channel_id=? AND connected=1)",
                (stamp, channel_id))

    def disconnect_channel(self, channel_id: str):
        with self.lock, self.db:
            self.db.execute("UPDATE channels SET connected=0 WHERE channel_id=?", (channel_id,))
            self._quota_disconnect(channel_id)

    def disconnect_all_channels(self):
        # Channels from a previous server process must not show as connected.
        with self.lock, self.db:
            self.db.execute("UPDATE channels SET connected=0")
            self.db.execute("UPDATE agent_codex_quota SET resume_state='uncertain' WHERE resume_state='claimed'")

    def channel_result(self, channel_id: str, result: str):
        with self.lock, self.db:
            self.db.execute("UPDATE channels SET last_wake_result=? WHERE channel_id=?",
                            (result[:256], channel_id))

    def channel_wake_result(self, channel_id: str, result: str):
        """Only a still-connected channel may update the current wake outcome."""
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE channels SET last_wake_result=? WHERE channel_id=? AND connected=1",
                (result[:256], channel_id),
            ).rowcount
            if changed:
                self.db.execute(
                    "UPDATE agents SET last_wake_result=? WHERE agent_id="
                    "(SELECT agent_id FROM channels WHERE channel_id=? AND connected=1)",
                    (result[:256], channel_id),
                )

    def candidates(self, inactive_seconds: float, cooldown_seconds: float) -> list[dict]:
        stamp = now()
        self.promote_scheduled(at=stamp)
        with self.lock:
            rows = self.db.execute(
                "SELECT a.agent_id,a.name,a.kind,a.last_wake_at,a.last_mcp_activity,"
                " COUNT(m.message_id) AS pending_count FROM agents a "
                "JOIN eligible_deliveries m ON m.recipient_id=a.agent_id AND m.status='pending' "
                "AND m.created_at>? "
                "GROUP BY a.agent_id HAVING pending_count > 0",
                (stamp - MESSAGE_TTL_SECONDS,)).fetchall()
            return [
                dict(r) for r in rows
                if not self._quota_blocks_normal_wake(r["agent_id"])
                and (r["last_mcp_activity"] or 0) <= stamp-inactive_seconds
                and (r["last_wake_at"] or 0) <= stamp-cooldown_seconds
            ]

    def claim_wake(self, agent_id: str, channel_id: str, inactive_seconds: float,
                   cooldown_seconds: float) -> int:
        """Revalidate a scanned candidate; return its current queue size or zero."""
        with self.lock, self.db:
            stamp=now()
            row=self.db.execute(
                "SELECT a.last_mcp_activity,a.last_wake_at FROM agents a JOIN channels c "
                "ON c.agent_id=a.agent_id WHERE a.agent_id=? AND c.channel_id=? "
                "AND c.connected=1 AND c.state='idle'",(agent_id,channel_id)).fetchone()
            if (row is None or self._quota_blocks_normal_wake(agent_id) or (row["last_mcp_activity"] or 0)>stamp-inactive_seconds
                    or (row["last_wake_at"] or 0)>stamp-cooldown_seconds):
                return 0
            count=self.db.execute(
                "SELECT count(*) FROM eligible_deliveries WHERE recipient_id=? "
                "AND status='pending' AND created_at>?",
                (agent_id,stamp-MESSAGE_TTL_SECONDS)).fetchone()[0]
            if count:
                self.db.execute("UPDATE agents SET last_wake_at=?,last_wake_result='dispatched' "
                                "WHERE agent_id=?",(stamp,agent_id))
            return count

    def mark_wake(self, agent_id: str, result: str = "dispatched"):
        with self.lock, self.db:
            self.db.execute("UPDATE agents SET last_wake_at=?,last_wake_result=? WHERE agent_id=?",
                            (now(), result, agent_id))

    def wake_result(self, agent_id: str, result: str):
        with self.lock, self.db:
            self.db.execute("UPDATE agents SET last_wake_result=? WHERE agent_id=?",
                            (result[:256], agent_id))
