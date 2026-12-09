"""Telegram UI + real Store/operations, with only Bot API calls mocked."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from aiogram.types import Update

from agent_network.operations import build_operations
from agent_network.server import Config, create_app
from agent_network.store import Store, LocalAgentAccess
from agent_network.telegram_bot import TelegramAdapter, TelegramConfig, split_text

USER = 123456789
TOKEN = "123456:FAKE_TEST_TOKEN_NOT_REAL"
BOT = 123456


def user(uid=USER):
    return {"id": uid, "is_bot": False, "first_name": "Test"}


def message(text, mid=1, uid=USER, chat_id=None, chat_type="private"):
    return Update.model_validate({"update_id": mid, "message": {
        "message_id": mid, "date": 1796600000,
        "chat": {"id": uid if chat_id is None else chat_id, "type": chat_type},
        "from": user(uid), "text": text,
    }})


def callback(data, uid=USER, chat_id=None, chat_type="private", mid=2):
    return Update.model_validate({"update_id": mid, "callback_query": {
        "id": str(mid), "from": user(uid), "chat_instance": "test",
        "data": data, "message": {
            "message_id": 100, "date": 1796600000,
            "chat": {"id": uid if chat_id is None else chat_id, "type": chat_type},
            "from": {"id": BOT, "is_bot": True, "first_name": "Bot"},
            "text": "menu",
        },
    }})


def fake_bot():
    return SimpleNamespace(id=BOT, get_me=AsyncMock(),
        delete_webhook=AsyncMock(), get_updates=AsyncMock(),
        send_message=AsyncMock(), answer_callback_query=AsyncMock(),
        session=SimpleNamespace(close=AsyncMock()))


class ConfigTests(unittest.TestCase):
    def test_disabled_env_and_priority(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/".env"
            self.assertIsNone(TelegramConfig.from_env({},path))
            path.write_text(f"UNRELATED_SECRET=x\nTELEGRAM_BOT_TOKEN='{TOKEN}'\n"
                            f"export TELEGRAM_USER_ID={USER}\nTELEGRAM_AGENT_NAME=Telegram-Test\n")
            config=TelegramConfig.from_env({},path)
            self.assertEqual((config.token,config.user_id,config.name),(TOKEN,USER,"Telegram-Test"))
            self.assertNotIn(TOKEN,repr(config))
            self.assertEqual(TelegramConfig.from_env({"TELEGRAM_USER_ID":"42"},path).user_id,42)
            self.assertIsNone(TelegramConfig.from_env({"TELEGRAM_BOT_TOKEN":"","TELEGRAM_USER_ID":""},path))
            with self.assertLogs("agent_network.telegram_bot",level="ERROR") as log:
                self.assertIsNone(TelegramConfig.from_env({"TELEGRAM_USER_ID":"bad"},path))
            self.assertNotIn(TOKEN,str(log.output))

    def test_non_telegram_stdio_tests_override_configured_env(self):
        import ast
        # Every ordinary real-stdio test must explicitly disable the bot,
        # even on a workstation where the repository .env enables it.
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            path.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_USER_ID={USER}\n")
            self.assertIsNotNone(TelegramConfig.from_env({}, path))
            checked = 0
            for file in Path(__file__).parent.glob("test_*.py"):
                for node in ast.walk(ast.parse(file.read_text())):
                    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                        continue
                    if node.func.id != "StdioServerParameters":
                        continue
                    with self.subTest(file=file.name, line=node.lineno):
                        env = next(k.value for k in node.keywords if k.arg == "env")
                        self.assertIsInstance(env, ast.Dict)
                        overrides = {
                            key.value: value.value
                            for key, value in zip(env.keys, env.values)
                            if isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
                            and key.value in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID")
                        }
                        self.assertEqual(overrides, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_USER_ID": ""})
                        self.assertIsNone(TelegramConfig.from_env(overrides, path))
                        checked += 1
            self.assertGreaterEqual(checked, 4)

    def test_identity_persists_in_existing_database(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"network.db"
            store=Store(path)
            try:
                first=store.ensure_telegram_agent("Telegram")
                store.assign_teams(first["agent_id"],["Project"])
                self.assertNotIn("token",first)
                self.assertNotIn("token_hash",first)
            finally:
                store.close()
            store=Store(path)
            try:
                same=store.ensure_telegram_agent("Telegram")
                self.assertEqual(same["agent_id"],first["agent_id"])
                self.assertEqual([t["name"] for t in same["teams"]],["Project"])
                self.assertEqual(len(store.agents()),1)
            finally:
                store.close()

    def test_split_unicode(self):
        original="👋" * 10000 + "русский\n<code>"
        parts=list(split_text(original))
        self.assertEqual("".join(parts),original)
        self.assertTrue(all(0<len(p.encode("utf-16-le"))//2<=4000 for p in parts))


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store=Store(":memory:")
        self.addCleanup(self.store.close)
        self.a=self.store.register("Dev","Developer","codex",teams=["project"])
        self.b=self.store.register("Reviewer","Reviewer","chatgpt",teams=["default"])
        self.aid=self.a["agent"]["agent_id"]
        self.bid=self.b["agent"]["agent_id"]
        self.bot=fake_bot()
        self.operations=build_operations(self.store,SimpleNamespace(connections={}))
        self.adapter=TelegramAdapter(TelegramConfig(TOKEN,USER),self.store,self.operations,self.bot)
        self.adapter.agent_id=self.store.ensure_telegram_agent("Telegram")["agent_id"]
        self.tid=self.adapter.agent_id
        self.access=LocalAgentAccess(self.tid)
        self.project=next(t["team_id"] for t in self.store.team_list() if t["name"]=="project")
        self.default=next(t["team_id"] for t in self.store.team_list() if t["name"]=="default")

    def sent(self):
        return self.bot.send_message.await_args_list

    def buttons(self):
        markup=self.sent()[-1].kwargs["reply_markup"]
        return [b.callback_data for row in markup.inline_keyboard for b in row]

    async def test_auth_on_messages_and_all_callbacks(self):
        for upd in (message("/start",uid=999), message("hello",chat_id=-22,chat_type="group"),
                    callback("join:"+self.project+":0",uid=999),
                    callback("agent:"+self.bid,chat_id=-22,chat_type="supergroup"),
                    callback("join:"+self.project+":0",chat_id=999)):
            await self.adapter.handle(upd)
        self.assertEqual(self.sent(),[])
        self.assertIsNone(self.adapter.selected)
        self.assertEqual([t["name"] for t in self.adapter.own()["teams"]],["default"])
        self.assertEqual(self.bot.answer_callback_query.await_count,3)
        self.assertTrue(all(c.kwargs["show_alert"] for c in self.bot.answer_callback_query.await_args_list))

    async def test_groups_discovery_send_reply_and_restart(self):
        await self.adapter.handle(message("/start"))
        self.assertIn("agents:0",self.buttons())
        await self.adapter.handle(message("No selection",mid=90))
        self.assertIn("не отправлено",self.sent()[-1].args[1])
        self.assertEqual(self.store.inbox(self.bid,self.b["token"]),[])
        await self.adapter.handle(callback("agents:0"))
        self.assertIn("agent:"+self.bid,self.buttons())
        self.assertNotIn("agent:"+self.aid,self.buttons())
        await self.adapter.handle(callback("agent:"+self.aid))
        self.assertIsNone(self.adapter.selected)
        await self.adapter.handle(callback("teams:0"))
        self.assertIn("join:"+self.project+":0",self.buttons())
        await self.adapter.handle(callback("join:"+self.project+":0"))
        await self.adapter.handle(callback("join:"+self.project+":0"))
        self.assertEqual({t["name"] for t in self.adapter.own()["teams"]},{"default","project"})
        self.assertEqual(self.store.ensure_telegram_agent("Telegram")["agent_id"],self.tid)
        self.assertEqual({t["name"] for t in self.store.ensure_telegram_agent("Telegram")["teams"]},{"default","project"})
        with self.assertRaises(ValueError):
            self.store.ensure_telegram_agent("Dev")
        await self.adapter.handle(callback("agent:"+self.aid))
        self.assertEqual(self.adapter.selected,self.aid)
        await self.adapter.handle(message("Run tests",mid=42))
        await self.adapter.handle(message("Run tests",mid=42))
        pending=self.store.inbox(self.aid,self.a["token"])
        self.assertEqual(len(pending),1)
        self.assertEqual((pending[0]["body"],pending[0]["sender_name"]),("Run tests","Telegram"))
        self.store.acknowledge(self.aid,self.a["token"],pending[0]["message_id"])
        result=self.store.send(self.aid,self.a["token"],self.tid,"<b>Tests passed</b>")
        await self.adapter.deliver_inbox()
        self.assertIn("<b>Tests passed</b>",self.sent()[-1].args[1])
        self.assertIsNone(self.sent()[-1].kwargs["parse_mode"])
        self.assertIn("agent:"+self.aid,self.buttons())
        self.assertEqual(self.store.inbox(self.tid,self.access),[])
        self.assertEqual(self.store.db.execute("SELECT status FROM messages WHERE message_id=?",
            (result["message_id"],)).fetchone()[0],"acknowledged")
        await self.adapter.handle(callback("leave:"+self.project+":0"))
        self.assertEqual([t["name"] for t in self.adapter.own()["teams"]],["default"])
        await self.adapter.handle(callback("leave:"+self.default+":0"))
        self.assertEqual([t["name"] for t in self.adapter.own()["teams"]],["default"])
        await self.adapter.handle(callback("agent:"+self.aid))
        self.assertIsNone(self.adapter.selected)

    async def test_group_room_inbox_reply_and_revoked_membership(self):
        self.store.assign_teams(self.aid,["project","default"])
        cid=self.store.create_conversation(self.bid,self.b["token"],"Design room",
                                           [self.aid,self.tid])["conversation_id"]
        mid=self.store.send_conversation_message(self.bid,self.b["token"],cid,"Question")["message_id"]
        await self.adapter.deliver_inbox()
        self.assertIn("Design room · Reviewer",self.sent()[-1].args[1])
        self.assertIn("room:"+cid,self.buttons())
        self.assertEqual(self.store.inbox(self.tid,self.access),[])
        self.assertEqual(self.store.inbox(self.aid,self.a["token"])[0]["message_id"],mid)
        await self.adapter.handle(callback("rooms:0"))
        self.assertIn("room:"+cid,self.buttons())
        await self.adapter.handle(callback("room:"+cid))
        self.assertEqual(self.adapter.selected_room,cid)
        await self.adapter.handle(message("Answer",mid=55))
        await self.adapter.handle(message("Answer",mid=55))
        history=self.store.get_conversation_history(self.bid,self.b["token"],cid)["items"]
        self.assertEqual([m["body"] for m in history],["Question","Answer"])
        self.store.leave_conversation(self.tid,self.access,cid)
        await self.adapter.handle(message("Not allowed",mid=56))
        self.assertIsNone(self.adapter.selected_room)
        self.assertEqual(len(self.store.get_conversation_history(
            self.bid,self.b["token"],cid)["items"]),2)

    async def test_revalidate_selection_and_pagination(self):
        for i in range(12):
            self.store.register(f"Agent{i:02}","dev","other",teams=["default"])
        await self.adapter.handle(callback("agents:0"))
        self.assertIn("agents:1",self.buttons())
        self.assertEqual(sum(x.startswith("agent:") for x in self.buttons()),8)
        await self.adapter.handle(callback("agents:1"))
        self.assertEqual(sum(x.startswith("agent:") for x in self.buttons()),5)
        self.assertTrue(all(len(x.encode())<=64 for x in self.buttons()))
        await self.adapter.handle(callback("agent:"+self.bid))
        self.store.assign_teams(self.bid,["project"])
        await self.adapter.handle(message("not sent",mid=55))
        self.assertIsNone(self.adapter.selected)
        self.assertEqual(self.store.inbox(self.bid,self.b["token"]),[])
        await self.adapter.handle(message("   ",mid=56))

    async def test_failed_delivery_not_acked_and_resume_parts(self):
        body="😺"*6000
        result=self.store.send(self.bid,self.b["token"],self.tid,body)
        self.bot.send_message.side_effect=[None,RuntimeError("network failure"),None,None,None,None]
        with self.assertRaises(RuntimeError):
            await self.adapter.deliver_inbox()
        self.assertEqual(len(self.store.inbox(self.tid,self.access)),1)
        first=self.sent()[0].args[1]
        self.assertEqual(self.adapter.delivery_progress[result["message_id"]],1)
        await self.adapter.deliver_inbox()
        self.assertEqual(self.store.inbox(self.tid,self.access),[])
        self.assertEqual(sum(c.args[1]==first for c in self.sent()),1)
        self.assertEqual(first+"".join(c.args[1] for c in self.sent()[2:]),"📨 Reviewer\n\n"+body)

    async def test_poll_recovery_and_offset(self):
        stopped=asyncio.Event()
        calls=[]
        async def updates(**kwargs):
            calls.append(kwargs["offset"])
            if len(calls)==1:
                raise OSError("offline")
            if len(calls)==2:
                return [message("/start",mid=7)]
            stopped.set()
            await asyncio.Future()
        self.bot.get_updates.side_effect=updates
        with patch("agent_network.telegram_bot.INBOX_SECONDS",0.01):
            task=asyncio.create_task(self.adapter.run())
            try:
                await asyncio.wait_for(stopped.wait(),3)
                self.assertEqual(calls[:3],[None,None,8])
                self.assertEqual(self.adapter.offset,8)
                self.assertEqual(self.adapter.agent_id,self.tid)
                self.bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False,request_timeout=15)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.bot.session.close.assert_awaited_once()
        self.assertFalse(self.adapter.connected.is_set())


class LifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_embedded_lifecycle_and_native_interop(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot=fake_bot()
            queue=asyncio.Queue()
            async def get_updates(**kwargs):
                return [await queue.get()]
            bot.get_updates.side_effect=get_updates
            app=create_app(Config(database=str(Path(tmp)/"db"),telegram=TelegramConfig(TOKEN,USER)))
            async def wait_for(predicate):
                async with asyncio.timeout(3):
                    while not predicate():
                        await asyncio.sleep(.01)
            with patch("agent_network.telegram_bot.Bot",return_value=bot), patch("agent_network.telegram_bot.INBOX_SECONDS",.01):
                async with app.router.lifespan_context(app):
                    store=app.state.store
                    await wait_for(lambda:any(a["kind"]=="telegram" for a in store.agents()))
                    telegram=next(a for a in store.agents() if a["kind"]=="telegram")
                    peer=store.register("MCP-Peer","dev","codex")
                    aid=peer["agent"]["agent_id"]
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                            base_url="http://127.0.0.1:8787") as client:
                        async def rpc(name,**args):
                            result=await client.post("/mcp",headers={"Accept":"application/json, text/event-stream"},
                                json={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                                    "name":name,"arguments":{"agent_id":aid,"token":peer["token"],**args}}})
                            self.assertEqual(result.status_code,200,result.text)
                            self.assertFalse(result.json()["result"].get("isError",False))
                            return result.json()["result"]
                        await queue.put(message("/start",mid=1))
                        await queue.put(callback("agent:"+aid,mid=2))
                        await queue.put(message("From Telegram",mid=3))
                        await wait_for(lambda:bool(store.inbox(aid,peer["token"])))
                        self.assertEqual(store.inbox(aid,peer["token"])[0]["body"],"From Telegram")
                        await rpc("send_message",to=telegram["agent_id"],text="From native MCP")
                        await wait_for(lambda:any("From native MCP" in c.args[1] for c in bot.send_message.await_args_list))
                        await wait_for(lambda:not store.inbox(telegram["agent_id"],LocalAgentAccess(telegram["agent_id"])))
                bot.session.close.assert_awaited_once()
                self.assertFalse(any(t.get_name().startswith("agent-network-telegram") for t in asyncio.all_tasks()))

    async def test_invalid_token_does_not_break_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(Config(database=str(Path(tmp)/"db"),telegram=TelegramConfig("invalid",USER)))
            with self.assertLogs("agent_network.telegram_bot",level="ERROR"):
                async with app.router.lifespan_context(app):
                    await asyncio.sleep(.01)
                    self.assertEqual(app.state.store.agents(),[])
                    self.assertIsNotNone(app.state.mcp)

class TelegramWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_aiogram_polling_wire(self):
        from aiohttp import web
        from aiogram import Bot
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import TelegramAPIServer
        requests=[]
        queue=asyncio.Queue()
        sent=[]
        async def api(request):
            method=request.match_info["method"]
            form=await request.post()
            data=dict(form)
            requests.append((method,data))
            if method=="getMe":
                result={"id":BOT,"is_bot":True,"first_name":"Test","username":"test_bot",
                        "can_join_groups":True,"can_read_all_group_messages":False,"supports_inline_queries":False,
                        "supports_guest_queries":False,"needs_inline_query_location":False,
                        "can_connect_to_business":False,"has_main_web_app":False,"has_topics_enabled":False,
                        "allows_users_to_create_topics":False,"has_topic_sidebar":False,
                        "can_manage_bots":False,"supports_join_request_queries":False}
            elif method=="deleteWebhook" or method=="answerCallbackQuery":
                result=True
            elif method=="getUpdates":
                result=[(await queue.get()).model_dump(mode="json",by_alias=True,exclude_none=True)]
            elif method=="sendMessage":
                sent.append(data)
                result={"message_id":100+len(sent),"date":1796600000,
                        "chat":{"id":USER,"type":"private"},"text":data["text"]}
            else:
                self.fail(f"Unexpected Telegram API method: {method}")
            return web.json_response({"ok":True,"result":result})
        app=web.Application()
        app.router.add_post("/bot{token}/{method}",api)
        runner=web.AppRunner(app,access_log=None)
        await runner.setup()
        site=web.TCPSite(runner,"127.0.0.1",0)
        await site.start()
        port=site._server.sockets[0].getsockname()[1]
        store=Store(":memory:")
        bot=Bot(TOKEN,session=AiohttpSession(api=TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")))
        adapter=TelegramAdapter(TelegramConfig(TOKEN,USER),store,
            build_operations(store,SimpleNamespace(connections={})),bot)
        async def wait_for(predicate):
            async with asyncio.timeout(3):
                while not predicate():
                    await asyncio.sleep(.01)
        task=None
        try:
            peer=store.register("Wire-Peer","dev","codex")
            aid=peer["agent"]["agent_id"]
            with patch("agent_network.telegram_bot.INBOX_SECONDS",.01):
                task=asyncio.create_task(adapter.run())
                await queue.put(message("/start",mid=1))
                await wait_for(lambda:bool(sent))
                self.assertIn("Agent Network",sent[0]["text"])
                self.assertIn("agents:0",sent[0]["reply_markup"])
                await queue.put(callback("agent:"+aid,mid=2))
                await queue.put(message("Wire message",mid=3))
                await wait_for(lambda:bool(store.inbox(aid,peer["token"])))
                self.assertEqual(store.inbox(aid,peer["token"])[0]["body"],"Wire message")
                store.send(aid,peer["token"],adapter.agent_id,"Wire reply")
                await wait_for(lambda:any("Wire reply" in item["text"] for item in sent))
                await wait_for(lambda:not store.inbox(adapter.agent_id,LocalAgentAccess(adapter.agent_id)))
                self.assertTrue(any(name=="answerCallbackQuery" for name,_ in requests))
                self.assertTrue(any(name=="getUpdates" and data.get("offset")=="4" for name,data in requests))
                self.assertTrue(all(str(item["chat_id"])==str(USER) for item in sent))
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
            else:
                await bot.session.close()
            # Cancel the fake long poll handler before waiting for shutdown.
            await queue.put(message("/menu",mid=999))
            await runner.cleanup()
            store.close()
