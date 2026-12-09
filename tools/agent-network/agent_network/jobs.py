"""Local command jobs and atomic inbox notifications."""
from __future__ import annotations

import json
import math
import time
import uuid

JOB_RETENTION = 7 * 86400
TERMINAL = frozenset(("succeeded", "failed", "cancelled", "timed_out", "lost"))
SCHEMA = """
CREATE TABLE IF NOT EXISTS command_jobs (
    job_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    host TEXT NOT NULL,
    log_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    created_at REAL NOT NULL,
    finished_at REAL,
    exit_code INTEGER,
    notification_id TEXT,
    timeout_seconds REAL,
    timeout_known INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS command_jobs_owner ON command_jobs(agent_id,created_at);
CREATE INDEX IF NOT EXISTS command_jobs_status ON command_jobs(status,created_at);
CREATE TABLE IF NOT EXISTS command_job_steps (
    job_id TEXT NOT NULL REFERENCES command_jobs(job_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    log_path TEXT NOT NULL,
    fail_fast INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    started_at REAL,
    finished_at REAL,
    exit_code INTEGER,
    PRIMARY KEY(job_id,position)
);
"""


def public_job(row):
    job = dict(row)
    job["timeout_known"] = bool(job["timeout_known"])
    timeout = job["timeout_seconds"]
    job["deadline_at"] = job["created_at"] + timeout if timeout is not None else None
    return job


