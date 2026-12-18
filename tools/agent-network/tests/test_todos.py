from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import sqlite3
import unittest

from agent_network.store import Store
from agent_network.server import Config, create_app
from fastapi.testclient import TestClient
from auth_helpers import basic_headers


class TodoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "todos.db"
        self.store = Store(self.path)
        self.a = self.register("alpha")
        self.b = self.register("beta")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def register(self, name):
        result = self.store.register(name, "test", "other")
        return result["agent"]["agent_id"], result["token"]

    def start(self):
        self.store.update_task(*self.a, "Implement", "working")

    def add(self, *items):
        return self.store.add_todo(*self.a, list(items))["items"]

    def test_lifecycle_and_task_guard(self):
        with self.assertRaises(ValueError):
            self.add({"title": "test"})
        self.start()
        items = self.add({"title":"Code","description":"src/path.py"},
                         {"title":"Review","description":"https://example.com/spec"})
        one,two = [x["todo_id"] for x in items]
        with self.assertRaises(ValueError):
            self.store.update_task(*self.a,"Implement","done")
        with self.assertRaises(ValueError):
            self.store.update_task(*self.a,"Other","working")
        self.store.update_task(*self.a,"Implement v2","working",rename_current=True)
        self.assertEqual(self.store.list_todos(*self.a)["total"],2)
        updated=self.store.update_todo(*self.a,one,description="new")
        self.assertEqual(updated["title"],"Code")
        self.assertEqual(updated["description"],"new")
        done=self.store.complete_todo(*self.a,one)
        self.assertEqual(done,self.store.complete_todo(*self.a,one))
        self.assertEqual(self.store.list_todos(*self.a)["done"],1)
        self.store.complete_todo(*self.a,one,False)
        self.assertEqual(self.store.list_todos(*self.a)["done"],0)
        self.store.complete_todo(*self.a,one)
        self.store.remove_todo(*self.a,two)
        self.store.update_task(*self.a,"Implement v2","done")
        self.assertEqual(self.store.list_todos(*self.a)["done"],1)
        with self.assertRaises(ValueError):
            self.store.complete_todo(*self.a,one,False)
        self.store.update_task(*self.a,"Implement v2","working")
        self.assertEqual(self.store.list_todos(*self.a)["items"],[])
        with self.assertRaises(ValueError):
            self.store.complete_todo(*self.a,one)

    def test_persistence_and_owner_isolation(self):
        self.start()
        item=self.add({"title":"Private","description":"Private path"})[0]
        tid=item["todo_id"]
        self.assertEqual(self.store.list_todos(*self.b)["items"],[])
        for fn,args in [(self.store.complete_todo,(tid,)),(self.store.update_todo,(tid,"no")),
                        (self.store.remove_todo,(tid,))]:
            with self.assertRaises(ValueError):
                fn(*self.b,*args)
        with self.assertRaises(PermissionError):
            self.store.list_todos(self.a[0],"bad")
        self.store.update_task(*self.a,"Implement","blocked")
        self.store.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.list_todos(*self.a)["items"],[item])
        hud=self.store.agent_hud_snapshot(*self.a)
        self.assertEqual(hud["agents"][0]["todos"],[item])
        self.assertNotIn("Private path",str(self.store.agent_hud_snapshot(*self.b)))
        self.assertNotIn("Private path",str(self.store.agents(requester_id=self.b[0])))
        self.assertEqual(next(x for x in self.store.dashboard_snapshot()["agents"] if x["agent_id"]==self.a[0])["todos"],[item])
        self.store.update_task(*self.a,"Implement","failed")
        self.assertEqual(self.store.list_todos(*self.a)["items"],[item])
        self.store.delete_agent(self.a[0])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM agent_todos").fetchone()[0],0)

    def test_validation_atomic_batch_and_cap(self):
        self.start()
        for items in [[],[{"title":"ok"},{"title":" "}],[{"title":"x","extra":"x"}],
                      [{"title":"x","description":"a"*1001}],[{"title":"x"*201}]]:
            with self.assertRaises(ValueError):
                self.store.add_todo(*self.a,items)
        self.assertEqual(self.store.list_todos(*self.a)["total"],0)
        with ThreadPoolExecutor(max_workers=4) as pool:
            def add(n):
                try:
                    return self.store.add_todo(*self.a,[{"title":str(n)}]*32)
                except ValueError:
                    return None
            results=list(pool.map(add,range(4)))
        self.assertEqual(sum(x is not None for x in results),2)
        self.assertEqual(self.store.list_todos(*self.a)["total"],64)

    def test_nested_todo_blocking_completion_and_owner(self):
        self.start()
        parent,other=self.add({"title":"Implement"},{"title":"Review"})
        pid,oid=parent["todo_id"],other["todo_id"]
        child,sibling=self.add({"title":"Investigate","parent_id":pid},
                               {"title":"Test","parent_id":pid})
        cid,sid=child["todo_id"],sibling["todo_id"]
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["todo_id"],cid)
        with self.assertRaisesRegex(ValueError,"unfinished children"):
            self.store.complete_todo(*self.a,pid)
        with self.assertRaises(ValueError):
            self.store.remove_todo(*self.a,pid)
        with self.assertRaises(ValueError):
            self.store.update_todo(*self.a,cid,status="blocked")
        self.store.update_todo(*self.a,cid,status="blocked",block_reason="Await review")
        view=self.store.list_todos(*self.a)
        self.assertEqual(view["next_work"]["todo_id"],sid)
        self.assertEqual(view["work_tree"][1]["depth"],1)
        self.store.update_todo(*self.a,pid,status="blocked",block_reason="Dependency")
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["todo_id"],oid)
        self.store.update_todo(*self.a,pid,status="pending")
        self.store.complete_todo(*self.a,sid)
        self.store.update_todo(*self.a,cid,status="pending")
        self.store.complete_todo(*self.a,cid)
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["todo_id"],pid)
        self.store.complete_todo(*self.a,pid)
        with self.assertRaises(ValueError):
            self.store.complete_todo(*self.a,cid,False)
        with self.assertRaises(ValueError):
            self.add({"title":"Late","parent_id":pid})
        self.store.update_task(*self.b,"Foreign","working")
        with self.assertRaises(ValueError):
            self.store.add_todo(*self.b,[{"title":"No","parent_id":pid}])
        self.store.complete_todo(*self.a,oid)
        final=self.store.list_todos(*self.a)["next_work"]
        self.assertTrue(final["root"])
        self.assertEqual(final["kind"],"task")
        self.store.update_task(*self.a,"Implement","done")
        self.assertIsNone(self.store.list_todos(*self.a)["next_work"])
        self.assertEqual(self.store.list_todos(*self.a)["done"],4)

    def test_nested_tasks_with_todos_and_persistence(self):
        root=self.store.update_task(*self.a,"Root","working",description="Goal")["task_id"]
        child=self.store.update_task(*self.a,"Analysis","working",parent_id=root,
                                     description="Find cause")["task_id"]
        grand=self.store.update_task(*self.a,"Reproduce","working",parent_id=child)["task_id"]
        independent=self.store.update_task(*self.a,"Review","working",parent_id=root)["task_id"]
        todo=self.store.add_todo(*self.a,[{"title":"Run tests"}],task_id=grand)["items"][0]
        self.assertEqual(self.store.list_tasks(*self.a)["current_task_id"],root)
        self.assertEqual(self.store.get_task(*self.a,child)["parent_id"],root)
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["todo_id"],todo["todo_id"])
        with self.assertRaises(ValueError):
            self.store.update_task(*self.a,"Analysis","done",task_id=child)
        with self.assertRaises(ValueError):
            self.store.update_task(*self.a,"Root","done")
        with self.assertRaises(ValueError):
            self.store.update_task(*self.b,"Foreign","working",parent_id=root)
        self.store.update_task(*self.a,"Analysis","blocked",task_id=child)
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["task_id"],independent)
        self.store.update_task(*self.a,"Review","done",task_id=independent)
        self.assertIsNone(self.store.list_todos(*self.a)["next_work"])
        self.store.update_task(*self.a,"Analysis","working",task_id=child)
        self.store.complete_todo(*self.a,todo["todo_id"])
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["task_id"],grand)
        self.store.update_task(*self.a,"Reproduce","done",task_id=grand)
        self.store.update_task(*self.a,"Analysis","done",task_id=child)
        final=self.store.list_todos(*self.a)["next_work"]
        self.assertTrue(final["root"])
        self.assertEqual(final["task_id"],root)
        with self.assertRaises(ValueError):
            self.store.update_task(*self.a,"Reproduce","working",task_id=grand)
        self.store.update_task(*self.a,"Root","done")
        self.store.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.get_task(*self.a,child)["description"],"Find cause")
        self.assertEqual(self.store.list_todos(*self.a)["done"],1)
        self.store.update_task(*self.a,"Next","working")
        self.assertEqual(self.store.list_todos(*self.a)["tasks"][0]["task"],"Next")
        self.assertIsNotNone(self.store.get_task(*self.a,grand)["archived_at"])
        with self.assertRaises(ValueError):
            self.store.update_task(*self.a,"Analysis","working",task_id=child)
        self.store.delete_agent(self.a[0])
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])

    def test_mixed_sibling_creation_order_and_flat_legacy_completion(self):
        root=self.store.update_task(*self.a,"Root","working")["task_id"]
        child=self.store.update_task(*self.a,"Analysis","working",parent_id=root)["task_id"]
        todo=self.add({"title":"Review"})[0]["todo_id"]
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["task_id"],child)
        self.store.update_task(*self.a,"Analysis","done",task_id=child)
        self.assertEqual(self.store.list_todos(*self.a)["next_work"]["todo_id"],todo)
        self.store.complete_todo(*self.a,todo)
        self.assertTrue(self.store.list_todos(*self.a)["next_work"]["root"])
        self.store.update_task(*self.a,"Root","done")
        self.store.update_task(*self.a,"Flat","working")
        flat=self.add({"title":"One"})[0]["todo_id"]
        self.store.complete_todo(*self.a,flat)
        self.assertIsNone(self.store.list_todos(*self.a)["next_work"])

    def test_legacy_not_done_report_keeps_blocker_and_in_progress(self):
        self.start()
        item=self.add({"title":"Wait"})[0]["todo_id"]
        self.store.update_todo(*self.a,item,status="blocked",block_reason="Review")
        unchanged=self.store.complete_todo(*self.a,item,False)
        self.assertEqual((unchanged["status"],unchanged["block_reason"]),("blocked","Review"))
        self.assertIsNone(self.store.list_todos(*self.a)["next_work"])
        self.store.update_todo(*self.a,item,status="in_progress")
        self.assertEqual(self.store.complete_todo(*self.a,item,False)["status"],"in_progress")

    def test_parent_integrity_guards_also_install_on_existing_database(self):
        a=self.store.update_task(*self.a,"Private","working")["task_id"]
        b=self.store.update_task(*self.b,"Peer","working")["task_id"]
        one=self.add({"title":"Parent"})[0]["todo_id"]
        two=self.store.add_todo(*self.b,[{"title":"Peer todo"}])["items"][0]["todo_id"]
        child=self.store.update_task(*self.a,"Nested","working",parent_id=a)["task_id"]
        # Simulate a database already upgraded by the original MVP.
        with self.store.db:
            for table in ("agent_tasks","agent_todos"):
                for suffix in ("parent_insert","parent_update"):
                    self.store.db.execute(f"DROP TRIGGER {table}_{suffix}")
        self.store.close()
        self.store=Store(self.path)
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("INSERT INTO agent_tasks(seq,task_id,agent_id,task,task_status,updated_at,parent_id) "
                                  "VALUES(99,'cross',?,'Cross','working',0,?)",(self.b[0],a))
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("INSERT INTO agent_todos(todo_id,agent_id,task_id,title,created_at,parent_id) "
                                  "VALUES('cross',?,?,'Cross',0,?)",(self.b[0],b,one))
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("INSERT INTO agent_todos(todo_id,agent_id,task_id,title,created_at,parent_id) "
                                  "VALUES('cross',?,?,'Cross',0,?)",(self.a[0],child,one))
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("UPDATE agent_tasks SET parent_id=? WHERE task_id=?",(child,a))
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("UPDATE agent_todos SET parent_id=? WHERE todo_id=?",(two,one))
        self.assertEqual(self.store.get_task(*self.a,a)["subtasks"][0]["task_id"],child)
        self.store.delete_agent(self.a[0])
        self.assertEqual(list(self.store.db.execute("PRAGMA foreign_key_check")),[])

    def test_concurrent_close_and_add_cannot_leave_done_with_pending(self):
        self.start()
        def run(fn):
            try: return fn()
            except ValueError: return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            one=pool.submit(run,lambda:self.add({"title":"Later"}))
            two=pool.submit(run,lambda:self.store.update_task(*self.a,"Implement","done"))
            self.assertNotEqual(one.result() is None,two.result() is None)
        view=self.store.list_todos(*self.a)
        self.assertFalse(view["task_status"]=="done" and view["done"]<view["total"])


class TodoHttpTests(unittest.TestCase):
    def test_owner_hud_and_cli_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/"db")))
            store=app.state.store
            a=store.register("alpha","test","other")
            b=store.register("beta","test","other")
            aid,token=a["agent"]["agent_id"],a["token"]
            store.update_task(aid,token,"Task","working")
            store.add_todo(aid,token,[{"title":"Check","description":"private"}])
            with TestClient(app,base_url="http://127.0.0.1:8787") as client:
                headers=basic_headers(app)
                for who,expected in [(a,1),(b,0)]:
                    r=client.get("/api/v1/agents/hud",headers={**headers,"X-Agent-Id":who["agent"]["agent_id"],"X-Agent-Token":who["token"]})
                    self.assertEqual(r.status_code,200,r.text)
                    self.assertEqual(len(r.json()["agents"][0]["todos"]),expected)
                r=client.get("/api/v1/cli/tools",headers=headers)
                self.assertEqual(r.status_code,200,r.text)
                self.assertIn("add_todo",str(r.json()))
