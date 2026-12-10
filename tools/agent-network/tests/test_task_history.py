from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_network.store import Store


class TaskHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "history.db"
        self.store = Store(self.path)
        self.a = self.register("alpha")
        self.b = self.register("beta")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def register(self, name):
        r = self.store.register(name, "test", "other")
        return r["agent"]["agent_id"], r["token"]

    def task(self, title="Implement", status="working", **kwargs):
        return self.store.update_task(*self.a, title, status, **kwargs)["task_id"]

    def add(self, *items):
        return self.store.add_todo(*self.a, list(items))["items"]

    def events(self, tid, **kwargs):
        return self.store.get_task_history(*self.a, tid, **kwargs)["items"]

    def test_empty_task_rename_and_terminal_report(self):
        self.assertEqual(self.store.list_tasks(*self.a),
                         {"items": [], "current_task_id": None,
                          "has_more": False, "next_before": None})
        self.assertIsNone(self.store.list_todos(*self.a)["task_id"])
        self.assertIsNone(self.task(" \t\n ", "idle"))
        with self.assertRaisesRegex(ValueError, "Task not found"):
            self.store.get_task(*self.a)
        tid = self.task()
        self.assertEqual(self.task(), tid)
        self.assertEqual(self.task("Refined", "blocked", rename_current=True), tid)
        self.assertEqual(self.task("Refined", "working"), tid)
        item = self.add({"title":"Tests","description":"Run regression"})[0]
        with self.assertRaisesRegex(ValueError, "unfinished TODO"):
            self.task("All tests pass", "done")
        self.assertEqual(self.store.list_tasks(*self.a)["current_task_id"], tid)
        self.store.complete_todo(*self.a, item["todo_id"])
        self.assertEqual(self.task("All tests pass", "done"), tid)
        completed = self.store.get_task(*self.a)
        self.assertEqual((completed["task"], completed["task_status"], completed["done"]),
                         ("All tests pass", "done", 1))
        self.assertIsNotNone(completed["finished_at"])
        self.assertEqual(self.task("All tests pass", "done"), tid)
        self.assertEqual(self.store.get_task(*self.a)["finished_at"], completed["finished_at"])
        events = self.events(tid)
        self.assertEqual([e["event"] for e in events],
                         ["task_created", "task_updated", "task_updated", "todo_added",
                          "todo_completed", "task_updated"])
        self.assertEqual(events[1]["data"]["before"]["task"], "Implement")
        self.assertEqual(events[-1]["data"]["after"]["task"], "All tests pass")
        next_id = self.task("All tests pass", "working")
        self.assertNotEqual(next_id, tid)
        archived = self.store.get_task(*self.a, tid)
        self.assertFalse(archived["current"])
        self.assertEqual(archived["todos"], completed["todos"])
        self.assertIsNotNone(archived["archived_at"])
        self.assertEqual(archived["finished_at"], completed["finished_at"])
        self.assertEqual(self.events(tid)[-1]["event"], "task_archived")
        self.assertEqual(self.store.list_todos(*self.a)["items"], [])
        self.assertEqual(self.store.list_todos(*self.a)["task_id"], next_id)
        with self.assertRaisesRegex(ValueError, "TODO not found"):
            self.store.update_todo(*self.a, item["todo_id"], title="Must not change")
        self.assertIsNone(self.task("", "done"))
        closed = self.store.get_task(*self.a, next_id)
        self.assertEqual(closed["task_status"], "done")
        self.assertFalse(closed["current"])
        self.assertIsNone(self.store.list_tasks(*self.a)["current_task_id"])

    def test_todo_events_and_deleted_items(self):
        tid = self.task()
        item = self.add({"title":"Initial","description":"old"})[0]
        item_id = item["todo_id"]
        self.store.update_todo(*self.a,item_id,description="old")
        self.store.update_todo(*self.a,item_id,title="Updated",description="new")
        self.store.complete_todo(*self.a,item_id)
        self.store.complete_todo(*self.a,item_id)
        self.store.complete_todo(*self.a,item_id,False)
        self.store.complete_todo(*self.a,item_id,False)
        self.store.remove_todo(*self.a,item_id)
        self.assertEqual(self.store.get_task(*self.a,tid)["todos"], [])
        history = self.events(tid)
        self.assertEqual([e["event"] for e in history],
                         ["task_created","todo_added","todo_updated",
                          "todo_completed","todo_reopened","todo_removed"])
        self.assertEqual([e["seq"] for e in history], list(range(1,7)))
        change = history[2]["data"]
        self.assertEqual(change["before"],item)
        self.assertEqual(change["after"]["description"],"new")
        self.assertTrue(history[3]["data"]["after"]["done"])
        self.assertFalse(history[4]["data"]["after"]["done"])
        self.assertEqual(history[5]["data"]["before"]["todo_id"], item_id)
        self.assertIsNone(history[5]["data"]["after"])
        self.task("New task")
        self.assertEqual(self.events(tid)[-2]["data"]["before"]["title"],"Updated")

    def test_failed_and_abandoned_task_states(self):
        tid = self.task()
        item_id = self.add({"title":"Unfinished"})[0]["todo_id"]
        self.assertEqual(self.task("Implement","failed"),tid)
        failed = self.store.get_task(*self.a)
        self.assertIsNotNone(failed["finished_at"])
        self.assertEqual(failed["total"],1)
        with self.assertRaisesRegex(ValueError,"unfinished TODO"):
            self.task("Replacement")
        self.assertEqual(self.task("Implement","working"),tid)
        self.assertIsNone(self.store.get_task(*self.a)["finished_at"])
        self.store.remove_todo(*self.a,item_id)
        new = self.task("Replacement")
        self.assertNotEqual(tid,new)
        old = self.store.get_task(*self.a,tid)
        self.assertEqual(old["task_status"],"working")
        self.assertFalse(old["current"])
        self.assertIsNone(old["finished_at"])

    def test_owner_isolation_pagination_and_independent_sequences(self):
        foreign = self.store.update_task(*self.b,"Peer work","working")["task_id"]
        self.store.add_todo(*self.b,[{"title":"secret peer detail"}])
        ids = [self.task(f"Task {i}") for i in range(6)]
        self.assertEqual(self.store.list_tasks(*self.a)["items"][0]["seq"],6)
        p1 = self.store.list_tasks(*self.a,limit=2)
        self.assertEqual([x["task_id"] for x in p1["items"]],ids[-2:][::-1])
        newest = self.task("New since page")
        p2 = self.store.list_tasks(*self.a,before=p1["next_before"],limit=2)
        self.assertEqual([x["task_id"] for x in p2["items"]],ids[2:4][::-1])
        p3 = self.store.list_tasks(*self.a,before=p2["next_before"],limit=2)
        self.assertEqual([x["task_id"] for x in p3["items"]],ids[:2][::-1])
        self.assertFalse(p3["has_more"])
        self.assertIsNone(p3["next_before"])
        self.assertEqual(p3["current_task_id"],newest)
        self.assertEqual(self.store.list_tasks(*self.b)["items"][0]["seq"],1)
        for fn,args in [(self.store.get_task,(foreign,)),
                        (self.store.get_task_history,(foreign,)),
                        (self.store.get_task,(str("absent"),))]:
            with self.assertRaisesRegex(ValueError,"Task not found"):
                fn(*self.a,*args)
        for fn,args in [(self.store.list_tasks,()),(self.store.get_task,(newest,)),
                        (self.store.get_task_history,(newest,))]:
            with self.assertRaises(PermissionError):
                fn(self.a[0],self.b[1],*args)
        self.assertNotIn("secret peer detail",str(self.store.list_tasks(*self.a)))
        for i in range(6):
            self.task("New since page", "working" if i%2 else "blocked")
        latest = self.store.get_task_history(*self.a,newest,limit=2)
        self.assertEqual([e["seq"] for e in latest["items"]],[6,7])
        older = self.store.get_task_history(*self.a,newest,before=latest["next_before"],limit=3)
        self.assertEqual([e["seq"] for e in older["items"]],[3,4,5])
        oldest = self.store.get_task_history(*self.a,newest,before=older["next_before"],limit=5)
        self.assertEqual([e["seq"] for e in oldest["items"]],[1,2])
        self.assertFalse(oldest["has_more"])
        after = self.store.get_task_history(*self.a,newest,after=2,limit=3)
        self.assertEqual([e["seq"] for e in after["items"]],[3,4,5])
        self.assertEqual(after["next_after"],5)
        self.assertTrue(after["has_more"])
        self.assertEqual(self.store.get_task_history(*self.a,newest,after=7)["items"],[])
        for args in ({"limit":0},{"limit":51},{"limit":True},{"before":-1},
                     {"before":2**63},{"before":3,"after":1},{"after":False}):
            with self.assertRaises(ValueError):
                self.store.get_task_history(*self.a,newest,**args)
        with self.assertRaisesRegex(ValueError,"Task ID required"):
            self.store.get_task_history(*self.a,"")

    def test_atomic_rollback_and_concurrent_event_sequences(self):
        tid = self.task()
        with patch.object(self.store,"_task_event",side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                self.add({"title":"Rolled back"})
            with self.assertRaises(RuntimeError):
                self.task("Another task")
        self.assertEqual(self.store.get_task(*self.a)["task_id"],tid)
        self.assertEqual(self.store.get_task(*self.a)["todos"],[])
        self.assertEqual(len(self.events(tid)),1)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda i:self.add({"title":str(i)})[0],range(32)))
        self.assertEqual(len({r["todo_id"] for r in results}),32)
        self.assertEqual([e["seq"] for e in self.events(tid,limit=50)],list(range(1,34)))
        item = results[0]
        with patch.object(self.store,"_task_event",side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                self.store.complete_todo(*self.a,item["todo_id"])
            with self.assertRaises(RuntimeError):
                self.store.remove_todo(*self.a,item["todo_id"])
        self.assertIn(item,self.store.get_task(*self.a)["todos"])
        self.assertEqual(len(self.events(tid,limit=50)),33)
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])

    def test_persistence_no_ttl_current_only_views_and_delete_cascade(self):
        tid = self.task("Historical")
        item = self.add({"title":"Historical private TODO"})[0]
        self.store.complete_todo(*self.a,item["todo_id"])
        self.task("Historical","done")
        current = self.task("Current")
        self.add({"title":"Current TODO"})
        # History is unaffected by all ordinary retention maintenance.
        future=time.time()+90*86400
        self.store.prune_messages(at=future)
        self.store.prune_notes(at=future)
        self.store.prune_channels(at=future)
        self.store.maintain_storage()
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get_task(*self.a)["task_id"],current)
        self.assertEqual(self.store.get_task(*self.a,tid)["done"],1)
        self.assertEqual(len(self.events(tid)),5)
        self.assertNotIn("Historical private TODO",str(self.store.agent_hud_snapshot(*self.a)))
        self.assertNotIn("Historical private TODO",str(self.store.dashboard_snapshot()))
        self.assertNotIn("Historical private TODO",str(self.store.agents(requester_id=self.b[0])))
        self.store.delete_agent(self.a[0])
        for table in ("agent_tasks","agent_task_events","agent_todos"):
            self.assertEqual(self.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0],0)
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])

    def test_chat_migration_recovers_changes_after_saved_context(self):
        r=self.store.register("migrating","developer","chatgpt")
        aid=r["agent"]["agent_id"]
        old_url="https://chatgpt.com/c/old"
        new_url="https://chatgpt.com/c/new"
        old=self.store.issue_chat_token(aid,old_url)
        auth=(aid,old["token"])
        tid=self.store.update_task(*auth,"Build","working")["task_id"]
        todo=self.store.add_todo(*auth,[{"title":"Code"}])["items"][0]
        checkpoint=self.store.save_context(*auth,"Still writing code")
        self.store.complete_todo(*auth,todo["todo_id"])
        self.store.add_todo(*auth,[{"title":"Review"}])
        staged=self.store.prepare_chat_transfer(aid,old["token_id"],old_url,new_url)
        with self.assertRaises(PermissionError):
            self.store.get_task(aid,staged["token"],tid)
        self.store.commit_chat_transfer(aid,staged["transfer_id"])
        with self.assertRaises(PermissionError):
            self.store.list_tasks(*auth)
        restored=(aid,staged["token"])
        self.assertEqual(self.store.read_context(*restored)["context"],"Still writing code")
        task=self.store.get_task(*restored)
        self.assertEqual(task["task_id"],tid)
        self.assertEqual((task["total"],task["done"]),(2,1))
        self.assertGreaterEqual(task["updated_at"],checkpoint["updated_at"])
        self.assertEqual(self.store.get_task_history(*restored,tid)["items"][-1]["data"]["after"]["title"],"Review")

    def test_legacy_schema_migration_transaction_and_idempotence(self):
        self.store.close()
        # Reproduce the exact pre-history checklist schema, retaining legacy
        # agent data and timestamps. A failed migration must leave it intact.
        db=sqlite3.connect(self.path)
        with db:
            db.execute("DROP TABLE agent_todos")
            db.execute("DROP TABLE agent_task_events")
            db.execute("DROP TABLE agent_tasks")
            db.execute("DELETE FROM migrations WHERE name='task_history_v1'")
            db.execute("""CREATE TABLE agent_todos (
                todo_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL, completed_at REAL)""")
            db.execute("CREATE INDEX agent_todos_owner ON agent_todos(agent_id,created_at)")
            db.execute("UPDATE agents SET current_task='Legacy task',task_status='blocked' WHERE agent_id=?",(self.a[0],))
            db.execute("INSERT INTO agent_todos VALUES(?,?,?,?,?,?)",
                       ("old-done",self.a[0],"Done","preserved",10.,20.))
            db.execute("INSERT INTO agent_todos VALUES(?,?,?,?,?,?)",
                       ("old-open",self.a[0],"Open","path",30.,None))
        db.close()
        with patch.object(Store,"_task_event",side_effect=RuntimeError("migration failure")):
            with self.assertRaisesRegex(RuntimeError,"migration failure"):
                Store(self.path)
        db=sqlite3.connect(self.path)
        self.assertEqual(db.execute("SELECT count(*) FROM agent_todos").fetchone()[0],2)
        self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='agent_todos_v2'").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM migrations WHERE name='task_history_v1'").fetchone())
        db.close()
        self.store=Store(self.path)
        migrated=self.store.get_task(*self.a)
        tid=migrated["task_id"]
        self.assertTrue(migrated["imported"])
        self.assertIsNone(migrated["created_at"])
        self.assertIsNone(migrated["finished_at"])
        self.assertEqual(migrated["task_status"],"blocked")
        self.assertEqual([x["todo_id"] for x in migrated["todos"]],["old-done","old-open"])
        self.assertEqual(migrated["todos"][0]["completed_at"],20.)
        self.assertEqual([e["event"] for e in self.events(tid)],["task_imported","todo_imported","todo_imported"])
        self.assertEqual(self.store.list_tasks(*self.b)["items"],[])
        self.store.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.get_task(*self.a),migrated)
        self.assertEqual(len(self.events(tid)),3)
        self.store.complete_todo(*self.a,"old-open")
        self.task("Legacy task","done")
        self.task("Next")
        self.assertEqual(self.store.get_task(*self.a,tid)["done"],2)
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])


if __name__ == "__main__":
    unittest.main()
