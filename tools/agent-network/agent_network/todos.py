"""Owner-scoped checklist for the existing current_task, not a task scheduler."""
from __future__ import annotations

import uuid

MAX_TODOS = 64
MAX_BATCH = 32
MAX_TITLE = 200
MAX_DESCRIPTION = 1000


class TodosMixin:
    def _init_todos(self):
        with self.lock, self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_todos (
                todo_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                completed_at REAL
            )""")
            self.db.execute("CREATE INDEX IF NOT EXISTS agent_todos_owner ON agent_todos(agent_id,created_at)")

    def _todo_items(self, agent_id):
        return [self._todo_item(row) for row in self.db.execute(
            "SELECT * FROM agent_todos WHERE agent_id=? ORDER BY created_at,rowid",
            (agent_id,))]

    @staticmethod
    def _todo_item(row):
        return {**{k: row[k] for k in ("todo_id", "title", "description", "created_at", "completed_at")},
                "done": row["completed_at"] is not None}

    def _todo_view(self, agent_id):
        agent = self._agent(agent_id)
        items = self._todo_items(agent_id)
        return {"task": agent["current_task"], "task_status": agent["task_status"],
                "items": items, "total": len(items), "done": sum(item["done"] for item in items)}

    def _todo(self, agent_id, todo_id):
        row = self.db.execute(
            "SELECT * FROM agent_todos WHERE agent_id=? AND todo_id=?",
            (agent_id, todo_id)).fetchone()
        if row is None:
            raise ValueError("TODO not found")
        return row

    @staticmethod
    def _todo_text(title, description):
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
            raise ValueError("TODO title must contain 1–200 characters")
        if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
            raise ValueError("TODO description must contain at most 1000 characters")
        return title.strip(), description.strip()

    def _require_open_task(self, agent_id):
        agent = self._agent(agent_id)
        if not agent["current_task"].strip() or agent["task_status"] in ("done", "failed"):
            raise ValueError("Start or resume a current task before adding or reopening TODOs")

    def _pending_todos(self, agent_id):
        return self.db.execute(
            "SELECT count(*) FROM agent_todos WHERE agent_id=? AND completed_at IS NULL",
            (agent_id,)).fetchone()[0]

    def list_todos(self, agent_id, token):
        with self.lock:
            self.touch_mcp(agent_id, token)
            return self._todo_view(agent_id)

    def add_todo(self, agent_id, token, items):
        with self.lock:
            self.touch_mcp(agent_id, token)
            if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
                raise ValueError("Add 1–32 TODOs at a time")
            values = []
            for item in items:
                if not isinstance(item, dict) or set(item) - {"title", "description"}:
                    raise ValueError("Each TODO needs title and optional description")
                values.append(self._todo_text(item.get("title"), item.get("description", "")))
            self._require_open_task(agent_id)
            with self.db:
                existing = self.db.execute(
                    "SELECT count(*) FROM agent_todos WHERE agent_id=?", (agent_id,)).fetchone()[0]
                if existing + len(values) > MAX_TODOS:
                    raise ValueError("At most 64 TODOs per task")
                stamp = self._conversation_now()
                ids = [str(uuid.uuid4()) for _ in values]
                self.db.executemany(
                    "INSERT INTO agent_todos(todo_id,agent_id,title,description,created_at) VALUES(?,?,?,?,?)",
                    [(tid,agent_id,title,desc,stamp) for tid,(title,desc) in zip(ids,values)])
                return {"items": [self._todo_item(self._todo(agent_id,tid)) for tid in ids]}

    def update_todo(self, agent_id, token, todo_id, title=None, description=None):
        with self.lock:
            self.touch_mcp(agent_id, token)
            with self.db:
                row = self._todo(agent_id,todo_id)
                title,description = self._todo_text(
                    row["title"] if title is None else title,
                    row["description"] if description is None else description)
                self.db.execute("UPDATE agent_todos SET title=?,description=? WHERE todo_id=?",
                                (title,description,todo_id))
                return self._todo_item(self._todo(agent_id,todo_id))

    def complete_todo(self, agent_id, token, todo_id, done=True):
        with self.lock:
            self.touch_mcp(agent_id, token)
            if not isinstance(done,bool):
                raise ValueError("done must be boolean")
            with self.db:
                row = self._todo(agent_id,todo_id)
                if not done and row["completed_at"] is not None:
                    self._require_open_task(agent_id)
                if done != (row["completed_at"] is not None):
                    self.db.execute("UPDATE agent_todos SET completed_at=? WHERE todo_id=?",
                                    (self._conversation_now() if done else None,todo_id))
                return self._todo_item(self._todo(agent_id,todo_id))

    def remove_todo(self, agent_id, token, todo_id):
        with self.lock:
            self.touch_mcp(agent_id, token)
            with self.db:
                self._todo(agent_id,todo_id)
                self.db.execute("DELETE FROM agent_todos WHERE todo_id=?",(todo_id,))
                return {"todo_id":todo_id,"removed":True}

    def _transition_todos(self, agent_id, task, status, rename_current):
        """Called under Store.lock and the task-update transaction."""
        old = self._agent(agent_id)
        pending = self._pending_todos(agent_id)
        if status == "done" and pending:
            raise ValueError(f"Cannot complete task: {pending} unfinished TODO(s)")
        changed = task != old["current_task"]
        if rename_current:
            if not task.strip() or not old["current_task"].strip() or old["task_status"] == "done":
                raise ValueError("Only an unfinished named task can be renamed")
        elif changed and pending:
            raise ValueError("Current task has unfinished TODOs; finish/remove them or use rename_current")
        if not rename_current and (changed or
                (old["task_status"] == "done" and status != "done")):
            self.db.execute("DELETE FROM agent_todos WHERE agent_id=?",(agent_id,))
