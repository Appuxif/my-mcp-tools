"""Durable quota reports and one-shot, task-scoped recovery wake claims.

No account credentials, account identifiers or raw provider payloads are stored.
The managed runtime is the only authority for its quota observations.
"""
from __future__ import annotations

import hashlib
import json
import uuid
import time

from .codex_quota import BLOCKED, REASONS, canonical_id, integer


def validate_report(report):
    required = {"status", "reason", "windows", "reset_at", "thread_id", "cycle_id",
                "completed_turn_id", "interrupted_after_turn_id"}
    if not isinstance(report, dict) or set(report) != required:
        raise ValueError("Invalid Codex quota report")
    if (report["status"] not in ("unknown", "available", "rate_limited", "blocked") or
            report["reason"] not in tuple(REASONS) or not canonical_id(report["thread_id"])):
        raise ValueError("Invalid Codex quota status")
    for key in ("cycle_id", "completed_turn_id", "interrupted_after_turn_id"):
        if report[key] is not None and not canonical_id(report[key]):
            raise ValueError("Invalid Codex quota identifier")
    if report["status"] in BLOCKED and report["cycle_id"] is None:
        raise ValueError("Missing Codex quota cycle")
    if report["reset_at"] is not None and not integer(report["reset_at"], 1, 4102444800):
        raise ValueError("Invalid quota reset time")
    windows = report["windows"]
    if not isinstance(windows, list) or len(windows) > 2:
        raise ValueError("Invalid quota windows")
    seen = set()
    for w in windows:
        if (not isinstance(w, dict) or set(w) != {"window", "used_percent", "duration_minutes", "reset_at"}
                or w["window"] not in ("primary", "secondary") or w["window"] in seen
                or not integer(w["used_percent"], 0, 10000)
                or (w["duration_minutes"] is not None and not integer(w["duration_minutes"], 1, 525600))
                or (w["reset_at"] is not None and not integer(w["reset_at"], 1, 4102444800))):
            raise ValueError("Invalid quota window")
        seen.add(w["window"])
    return report


