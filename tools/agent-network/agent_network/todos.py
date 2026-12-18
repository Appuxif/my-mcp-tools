"""Owner-scoped active checklist; archive and events live with its task."""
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
            "SELECT t.* FROM agent_todos t JOIN agent_tasks a ON a.task_id=t.task_id "
            "WHERE t.agent_id=? AND a.archived_at IS NULL ORDER BY t.created_at,t.rowid",
            (agent_id,))]

    @staticmethod
    def _todo_item(row):
        done = row["completed_at"] is not None
        return {**{k: row[k] for k in ("todo_id", "title", "description", "created_at", "completed_at")},
                "task_id": row["task_id"],
                "parent_id": row["parent_id"] if "parent_id" in row.keys() else None,
                "status": "done" if done else (row["work_status"] if "work_status" in row.keys() else "pending"),
                "block_reason": row["block_reason"] if "block_reason" in row.keys() else "",
                "done": done}

    def _todo_view(self, agent_id):
        agent = self._agent(agent_id)
        items = self._todo_items(agent_id)
        current = self._current_task(agent_id)
        return {"task": agent["current_task"], "task_status": agent["task_status"],
                "task_id":current["task_id"] if current else None,
                "items": items, "total": len(items), "done": sum(item["done"] for item in items),
                **self._work_view(agent_id, items)}

    def _todo(self, agent_id, todo_id):
        row = self.db.execute(
            "SELECT t.* FROM agent_todos t JOIN agent_tasks a ON a.task_id=t.task_id "
            "WHERE t.agent_id=? AND t.todo_id=? AND a.archived_at IS NULL",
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
            "SELECT count(*) FROM agent_todos t JOIN agent_tasks a ON a.task_id=t.task_id "
            "WHERE t.agent_id=? AND a.archived_at IS NULL AND t.completed_at IS NULL",
            (agent_id,)).fetchone()[0]

    def list_todos(self, agent_id, token):
        with self.lock:
            self.touch_mcp(agent_id, token)
            return self._todo_view(agent_id)

    def _todo_children(self, row):
        return self.db.execute("SELECT * FROM agent_todos WHERE agent_id=? AND task_id=? AND parent_id=? "
                               "ORDER BY created_at,rowid", (row["agent_id"],row["task_id"],row["todo_id"])).fetchall()

    def _require_open_todo_branch(self, row):
        self._require_open_branch(self._task_by_id(row["agent_id"], row["task_id"]))
        parent_id = row["parent_id"]
        while parent_id:
            parent = self._todo(row["agent_id"], parent_id)
            if parent["completed_at"] is not None:
                raise ValueError("Parent TODO is completed; reopen it first")
            parent_id = parent["parent_id"]

    def add_todo(self, agent_id, token, items, task_id=None):
        with self.lock:
            self.touch_mcp(agent_id, token)
            if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
                raise ValueError("Add 1–32 TODOs at a time")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self._require_open_task(agent_id)
                if task_id is not None and (not isinstance(task_id, str) or not task_id):
                    raise ValueError("Invalid task_id")
                task = self._task_by_id(agent_id, task_id)
                self._require_open_branch(task)
                values = []
                for item in items:
                    if not isinstance(item, dict) or set(item) - {"title", "description", "parent_id"}:
                        raise ValueError("Each TODO needs title, optional description and parent_id")
                    title, desc = self._todo_text(item.get("title"), item.get("description", ""))
                    parent_id = item.get("parent_id")
                    target = task["task_id"]
                    if parent_id is not None:
                        if not isinstance(parent_id, str) or not parent_id:
                            raise ValueError("Invalid TODO parent_id")
                        parent = self._todo(agent_id, parent_id)
                        if task_id is not None and parent["task_id"] != target:
                            raise ValueError("Parent TODO belongs to another task")
                        target = parent["task_id"]
                        self._require_open_todo_branch(parent)
                        if parent["completed_at"] is not None:
                            raise ValueError("Cannot add children to a completed TODO")
                        depth, ancestor = 1, parent
                        while ancestor["parent_id"]:
                            depth += 1
                            ancestor = self._todo(agent_id, ancestor["parent_id"])
                        if depth > 8:
                            raise ValueError("Maximum TODO depth is 8")
                    values.append((target,title,desc,parent_id))
                existing = len(self._todo_items(agent_id))
                if existing + len(values) > MAX_TODOS:
                    raise ValueError("At most 64 TODOs per active task tree")
                stamp = self._conversation_now()
                ids = [str(uuid.uuid4()) for _ in values]
                self.db.executemany(
                    "INSERT INTO agent_todos(todo_id,agent_id,task_id,title,description,created_at,parent_id) VALUES(?,?,?,?,?,?,?)",
                    [(tid,agent_id,target,title,desc,stamp,parent) for tid,(target,title,desc,parent) in zip(ids,values)])
                rows = [self._todo(agent_id,tid) for tid in ids]
                for row in rows:
                    self._task_event(row["task_id"],"todo_added",{"after":self._todo_item(row)},stamp)
                    self._touch_task_record(row["task_id"],stamp)
                return {"items": [self._todo_item(row) for row in rows]}

    def update_todo(self, agent_id, token, todo_id, title=None, description=None,
                    status=None, block_reason=None, *, _reopen_only=False):
        with self.lock:
            self.touch_mcp(agent_id, token)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self._todo(agent_id,todo_id)
                # A legacy idempotent "not done" report must not silently
                # unblock or reset an already unfinished item. Test inside
                # the same mutation transaction, not in a separate read.
                if _reopen_only and row["completed_at"] is None:
                    return self._todo_item(row)
                title,description = self._todo_text(
                    row["title"] if title is None else title,
                    row["description"] if description is None else description)
                old_status = self._todo_item(row)["status"]
                status = old_status if status is None else status
                if status not in ("pending","in_progress","blocked","done"):
                    raise ValueError("Invalid TODO status")
                if block_reason is not None and (not isinstance(block_reason,str) or len(block_reason)>1000):
                    raise ValueError("Invalid TODO block reason")
                reason = (row["block_reason"] if block_reason is None else block_reason.strip()) if status == "blocked" else ""
                if status == "blocked" and not reason:
                    raise ValueError("Blocked TODO requires block_reason")
                if (title,description,status,reason)==(row["title"],row["description"],old_status,row["block_reason"]):
                    return self._todo_item(row)
                if status != old_status:
                    self._require_open_todo_branch(row)
                if status == "done" and any(c["completed_at"] is None for c in self._todo_children(row)):
                    raise ValueError("Cannot complete TODO with unfinished children")
                stamp = self._conversation_now()
                completed = (row["completed_at"] if row["completed_at"] is not None else stamp) if status == "done" else None
                self.db.execute("UPDATE agent_todos SET title=?,description=?,work_status=?,block_reason=?,completed_at=? WHERE todo_id=?",
                                (title,description,"pending" if status=="done" else status,reason,completed,todo_id))
                result = self._todo(agent_id,todo_id)
                event = ("todo_completed" if status=="done" and old_status!="done" else
                         "todo_reopened" if old_status=="done" and status!="done" else "todo_updated")
                self._record_todo_change(row,result,event,stamp)
                return self._todo_item(result)

    def complete_todo(self, agent_id, token, todo_id, done=True):
        if not isinstance(done,bool):
            raise ValueError("done must be boolean")
        return self.update_todo(agent_id,token,todo_id,status="done" if done else "pending",
                                _reopen_only=not done)

    def _work_view(self, agent_id, items=None):
        """Ordered, owner-scoped tree and first executable node; never infer a blocker is resolved."""
        tasks = [self._task_item(row) for row in self._active_tasks(agent_id)]
        items = self._todo_items(agent_id) if items is None else items
        tree, actionable = [], []
        by_task, by_parent, children = {}, {}, {}
        for todo in items:
            if todo["parent_id"]:
                by_parent.setdefault((todo["task_id"],todo["parent_id"]), []).append(todo)
            else:
                by_task.setdefault(todo["task_id"], []).append(todo)
        for task in tasks:
            children.setdefault(task["parent_id"], []).append(task)

        def walk_todo(todo, depth, allowed):
            status = todo["status"]
            node = dict(todo, kind="todo", depth=depth)
            tree.append(node)
            allowed = allowed and status in ("pending","in_progress")
            kids = by_parent.get((todo["task_id"],todo["todo_id"]), [])
            for kid in kids:
                walk_todo(kid, depth+1, allowed)
            if allowed and all(k["done"] for k in kids):
                actionable.append(node)

        def walk_task(task, depth, allowed, root=False):
            status = task["task_status"]
            node = dict(task, kind="task", title=task["task"], status=status,
                        done=status=="done", depth=depth)
            if not root:
                tree.append(node)
            allowed = allowed and status in ("idle","working")
            todos = by_task.get(task["task_id"], [])
            kids = children.get(task["task_id"], [])
            # Sibling Tasks and TODOs share the same creation-time order;
            # stable sorting retains the order of batches and Task sequences.
            siblings = [(todo,walk_todo) for todo in todos] + [(kid,walk_task) for kid in kids]
            for child, walk in sorted(siblings, key=lambda pair: pair[0]["created_at"] or 0):
                walk(child, depth+(not root), allowed)
            # Finalize nested work as well as its leaves. Flat root-only
            # checklists retain the legacy rule (no wake after all TODOs done).
            nested = bool(kids or any(t["parent_id"] for t in items))
            if (not root or nested) and allowed and all(t["done"] for t in todos) and all(
                    k["task_status"]=="done" for k in kids):
                actionable.append(dict(node, root=True) if root else node)

        for root in children.get(None, []):
            walk_task(root, 0, True, root=True)
        return {"tasks": tasks, "work_tree": tree, "next_work": actionable[0] if actionable else None}

    def remove_todo(self, agent_id, token, todo_id):
        with self.lock:
            self.touch_mcp(agent_id, token)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self._todo(agent_id,todo_id)
                if self._todo_children(row):
                    raise ValueError("Remove child TODOs first")
                stamp = self._conversation_now()
                self.db.execute("DELETE FROM agent_todos WHERE todo_id=?",(todo_id,))
                self._task_event(row["task_id"],"todo_removed",
                                 {"before":self._todo_item(row),"after":None},stamp)
                self._touch_task_record(row["task_id"],stamp)
                return {"todo_id":todo_id,"removed":True}

    def _touch_task_record(self, task_id, stamp):
        self.db.execute("UPDATE agent_tasks SET updated_at=? WHERE task_id=?",(stamp,task_id))

    def _record_todo_change(self, before, after, event, stamp):
        task_id = before["task_id"]
        self._task_event(task_id,event,{"before":self._todo_item(before),
                                        "after":self._todo_item(after)},stamp)
        self._touch_task_record(task_id,stamp)