class JobsMixin:
    def register_job(self, agent_id, token, job_id, name, host, log_path, timeout=None, *, created_at=None):
        with self.lock:
            self.verify(agent_id, token)
            return self._register_job(agent_id, job_id, name, host, log_path, timeout, created_at=created_at)

    def admin_register_job(self, agent_id, job_id, name, host, log_path, timeout, *, created_at=None, steps=()):
        """Internal entry point for authenticated local administrative HTTP calls."""
        with self.lock:
            self._agent(agent_id)
            return self._register_job(agent_id, job_id, name, host, log_path, timeout, created_at=created_at, steps=steps)

    def _register_job(self, agent_id, job_id, name, host, log_path, timeout, *, created_at=None, steps=()):
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Timeout must be positive and finite")
        with self.lock:
            with self.db:
                count = self.db.execute(
                    "SELECT count(*) FROM command_jobs WHERE agent_id=? AND status='running'", (agent_id,)
                ).fetchone()[0]
                if count >= 100:
                    raise ValueError("Too many active jobs")
                self.db.execute(
                    "INSERT INTO command_jobs(job_id,agent_id,name,host,log_path,created_at,timeout_seconds,timeout_known) VALUES(?,?,?,?,?,?,?,1)",
                    (job_id, agent_id, name, host, log_path, time.time() if created_at is None else created_at, timeout))
                self.db.executemany(
                    "INSERT INTO command_job_steps(job_id,position,name,log_path,fail_fast) VALUES(?,?,?,?,?)",
                    [(job_id, i, step["name"], step["log_path"], int(step["fail_fast"]))
                     for i, step in enumerate(steps, 1)])
                return self._public_job(self._job(job_id))

    def _public_job(self, row):
        job = public_job(row)
        steps = [dict(step) for step in self.db.execute(
            "SELECT position,name,log_path,fail_fast,status,started_at,finished_at,exit_code "
            "FROM command_job_steps WHERE job_id=? ORDER BY position", (row["job_id"],))]
        if steps:
            for step in steps:
                step["fail_fast"] = bool(step["fail_fast"])
            job["steps"] = steps
            job["step_counts"] = {
                "total": len(steps),
                **{status: sum(step["status"] == status for step in steps)
                   for status in ("queued", "running", "succeeded", "failed", "cancelled",
                                  "timed_out", "lost", "skipped")},
            }
        return job

    def start_job_step(self, job_id, position):
        with self.lock, self.db:
            if self._job(job_id)["status"] != "running":
                raise PermissionError("Job no longer running")
            result = self.db.execute(
                "UPDATE command_job_steps SET status='running',started_at=? "
                "WHERE job_id=? AND position=? AND status='queued'",
                (time.time(), job_id, position))
            if result.rowcount != 1:
                raise RuntimeError("Step not queued")

    def finish_job_step(self, job_id, position, status, code):
        if status not in TERMINAL:
            raise ValueError("Invalid step status")
        with self.lock, self.db:
            if self._job(job_id)["status"] != "running":
                raise PermissionError("Job no longer running")
            result = self.db.execute(
                "UPDATE command_job_steps SET status=?,finished_at=?,exit_code=? "
                "WHERE job_id=? AND position=? AND status='running'",
                (status, time.time(), code, job_id, position))
            if result.rowcount != 1:
                raise RuntimeError("Step not running")

    def _job(self, job_id):
        row = self.db.execute("SELECT * FROM command_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise PermissionError("Unknown job")
        return row

    def _finish_job(self, row, status, exit_code, stamp):
        if row["status"] != "running":
            return self._public_job(row)
        # Finalize queued/running children in the same transaction as the
        # parent and completion notification (including restart recovery).
        self.db.execute("UPDATE command_job_steps SET status='skipped',finished_at=? WHERE job_id=? AND status='queued'",
                        (stamp, row["job_id"]))
        self.db.execute("UPDATE command_job_steps SET status=?,finished_at=?,exit_code=? WHERE job_id=? AND status='running'",
                        (status if status != "succeeded" else "lost", stamp, exit_code, row["job_id"]))
        mid = str(uuid.uuid4())
        self.db.execute("UPDATE command_jobs SET status=?,finished_at=?,exit_code=?,notification_id=? WHERE job_id=?",
                        (status, stamp, exit_code, mid, row["job_id"]))
        result = self._public_job(self._job(row["job_id"]))
        payload = {
            "job_id": row["job_id"], "name": row["name"], "status": status,
            "exit_code": exit_code, "duration_seconds": round(stamp-row["created_at"], 2),
            "host": row["host"], "log_path": row["log_path"],
            "created_at": row["created_at"], "finished_at": stamp,
            "timeout_seconds": row["timeout_seconds"], "timeout_known": bool(row["timeout_known"]),
            "deadline_at": public_job(row)["deadline_at"],
        }
        if "steps" in result:
            payload["step_counts"] = result["step_counts"]
            payload["failed_steps"] = [step["position"] for step in result["steps"]
                                       if step["status"] in ("failed", "timed_out", "lost")]
        body = "[Agent Network job completed]\n" + json.dumps(payload, ensure_ascii=False) + "\nCheck the job result and local log. Do not automatically rerun."
        # Atomic terminal transition and one durable self-addressed notification.
        # Neither changes last_mcp_activity or task_status.
        self.db.execute("INSERT INTO messages(message_id,sender_id,recipient_id,body,task_id,created_at) VALUES(?,?,?,?,?,?)",
                        (mid, row["agent_id"], row["agent_id"], body, row["job_id"], time.time()))
        self._attach_direct_message(mid)
        return result

    def finish_job(self, job_id, status, exit_code=None, *, finished_at=None):
        """Internal supervisor operation, never a remotely callable tool."""
        if status not in TERMINAL:
            raise ValueError("Invalid terminal status")
        with self.lock, self.db:
            return self._finish_job(self._job(job_id), status, exit_code, time.time() if finished_at is None else finished_at)

    def recover_jobs(self):
        """The previous in-process supervisor disappeared. Never restart commands."""
        with self.lock, self.db:
            rows = self.db.execute("SELECT * FROM command_jobs WHERE status='running'").fetchall()
            for row in rows:
                self._finish_job(row, "lost", None, time.time())
            return len(rows)

    def prune_jobs(self, at=None):
        with self.lock, self.db:
            return self.db.execute("DELETE FROM command_jobs WHERE finished_at<=?",
                                   ((time.time() if at is None else at)-JOB_RETENTION,)).rowcount

    def dashboard_job_counts(self):
        """Compact counts for the live admin snapshot, not full job histories."""
        with self.lock:
            return {
                row["agent_id"]: {"total": row["total"], "running": row["running"]}
                for row in self.db.execute(
                    "SELECT j.agent_id, count(*) AS total, "
                    "sum(j.status='running') AS running FROM command_jobs j "
                    "JOIN agents a ON a.agent_id=j.agent_id GROUP BY j.agent_id")
            }

    def dashboard_jobs(self, page=1, agent_id=None):
        """Admin-only paginated history; active jobs first, stable tie-breaker."""
        if not 1 <= page <= 1_000_000_000:
            raise ValueError("Invalid page")
        with self.lock:
            where = " WHERE j.agent_id=?" if agent_id is not None else ""
            args = (agent_id,) if agent_id is not None else ()
            source = " FROM command_jobs j JOIN agents a ON a.agent_id=j.agent_id" + where
            counts = self.db.execute(
                "SELECT count(*) AS total, coalesce(sum(j.status='running'),0) AS running" + source,
                args).fetchone()
            total = counts["total"]
            size = 10
            pages = max(1, (total + size - 1) // size)
            page = min(page, pages)
            items = [self._public_job(row) for row in self.db.execute(
                "SELECT j.*, a.name AS agent_name" + source +
                " ORDER BY (j.status='running') DESC,j.created_at DESC,j.job_id DESC LIMIT ? OFFSET ?",
                (*args, size, (page - 1) * size))]
            return {"items": items, "total": total, "running": counts["running"],
                    "page": page, "pages": pages, "page_size": size, "now": time.time()}

    def jobs_for_owner(self, agent_id):
        with self.lock:
            return [self._public_job(row) for row in self.db.execute(
                "SELECT * FROM command_jobs WHERE agent_id=? ORDER BY (status='running') DESC,created_at DESC LIMIT 200",
                (agent_id,))]

    def get_job(self, agent_id, token, job_id):
        with self.lock:
            self.verify(agent_id, token)
            return self.admin_get_job(agent_id, job_id)

    def admin_get_job(self, agent_id, job_id):
        """Internal admin operation; still require the matching notification owner."""
        with self.lock:
            row = self._job(job_id)
            if row["agent_id"] != agent_id:
                raise PermissionError("Unknown job")
            return self._public_job(row)
