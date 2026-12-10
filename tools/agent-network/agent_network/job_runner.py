"""Process supervision owned by the Agent Network server, not a CLI or HTTP worker."""
from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import signal
import socket
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


def timeout_clock():
    """Elapsed-time budget, including host suspend on Linux.

    Never switch to wall-clock arithmetic: NTP/manual clock changes must
    not shorten or extend an already running job's timeout.
    """
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


@dataclass
class ActiveJob:
    owner: str
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    finished: threading.Event = field(default_factory=threading.Event)


class JobRunner:
    def __init__(self, store, directory: Path):
        self.store = store
        self.directory = directory
        self.lock = threading.RLock()
        self.active: dict[str, ActiveJob] = {}
        self.closing = False

    @staticmethod
    def child_env(token):
        # The hub may hold credentials for other MCPs. Do not pass them
        # into commands. Keep normal desktop/toolchain environment.
        return {k: v for k, v in os.environ.items()
                if not any(x in k.upper() for x in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "AUTHORIZATION", "COOKIE"))
                and token not in v}

    def run(self, agent_id, token, command, cwd="", name="", timeout=None):
        self.store.verify(agent_id, token)
        return self._run(agent_id, token, command, cwd, name, timeout,
                         lambda *args, **kw: self.store.register_job(agent_id, token, *args, **kw))

    def admin_run(self, agent_id, admin_secret, command, cwd, name, timeout):
        """Called only after local HTTP admin authentication, never from MCP."""
        with self.store.lock:
            self.store._agent(agent_id)
        return self._run(agent_id, admin_secret, command, cwd, name, timeout,
                         lambda *args, **kw: self.store.admin_register_job(agent_id, *args, **kw))

    def admin_run_chain(self, agent_id, admin_secret, steps, cwd, name, timeout):
        """Submit one sequential chain under the existing local admin boundary."""
        with self.store.lock:
            self.store._agent(agent_id)
        if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
            raise ValueError("Expected 1–64 steps")
        validated = []
        for step in steps:
            if not isinstance(step, dict) or set(step) - {"command", "name", "fail_fast"}:
                raise ValueError("Invalid step fields")
            command = step.get("command")
            label = step.get("name", f"Step {len(validated)+1}")
            fail_fast = step.get("fail_fast", True)
            if (not isinstance(command, str) or not command.strip() or len(command)>100000
                or "\x00" in command or not isinstance(label, str) or not label.strip()
                or len(label)>200 or "\x00" in label or type(fail_fast) is not bool
                or admin_secret in command or admin_secret in label):
                raise ValueError("Invalid step")
            command.encode("utf-8")
            label.encode("utf-8")
            validated.append({"command": command, "name": label.strip(), "fail_fast": fail_fast})
        return self._run(agent_id, admin_secret, "", cwd, name or "Job chain", timeout,
                         lambda *args, **kw: self.store.admin_register_job(agent_id, *args, **kw),
                         steps=validated)

    def _run(self, agent_id, token, command, cwd, name, timeout, register, *, steps=None):
        if os.name != "posix":
            raise ValueError("Local jobs require Linux or macOS")
        if steps is None and (not command.strip() or len(command) > 100000 or "\x00" in command):
            raise ValueError("Invalid command")
        if not token or any(token in s for s in (command, cwd, name)):
            raise ValueError("Do not include agent credentials in job arguments")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Timeout must be positive and finite")
        label = name.strip() or "Shell command"
        if len(label) > 200:
            raise ValueError("Job name must be at most 200 characters")
        workdir = Path(cwd or os.getcwd()).resolve(strict=True)
        if not workdir.is_dir():
            raise ValueError("cwd must be a directory")
        env = self.child_env(token)
        with self.lock:
            if self.closing:
                raise RuntimeError("Job runner is shutting down")
            if len(self.active) >= 100:
                raise ValueError("Local job limit reached")
            jid = str(uuid.uuid4())
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.directory.chmod(0o700)
            folder = self.directory / jid
            folder.mkdir(mode=0o700)
            log = folder / "output.log"
            try:
                log.touch(mode=0o600)
                if steps is not None:
                    for position, step in enumerate(steps, 1):
                        path = folder / f"step-{position:02d}.log"
                        path.touch(mode=0o600)
                        step["log_path"] = str(path)
                # Sample both clocks before registration; one shared budget.
                started = timeout_clock()
                created_at = time.time()
                extra = {"steps": steps} if steps is not None else {}
                job = register(jid, label, socket.gethostname(), str(log), timeout,
                               created_at=created_at, **extra)
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            active = ActiveJob(agent_id)
            self.active[jid] = active
            active.thread = threading.Thread(
                target=self._work if steps is None else self._work_chain,
                args=(jid,active,command if steps is None else steps,str(workdir),env,log,timeout,started),
                name="agent-job-"+jid[:8], daemon=True)
            try:
                active.thread.start()
            except Exception:
                self.active.pop(jid, None)
                return self.store.finish_job(jid, "failed")
            return job

    @staticmethod
    def _terminate(process):
        # Keep group leader unreaped until after group signals: no reused PID.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        time.sleep(1)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return process.wait()

    def _execute_command(self, active, command, cwd, env, log, timeout, started):
        process = None
        status, code = "failed", None
        try:
            if active.cancel.is_set():
                status = "cancelled"
            elif timeout is not None and timeout_clock()-started >= timeout:
                status = "timed_out"
            else:
                with log.open("ab", buffering=0) as stream:
                    process = subprocess.Popen(
                        ["/bin/bash", "-c", command], cwd=cwd, env=env,
                        stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                        start_new_session=True, close_fds=True)
                    while True:
                        if active.cancel.is_set():
                            status, code = "cancelled", self._terminate(process)
                            break
                        remaining = None if timeout is None else timeout - (timeout_clock()-started)
                        if remaining is not None and remaining <= 0:
                            status, code = "timed_out", self._terminate(process)
                            break
                        try:
                            # Keep cancellation responsive and never intentionally
                            # wait past the remaining budget. After resume a
                            # pending wait may take up to one polling interval.
                            code = process.wait(timeout=.2 if remaining is None else min(.2, remaining))
                            status = "succeeded" if code == 0 else "failed"
                            break
                        except subprocess.TimeoutExpired:
                            pass
        except Exception:
            if process is not None and process.returncode is None:
                code = self._terminate(process)
            with log.open("ab") as stream:
                stream.write(b"\n[Agent Network: command could not be executed or supervised]\n")
        return status, code

    def _work(self, jid, active, command, cwd, env, log, timeout, started):
        status, code = "failed", None
        try:
            status, code = self._execute_command(active, command, cwd, env, log, timeout, started)
        finally:
            self._finalize(jid, active, status, code)

    def _work_chain(self, jid, active, steps, cwd, env, log, timeout, started):
        status, code = "succeeded", 0
        try:
            for position, step in enumerate(steps, 1):
                if active.cancel.is_set():
                    status, code = "cancelled", None
                    break
                if timeout is not None and timeout_clock()-started >= timeout:
                    status, code = "timed_out", None
                    break
                with log.open("a", encoding="utf-8") as stream:
                    stream.write(f"Step {position}: {step['name']} — {step['log_path']}\n")
                self.store.start_job_step(jid, position)
                outcome, exit_code = self._execute_command(
                    active, step["command"], cwd, env, Path(step["log_path"]), timeout, started)
                self.store.finish_job_step(jid, position, outcome, exit_code)
                with log.open("a", encoding="utf-8") as stream:
                    stream.write(f"Step {position}: {outcome}, exit={exit_code}\n")
                if outcome in ("cancelled", "timed_out"):
                    status, code = outcome, exit_code
                    break
                if outcome != "succeeded":
                    # Preserve the first failure unless a later cancellation
                    # or global timeout terminates the chain.
                    if status == "succeeded":
                        status, code = outcome, exit_code
                    if step["fail_fast"]:
                        break
        except PermissionError:
            status, code = "cancelled", None
        except Exception:
            # Never replay a command after a persistence/supervision error.
            logger.exception("Could not supervise chain %s", jid)
            status, code = "failed", None
        finally:
            self._finalize(jid, active, status, code)

    def _finalize(self, jid, active, status, code):
        finished_at = time.time()
        active.finished.set()
        delay = .2
        while True:
            try:
                self.store.finish_job(jid, status, code, finished_at=finished_at)
                break
            except PermissionError:
                break  # Owner deleted.
            except Exception:
                logger.exception("Could not finalize job %s", jid)
                if self.closing:
                    break
                time.sleep(delay)
                delay = min(delay * 2, 2)
        with self.lock:
            self.active.pop(jid, None)

    def cancel(self, agent_id, token, job_id, *, touch=False):
        # All JobRunner mutations use runner -> Store ordering.
        with self.lock, self.store.lock:
            job = self.store.get_job(agent_id, token, job_id)
            if touch:
                self.store.touch_mcp(agent_id, token)
            return self._cancel(job)

    def admin_cancel(self, agent_id, job_id):
        with self.lock:
            return self._cancel(self.store.admin_get_job(agent_id, job_id))

    def _cancel(self, job):
        active = self.active.get(job["job_id"])
        if active and not active.finished.is_set() and job["status"] == "running":
            active.cancel.set()
            return {**job, "cancellation_requested": True}
        return {**job, "cancellation_requested": False}

    def delete_owner(self, agent_id):
        # Serialize deletion with registration, so no new job for a deleted
        # identity can escape the cancellation pass.
        with self.lock:
            result = self.store.delete_agent(agent_id)
            for active in self.active.values():
                if active.owner == agent_id:
                    active.cancel.set()
            return result

    def close(self):
        with self.lock:
            self.closing = True
            jobs = list(self.active.values())
            for job in jobs:
                job.cancel.set()
        for job in jobs:
            if job.thread:
                job.thread.join()