class QuotaRecoveryMixin:
    def _init_quota_recovery(self):
        with self.lock, self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_codex_quota(
                agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
                thread_id TEXT NOT NULL, generation INTEGER NOT NULL,
                status TEXT NOT NULL, reason TEXT NOT NULL, windows_json TEXT NOT NULL,
                reset_at INTEGER, observed_at REAL NOT NULL, cycle_id TEXT,
                completed_turn_id TEXT, resume_task_id TEXT, resume_state TEXT NOT NULL DEFAULT 'none',
                resume_wake_id TEXT, resume_channel_id TEXT, report_channel_id TEXT, claim_cycle_id TEXT
            )""")
            # An interrupted dispatch is ambiguous, not permission to repeat a write.
            self.db.execute("UPDATE agent_codex_quota SET resume_state='uncertain' WHERE resume_state='claimed'")

    def _quota_row(self, agent_id):
        return self.db.execute("""SELECT q.* FROM agent_codex_quota q
            JOIN agents a USING(agent_id)
            JOIN agent_codex_threads t ON t.agent_id=q.agent_id AND t.thread_id=q.thread_id AND t.active=1
            LEFT JOIN agent_runtime_state r USING(agent_id)
            WHERE q.agent_id=? AND a.kind='codex' AND q.generation=coalesce(r.generation,0)""", (agent_id,)).fetchone()

    def _quota_task_valid(self, row):
        task = self._current_task(row['agent_id'])
        return bool(task and task['task_id'] == row['resume_task_id'] and task['task_status'] == 'working')

    def _quota_public(self, agent_id):
        row = self._quota_row(agent_id)
        if row is None:
            return None
        state = row['resume_state']
        if state in ('pending', 'claimed') and not self._quota_task_valid(row):
            state = 'cancelled'
        elif state == 'claimed' and not self._managed_quota_channel(row['resume_channel_id']):
            state = 'uncertain'
        fresh = bool(self._managed_quota_channel(row['report_channel_id']) and 0 <= time.time()-row['observed_at'] <= 90)
        return {'status': row['status'], 'reason': row['reason'], 'windows': json.loads(row['windows_json']), 'fresh': fresh,
                'reset_at': row['reset_at'], 'observed_at': row['observed_at'],
                'resume_state': state, 'resume_task_id': row['resume_task_id'] if state in ('pending','claimed') else None}

    def _managed_quota_channel(self, channel_id):
        return self.db.execute("""SELECT c.agent_id,c.state FROM channels c
            JOIN agent_codex_tokens l ON l.agent_id=c.agent_id AND l.token_id=c.codex_token_id
            JOIN agents a ON a.agent_id=c.agent_id
            WHERE c.channel_id=? AND c.connected=1 AND c.kind='codex' AND a.kind='codex'""", (channel_id,)).fetchone()

    def _record_quota(self, channel_id, report):
        """Caller owns transaction; only the current managed lease may report."""
        report = validate_report(report)
        channel = self._managed_quota_channel(channel_id)
        if channel is None:
            raise ValueError('Quota reporting requires a current managed Codex channel')
        aid = channel['agent_id']
        runtime = self.runtime_snapshot(aid)
        if (runtime['binding'] or {}).get('thread_id') != report['thread_id']:
            # A root switch can race a heartbeat. Never apply the old root.
            return False
        old = self._quota_row(aid)
        previous_root = self.db.execute("SELECT cycle_id FROM agent_codex_quota WHERE agent_id=?",(aid,)).fetchone()
        status, reason = report['status'], report['reason']
        windows, reset_at = report['windows'], report['reset_at']
        cycle = report['cycle_id']
        task_id, resume, wake_id, wake_channel = None, 'none', None, None
        completed = report['completed_turn_id']
        observed_at, report_channel = time.time(), channel_id
        if old:
            task_id, resume, wake_id, wake_channel = (old[k] for k in
                ('resume_task_id','resume_state','resume_wake_id','resume_channel_id'))
            if resume in ('pending','claimed') and (not self._quota_task_valid(old) or
                    (completed is not None and completed != old['completed_turn_id'])):
                resume = 'cancelled'
            if resume == 'claimed' and not self._managed_quota_channel(wake_channel):
                resume = 'uncertain'
            # A replacement runtime with unavailable usage data cannot clear a block.
            if status == 'unknown' and old['status'] in BLOCKED:
                status, reason, reset_at = old['status'], old['reason'], old['reset_at']
                windows = json.loads(old['windows_json'])
                observed_at, report_channel = old['observed_at'], old['report_channel_id']
            completed = completed or old['completed_turn_id']
        # A confirmed new cycle may have blocked and recovered between heartbeats.
        new_cycle = bool(cycle and (previous_root is None or cycle != previous_root['cycle_id']) and
                         (old is None or old['status'] not in BLOCKED))
        if new_cycle and resume not in ('pending','claimed'):
            task = self._current_task(aid)
            task_id = task['task_id'] if task and task['task_status'] == 'working' else None
            resume = ('pending' if task_id and (report['completed_turn_id'] is None or
                      report['completed_turn_id'] == report['interrupted_after_turn_id']) else 'none')
            wake_id, wake_channel = None, None
        cycle = cycle or (old['cycle_id'] if old else None)
        self.db.execute("""INSERT INTO agent_codex_quota(agent_id,thread_id,generation,status,reason,windows_json,
            reset_at,observed_at,cycle_id,completed_turn_id,resume_task_id,resume_state,resume_wake_id,resume_channel_id,report_channel_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET
            thread_id=excluded.thread_id,generation=excluded.generation,status=excluded.status,reason=excluded.reason,
            windows_json=excluded.windows_json,reset_at=excluded.reset_at,observed_at=excluded.observed_at,
            cycle_id=excluded.cycle_id,completed_turn_id=excluded.completed_turn_id,resume_task_id=excluded.resume_task_id,
            resume_state=excluded.resume_state,resume_wake_id=excluded.resume_wake_id,resume_channel_id=excluded.resume_channel_id,
            report_channel_id=excluded.report_channel_id""",
            (aid,report['thread_id'],runtime['generation'],status,reason,json.dumps(windows),reset_at,observed_at,
             cycle,completed,task_id,resume,wake_id,wake_channel,report_channel))
        return status not in BLOCKED and not (resume == 'pending' and status != 'available')

    def _quota_blocks_normal_wake(self, aid):
        row = self._quota_row(aid)
        return bool(row and (row['status'] in BLOCKED or
                    row['resume_state'] in ('pending','claimed') and self._quota_task_valid(row)))

    def quota_recovery_candidates(self):
        with self.lock:
            return [r['agent_id'] for r in self.db.execute("SELECT agent_id FROM agent_codex_quota WHERE status='available' AND resume_state='pending'")
                    if (row := self._quota_row(r['agent_id'])) is not None and self._quota_task_valid(row)]

    def claim_quota_recovery(self, agent_id, channel_id, inactive_seconds, cooldown_seconds):
        with self.lock, self.db:
            row = self._quota_row(agent_id)
            channel = self._managed_quota_channel(channel_id)
            if (row is None or row['status'] != 'available' or row['resume_state'] != 'pending'
                    or channel is None or channel['agent_id'] != agent_id or channel['state'] != 'idle'
                    or row['report_channel_id'] != channel_id or not self._quota_task_valid(row)):
                return None
            stamp = time.time()
            agent = self._agent(agent_id)
            if ((agent['last_mcp_activity'] or 0) > stamp-inactive_seconds or
                    (agent['last_wake_at'] or 0) > stamp-cooldown_seconds):
                return None
            # A fresh managed report is required after process/lease restart.
            if not 0 <= stamp-row['observed_at'] <= 90:
                return None
            wake_id = str(uuid.uuid4())
            self.db.execute("UPDATE agent_codex_quota SET resume_state='claimed',resume_wake_id=?,resume_channel_id=?,claim_cycle_id=cycle_id WHERE agent_id=?",
                            (wake_id,channel_id,agent_id))
            self.db.execute("UPDATE agents SET last_wake_at=?,last_wake_result='quota_recovery_dispatched' WHERE agent_id=?", (stamp,agent_id))
            pending = self.db.execute("SELECT count(*) FROM eligible_deliveries WHERE recipient_id=? AND status='pending' AND created_at>?",
                                      (agent_id,stamp-self.message_ttl_seconds)).fetchone()[0]
            return {'type':'wake','wake_id':wake_id,'agent_id':agent_id,'pending_count':pending,
                    'recovery_task_id':row['resume_task_id'],'recovery_thread_id':row['thread_id'],
                    'recovery_completed_turn_id':row['completed_turn_id'], 'recovery_generation':row['generation']}

    def authorize_quota_wake(self, agent_id, token, *, channel_id, wake_id, task_id, thread_id, generation):
        """Non-mutating, exact claim check immediately before the native write.

        Only the still-current managed credential on the claiming channel may
        authorize this action. A primary token cannot impersonate that runtime.
        This is not a distributed lock over a subsequent App Server mutation.
        """
        with self.lock:
            self.verify(agent_id, token)
            channel = self.db.execute("""SELECT c.channel_id FROM channels c
                JOIN agent_codex_tokens l ON l.agent_id=c.agent_id AND l.token_id=c.codex_token_id
                WHERE c.channel_id=? AND c.agent_id=? AND c.connected=1 AND c.kind='codex'
                AND l.token_hash=?""", (channel_id, agent_id, hashlib.sha256(token.encode('utf-8')).hexdigest())).fetchone()
            if channel is None:
                raise PermissionError('Current managed Codex channel required')
            row = self._quota_row(agent_id)
            if (row is None or row['resume_state'] != 'claimed'
                    or row['resume_channel_id'] != channel_id or row['resume_wake_id'] != wake_id
                    or row['resume_task_id'] != task_id or row['thread_id'] != thread_id
                    or row['generation'] != generation or not self._quota_task_valid(row)):
                return 'cancelled'
            if (row['status'] != 'available' or row['cycle_id'] != row['claim_cycle_id']
                    or row['report_channel_id'] != channel_id
                    or not 0 <= time.time()-row['observed_at'] <= 90):
                return 'rate_limited'
            return 'authorized'

    def quota_wake_result(self, channel_id, wake_id, result):
        with self.lock, self.db:
            channel = self._managed_quota_channel(channel_id)
            if channel is None or not canonical_id(wake_id):
                return
            state = ('pending' if result in ('busy','rate_limited') else 'queued' if result == 'queued'
                     else 'cancelled' if result == 'cancelled' else 'uncertain')
            row = self._quota_row(channel['agent_id'])
            if (state == 'queued' and row and row['cycle_id'] != row['claim_cycle_id']
                    and self._quota_task_valid(row)):
                # A newly exhausted quota can arrive before the queue ACK.
                state = 'pending'
            self.db.execute("""UPDATE agent_codex_quota SET resume_state=? WHERE agent_id=?
                AND resume_state='claimed' AND resume_channel_id=? AND resume_wake_id=?""",
                (state,channel['agent_id'],channel_id,wake_id))

    def _quota_disconnect(self, channel_id):
        self.db.execute("UPDATE agent_codex_quota SET resume_state='uncertain' WHERE resume_channel_id=? AND resume_state='claimed'", (channel_id,))
