"""Administrator-only runtime switches; an agent's durable identity never changes."""
from __future__ import annotations

import secrets
import uuid
import re
import time
import hashlib
import json


class RuntimeMigrationMixin:
    def _remember_chat_url(self, agent_id, chat_url):
        self.db.execute(
            "INSERT INTO agent_runtime_state(agent_id,last_chat_url) VALUES(?,?) "
            "ON CONFLICT(agent_id) DO UPDATE SET last_chat_url=excluded.last_chat_url",
            (agent_id, chat_url),
        )

    def _check_dormant_chat_owner(self, agent_id, chat_url):
        if self.db.execute(
            "SELECT 1 FROM agent_runtime_state r JOIN agents a USING(agent_id) "
            "WHERE r.last_chat_url=? AND a.kind='codex' AND r.agent_id<>?",
            (chat_url, agent_id),
        ).fetchone():
            raise ValueError("Chat is reserved for another agent's saved runtime")

    def runtime_snapshot(self, agent_id):
        """Metadata only; lease IDs are nonsecret compare-and-swap values."""
        with self.lock:
            agent = self._agent(agent_id)
            state = self.db.execute(
                "SELECT * FROM agent_runtime_state WHERE agent_id=?", (agent_id,)
            ).fetchone()
            chat = self.chat_binding(agent_id)
            codex = self.db.execute(
                "SELECT token_id FROM agent_codex_tokens WHERE agent_id=?", (agent_id,)
            ).fetchone()
            connected = bool(self.db.execute(
                "SELECT 1 FROM channels WHERE agent_id=? AND connected=1", (agent_id,)
            ).fetchone())
            return {
                "agent_id": agent_id, "kind": agent["kind"],
                "generation": state["generation"] if state else 0,
                "chat_url": chat["chat_url"] or (state["last_chat_url"] if state else None),
                "chat_lease_id": chat["token_id"],
                "codex_lease_id": codex["token_id"] if codex else None,
                "binding": self.codex_binding(agent_id),
                "connected": connected,
                "codex_recovery_pending": bool(state and state["codex_recovery_pending"]),
            }

    def migrate_runtime(self, agent_id, destination, expected, *, chat_url=None):
        """CAS + source fencing + destination activation in a single transaction.

        Source adapters must already be stopped; managed Codex also holds a
        lease while starting or disconnected. No credential from the source
        is returned. A failed switch leaves all prior state intact.
        """
        if destination not in ("chatgpt", "codex"):
            raise ValueError("Unsupported destination runtime")
        if destination == "chatgpt":
            if not isinstance(chat_url, str) or not re.fullmatch(
                r"https://chatgpt[.]com/c/[a-zA-Z0-9-]{8,100}", chat_url
            ):
                raise ValueError("Invalid ChatGPT conversation URL")
        elif chat_url is not None:
            raise ValueError("Codex migration does not take a destination chat URL")
        if not isinstance(expected, dict):
            raise ValueError("Runtime preview required")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.runtime_snapshot(agent_id)
            if json.dumps(current, sort_keys=True) != json.dumps(expected, sort_keys=True):
                raise ValueError("Runtime changed; repeat migration preview")
            source = current["kind"]
            if source not in ("chatgpt", "codex") or source == destination:
                raise ValueError("Only ChatGPT and Codex may switch runtimes")
            if current["connected"] or current["codex_lease_id"]:
                raise ValueError("Stop the source runtime before migration")
            self._prune_chat_transfers()
            if self.db.execute(
                "SELECT 1 FROM agent_chat_transfers WHERE agent_id=?", (agent_id,)
            ).fetchone():
                raise ValueError("Finish or abort the pending chat transfer first")
            if destination == "chatgpt":
                self._check_dormant_chat_owner(agent_id, chat_url)
                if self.db.execute(
                    "SELECT 1 FROM agent_chat_tokens WHERE chat_url=?", (chat_url,)
                ).fetchone() or self.db.execute(
                    "SELECT 1 FROM agent_chat_transfers WHERE dest_chat_url=?", (chat_url,)
                ).fetchone():
                    raise ValueError("Destination chat already bound or reserved")

            # Primary credentials may have been copied into old legacy
            # conversations; rotate them too so none of the source's
            # previously issued runtime credentials survives the switch.
            stamp = time.time()
            hash_secret = lambda value: hashlib.sha256(value.encode("utf-8")).hexdigest()
            self.db.execute(
                "UPDATE agents SET kind=?,token_hash=?,updated_at=?,last_wake_at=NULL,"
                "last_wake_result='' WHERE agent_id=?",
                (destination, hash_secret(secrets.token_urlsafe(32)), stamp, agent_id),
            )
            self.db.execute("UPDATE channels SET connected=0 WHERE agent_id=?", (agent_id,))
            self.db.execute("DELETE FROM agent_chat_tokens WHERE agent_id=?", (agent_id,))
            self.db.execute("DELETE FROM agent_codex_tokens WHERE agent_id=?", (agent_id,))
            saved_chat = chat_url if destination == "chatgpt" else current["chat_url"]
            if destination == "codex" and saved_chat and (
                self.db.execute(
                    "SELECT 1 FROM agent_runtime_state r JOIN agents a USING(agent_id) "
                    "WHERE r.last_chat_url=? AND a.kind='codex' AND r.agent_id<>?",
                    (saved_chat, agent_id),
                ).fetchone() or self.db.execute(
                    "SELECT 1 FROM agent_chat_tokens WHERE chat_url=? AND agent_id<>?",
                    (saved_chat, agent_id),
                ).fetchone() or self.db.execute(
                    "SELECT 1 FROM agent_chat_transfers WHERE dest_chat_url=? AND agent_id<>?",
                    (saved_chat, agent_id),
                ).fetchone()
            ):
                saved_chat = None
            self.db.execute(
                "INSERT INTO agent_runtime_state(agent_id,generation,last_chat_url,codex_recovery_pending) "
                "VALUES(?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                "generation=excluded.generation,last_chat_url=excluded.last_chat_url,"
                "codex_recovery_pending=excluded.codex_recovery_pending",
                (agent_id, current["generation"]+1, saved_chat, int(destination == "codex")),
            )
            result = {"agent_id": agent_id, "runtime": self.runtime_snapshot(agent_id)}
            if destination == "chatgpt":
                lease_id, secret = str(uuid.uuid4()), secrets.token_urlsafe(32)
                self.db.execute(
                    "INSERT INTO agent_chat_tokens(token_id,agent_id,token_hash,chat_url,created_at,last_used_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (lease_id, agent_id, hash_secret(secret), chat_url, stamp, stamp),
                )
                public = self._public(self._agent(agent_id))
                result.update(token_id=lease_id, token=secret, agent={key:public[key] for key in (
                    "agent_id","name","kind","role","purpose","description","teams"
                )}, runtime=self.runtime_snapshot(agent_id))
            return result

    def mark_codex_recovered(self, agent_id, generation, token_id):
        """Acknowledge accepted recovery prompt only for the exact runtime."""
        with self.lock, self.db:
            if self._agent(agent_id)["kind"] != "codex":
                return False
            if not self.db.execute(
                "SELECT 1 FROM agent_codex_tokens WHERE agent_id=? AND token_id=?",
                (agent_id, token_id),
            ).fetchone():
                return False
            return bool(self.db.execute(
                "UPDATE agent_runtime_state SET codex_recovery_pending=0 "
                "WHERE agent_id=? AND generation=? AND codex_recovery_pending=1",
                (agent_id, generation),
            ).rowcount)
