"""Durable owner-only task records and transactional task/TODO history."""
from __future__ import annotations

import json
import uuid

TERMINAL_TASK_STATES = ("done", "failed")
MAX_HISTORY_PAGE = 50


class TasksMixin:
    def _init_tasks(self):
        """Upgrade only the current known state; never invent pre-upgrade history."""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_tasks (
                seq INTEGER NOT NULL,
                task_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                task TEXT NOT NULL,
                task_status TEXT NOT NULL,
                created_at REAL,
                updated_at REAL NOT NULL,
                finished_at REAL,
                archived_at REAL,
                imported INTEGER NOT NULL DEFAULT 0,
                UNIQUE(task_id,agent_id),
                UNIQUE(agent_id,seq)
            )""")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS agent_tasks_current "
                            "ON agent_tasks(agent_id) WHERE archived_at IS NULL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_task_events (
                seq INTEGER NOT NULL,
                task_id TEXT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
                event TEXT NOT NULL,
                created_at REAL NOT NULL,
                data_json TEXT NOT NULL,
                PRIMARY KEY(task_id,seq)
            )""")
            if self.db.execute("SELECT 1 FROM migrations WHERE name='task_history_v1'").fetchone():
                return
            # Rebuild the small current-checklist table to enforce task and
            # owner identity together, including after direct SQLite writes.
            self.db.execute("""CREATE TABLE agent_todos_v2 (
                todo_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                task_id TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                completed_at REAL,
                FOREIGN KEY(task_id,agent_id) REFERENCES agent_tasks(task_id,agent_id) ON DELETE CASCADE
            )""")
            stamp = self._conversation_now()
            for agent in self.db.execute(
                "SELECT agent_id,current_task,task_status,EXISTS "
                "(SELECT 1 FROM agent_todos t WHERE t.agent_id=agents.agent_id) AS has_todos "
                "FROM agents"
            ).fetchall():
                if not agent["current_task"].strip() and not agent["has_todos"]:
                    continue
                aid = agent["agent_id"]
                tid = self._create_task(aid, agent["current_task"], agent["task_status"], stamp, imported=True)
                self.db.execute(
                    "INSERT INTO agent_todos_v2(todo_id,agent_id,task_id,title,description,created_at,completed_at) "
                    "SELECT todo_id,agent_id,?,title,description,created_at,completed_at "
                    "FROM agent_todos WHERE agent_id=? ORDER BY created_at,rowid", (tid, aid))
                for row in self.db.execute("SELECT * FROM agent_todos_v2 WHERE task_id=? ORDER BY created_at,rowid", (tid,)):
                    self._task_event(tid, "todo_imported", {"after": self._todo_item(row)}, stamp)
            self.db.execute("DROP TABLE agent_todos")
            self.db.execute("ALTER TABLE agent_todos_v2 RENAME TO agent_todos")
            self.db.execute("CREATE INDEX agent_todos_task ON agent_todos(task_id,created_at)")
            self.db.execute("CREATE INDEX agent_todos_owner ON agent_todos(agent_id,task_id)")
            self.db.execute("INSERT INTO migrations(name) VALUES('task_history_v1')")

    @staticmethod
    def _task_item(row):
        result = {key: row[key] for key in ("seq", "task_id", "task", "task_status", "created_at",
                                           "updated_at", "finished_at", "archived_at")}
        result["imported"] = bool(row["imported"])
        result["current"] = row["archived_at"] is None
        return result

    def _task_event(self, task_id, event, data, stamp):
        self.db.execute(
            "INSERT INTO agent_task_events(task_id,seq,event,created_at,data_json) "
            "VALUES(?,(SELECT coalesce(max(seq),0)+1 FROM agent_task_events WHERE task_id=?),?,?,?)",
            (task_id,task_id,event,stamp,json.dumps(data,ensure_ascii=False,separators=(",",":"))))

    def _current_task(self, agent_id):
        return self.db.execute("SELECT * FROM agent_tasks WHERE agent_id=? AND archived_at IS NULL",
                               (agent_id,)).fetchone()

    def _task_by_id(self, agent_id, task_id):
        row = (self.db.execute("SELECT * FROM agent_tasks WHERE agent_id=? AND task_id=?",
                               (agent_id,task_id)).fetchone() if task_id else self._current_task(agent_id))
        if row is None:
            raise ValueError("Task not found")
        return row

    def _create_task(self, agent_id, task, status, stamp, *, imported=False):
        task_id = str(uuid.uuid4())
        self.db.execute(
            "INSERT INTO agent_tasks(task_id,agent_id,seq,task,task_status,created_at,updated_at,finished_at,imported) "
            "VALUES(?,?,(SELECT coalesce(max(seq),0)+1 FROM agent_tasks WHERE agent_id=?),?,?,?,?,?,?)",
            (task_id,agent_id,agent_id,task,status,None if imported else stamp,stamp,
             stamp if not imported and status in TERMINAL_TASK_STATES else None,int(imported)))
        self._task_event(task_id,"task_imported" if imported else "task_created",
                         {"after": self._task_item(self._task_by_id(agent_id,task_id))},stamp)
        return task_id

    def _change_task(self, row, task, status, stamp):
        if task == row["task"] and status == row["task_status"]:
            return
        if status not in TERMINAL_TASK_STATES:
            finished = None
        elif status == row["task_status"]:
            finished = row["finished_at"]
        else:
            finished = stamp
        self.db.execute("UPDATE agent_tasks SET task=?,task_status=?,updated_at=?,finished_at=? WHERE task_id=?",
                        (task,status,stamp,finished,row["task_id"]))
        self._task_event(row["task_id"],"task_updated",
                         {"before":self._task_item(row),
                          "after":self._task_item(self._task_by_id(row["agent_id"],row["task_id"]))},stamp)

    def _archive_task(self, row, stamp):
        self.db.execute("UPDATE agent_tasks SET archived_at=?,updated_at=? WHERE task_id=?",
                        (stamp,stamp,row["task_id"]))
        self._task_event(row["task_id"],"task_archived",
                         {"before":self._task_item(row),
                          "after":self._task_item(self._task_by_id(row["agent_id"],row["task_id"]))},stamp)

    def _transition_task(self, agent_id, task, status, rename_current):
        """Current-task mirror and archive transition, inside caller's transaction."""
        old = self._agent(agent_id)
        current = self._current_task(agent_id)
        pending = self._pending_todos(agent_id)
        changed = task != old["current_task"]
        if status == "done" and pending:
            raise ValueError(f"Cannot complete task: {pending} unfinished TODO(s)")
        if rename_current:
            if not task.strip() or not old["current_task"].strip() or old["task_status"] == "done":
                raise ValueError("Only an unfinished named task can be renamed")
        elif changed and pending:
            raise ValueError("Current task has unfinished TODOs; finish/remove them or use rename_current")
        stamp = self._conversation_now()
        # Keep completion reports attached to the work that actually ran,
        # including clients that supply a final summary instead of its title.
        terminal_report = (current is not None and old["task_status"] not in TERMINAL_TASK_STATES
                           and status in TERMINAL_TASK_STATES)
        if terminal_report and not task.strip():
            # A blank terminal report clears the current pointer, but records
            # the outcome against the old named task before archiving it.
            self._change_task(current,current["task"],status,stamp)
            current = self._task_by_id(agent_id,current["task_id"])
        replace = not rename_current and not terminal_report and (
            changed or (old["task_status"] == "done" and status != "done"))
        if current is not None and (replace or not task.strip()):
            self._archive_task(current,stamp)
            current = None
        if task.strip():
            if current is None:
                self._create_task(agent_id,task,status,stamp)
            else:
                self._change_task(current,task,status,stamp)

    @staticmethod
    def _history_page_args(before, after, limit):
        if type(limit) is not int or not 1 <= limit <= MAX_HISTORY_PAGE:
            raise ValueError("History limit must be 1–50")
        if before is not None and after is not None:
            raise ValueError("Specify before or after, not both")
        for cursor in (before,after):
            if cursor is not None and (type(cursor) is not int or not 0 <= cursor < 2**63):
                raise ValueError("Invalid history cursor")

    def list_tasks(self, agent_id, token, before=None, limit=20):
        """Newest-created first; exclusive sequence cursor, not an offset."""
        with self.lock:
            self.touch_mcp(agent_id,token)
            self._history_page_args(before,None,limit)
            sql = "SELECT * FROM agent_tasks WHERE agent_id=?"
            args = [agent_id]
            if before is not None:
                sql += " AND seq<?"
                args.append(before)
            rows = self.db.execute(sql+" ORDER BY seq DESC LIMIT ?", (*args,limit+1)).fetchall()
            items = []
            for row in rows[:limit]:
                counts = self.db.execute(
                    "SELECT count(*) AS total,count(completed_at) AS done FROM agent_todos "
                    "WHERE task_id=?", (row["task_id"],)).fetchone()
                items.append({**self._task_item(row), "total":counts["total"], "done":counts["done"]})
            current = self._current_task(agent_id)
            more = len(rows)>limit
            return {"items":items,"current_task_id":current["task_id"] if current else None,
                    "has_more":more,"next_before":items[-1]["seq"] if more else None}

    def get_task(self, agent_id, token, task_id=""):
        """Read its complete retained checklist; removed items remain in history."""
        with self.lock:
            self.touch_mcp(agent_id,token)
            row = self._task_by_id(agent_id,task_id)
            items = [self._todo_item(t) for t in self.db.execute(
                "SELECT * FROM agent_todos WHERE task_id=? ORDER BY created_at,rowid", (row["task_id"],))]
            return {**self._task_item(row),"todos":items,"total":len(items),
                    "done":sum(t["done"] for t in items)}

    def get_task_history(self, agent_id, token, task_id, before=None, after=None, limit=30):
        with self.lock:
            self.touch_mcp(agent_id,token)
            self._history_page_args(before,after,limit)
            if not isinstance(task_id,str) or not task_id:
                raise ValueError("Task ID required")
            row = self._task_by_id(agent_id,task_id)
            sql = "SELECT * FROM agent_task_events WHERE task_id=?"
            args = [row["task_id"]]
            if before is not None:
                sql += " AND seq<?";args.append(before)
            elif after is not None:
                sql += " AND seq>?";args.append(after)
            order = "ASC" if after is not None else "DESC"
            rows = self.db.execute(sql+" ORDER BY seq "+order+" LIMIT ?",(*args,limit+1)).fetchall()
            more = len(rows)>limit
            page = rows[:limit]
            if after is None:
                page.reverse()
            items = [{"seq":r["seq"],"event":r["event"],"created_at":r["created_at"],
                      "data":json.loads(r["data_json"])} for r in page]
            return {"task_id":row["task_id"],"items":items,"has_more":more,
                    "next_before":items[0]["seq"] if more and after is None else None,
                    "next_after":items[-1]["seq"] if items else after}
