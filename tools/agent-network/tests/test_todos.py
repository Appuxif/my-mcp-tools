from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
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
