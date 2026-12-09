"""Optional in-process Telegram interface for the human operator.

Telegram is a real, durable agent identity. It shares the Store and normal
team-scoped operations, not a second database, HTTP API or wake protocol.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Update, LinkPreviewOptions

from .store import LocalAgentAccess

logger = logging.getLogger(__name__)
PAGE_SIZE = 8
POLL_SECONDS = 25
INBOX_SECONDS = 2


@dataclass(frozen=True)
class TelegramConfig:
    token: str = field(repr=False)
    user_id: int
    name: str = "Telegram"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None,
                 env_file: Path | None = None) -> TelegramConfig | None:
        # mcp-hub's stdio environment is filtered. Read ONLY these three
        # settings from the repository's existing private .env, never log it.
        values = dict(os.environ if env is None else env)
        path = env_file if env_file is not None else Path(__file__).resolve().parents[3] / ".env"
        keys = {"TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID", "TELEGRAM_AGENT_NAME"}
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        except (OSError, UnicodeError):
            logger.warning("Telegram: cannot read optional .env; using process environment")
            lines = []
        for raw in lines:
            line = raw.strip()
            if line.startswith("export "):
                line = line[7:].strip()
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or key not in keys:
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            values.setdefault(key, value)
        token = values.get("TELEGRAM_BOT_TOKEN", "").strip()
        user = values.get("TELEGRAM_USER_ID", "").strip()
        if not token and not user:
            return None
        try:
            user_id = int(user)
            if user_id <= 0 or not token:
                raise ValueError
            name = values.get("TELEGRAM_AGENT_NAME", "Telegram").strip() or "Telegram"
            if not 1 <= len(name) <= 64 or not all(c.isalnum() or c in "-_." for c in name):
                raise ValueError
            return cls(token, user_id, name)
        except ValueError:
            logger.error("Telegram disabled: set TELEGRAM_BOT_TOKEN and a positive TELEGRAM_USER_ID; check agent name")
            return None


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])


def split_text(text: str, limit: int = 4000):
    # UTF-16 units are a conservative bound for emoji-heavy Telegram text.
    start = units = 0
    for i, char in enumerate(text):
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            yield text[start:i]
            start, units = i, 0
        units += size
    if start < len(text):
        yield text[start:]


class TelegramAdapter:
    def __init__(self, config, store, operations, bot):
        self.config = config
        self.store = store
        self.operations = operations
        self.bot = bot
        self.agent_id: str | None = None
        self.selected: str | None = None
        self.selected_room: str | None = None
        self.offset: int | None = None
        self.connected = asyncio.Event()
        # Progress for multipart deliveries during this process. On restart
        # delivery is at-least-once, just like the existing inbox semantics.
        self.delivery_progress: dict[str, int] = {}

    def call(self, name, **args):
        return self.operations.items[name].handler(
            agent_id=self.agent_id, token=LocalAgentAccess(self.agent_id), **args)

    def peers(self):
        return [a for a in self.call("list_agents") if a["agent_id"] != self.agent_id]

    def peer(self, agent_id):
        return next((a for a in self.peers() if a["agent_id"] == agent_id), None)

    def own(self):
        with self.store.lock:
            return self.store._public(self.store._agent(self.agent_id))

    async def send(self, text, rows=None):
        return await self.bot.send_message(
            self.config.user_id, text, parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=keyboard(rows) if rows else None, request_timeout=15,
        )

    async def menu(self):
        self.selected = None
        self.selected_room = None
        own = self.own()
        await self.send(
            f"Agent Network\nАгент: {own['name']}\nДоступно агентов: {len(self.peers())}",
            [[("👥 Агенты", "agents:0"), ("💬 Чаты", "rooms:0")],
             [("📂 Группы", "teams:0"), ("🔄 Обновить", "menu")]],
        )

    @staticmethod
    def page(items, index, prefix):
        last = max(0, (len(items) - 1) // PAGE_SIZE)
        index = max(0, min(last, index))
        nav = []
        if index > 0:
            nav.append(("←", f"{prefix}:{index-1}"))
        if index < last:
            nav.append(("→", f"{prefix}:{index+1}"))
        rows = [nav] if nav else []
        rows.append([("🏠 Меню", "menu")])
        return items[index*PAGE_SIZE:(index+1)*PAGE_SIZE], rows, index, last

    async def agents(self, index):
        self.selected = None
        self.selected_room = None
        peers, nav, index, last = self.page(self.peers(), index, "agents")
        rows = [[(f"{'🟢' if a['online'] else '⚪'} {a['name']} · {a['task_status']}", "agent:"+a["agent_id"])]
                for a in peers]
        await self.send(f"Выберите получателя · {index+1}/{last+1}" if peers else
                        "Нет доступных агентов. Выберите общую группу.", rows+nav)

    async def rooms(self, index):
        self.selected = None
        self.selected_room = None
        rooms = [r for r in self.call("list_conversations")["items"] if r["kind"]=="group"]
        items, nav, index, last = self.page(rooms,index,"rooms")
        rows = [[(f"💬 {r['name'][:48]} · {r['member_count']}", "room:"+r["conversation_id"])]
                for r in items]
        await self.send(f"Групповые чаты · {index+1}/{last+1}" if items else
                        "Нет групповых чатов. Вас может пригласить другой участник.", rows+nav)

    async def select_room(self, cid):
        self.selected = None
        self.selected_room = None
        room = self.call("get_conversation",conversation_id=cid)
        if room["kind"]!="group":
            raise ValueError("Групповой чат не найден")
        self.selected_room=cid
        await self.send(f"Чат: {room['name']} · {room['member_count']} участников\n"
                        "Следующие сообщения будут отправляться всей комнате.",
                        [[("💬 Другой чат","rooms:0"),("🏠 Меню","menu")]])

    async def teams(self, index):
        self.selected = None
        self.selected_room = None
        own = {t["team_id"] for t in self.own()["teams"]}
        groups, nav, index, last = self.page(self.store.team_list(), index, "teams")
        rows = [[(f"{'✅' if t['team_id'] in own else '⬜'} {t['name']}",
                  f"{'leave' if t['team_id'] in own else 'join'}:{t['team_id']}:{index}")]
                for t in groups]
        await self.send(f"Группы Agent Network · {index+1}/{last+1}\nНажмите, чтобы изменить участие.", rows+nav)

    def membership(self, team_id, join):
        # Atomic read/modify/write under the same existing Store lock.
        # The callback is a desired state, not toggle: repeated updates are safe.
        with self.store.lock:
            team = next((t for t in self.store.team_list() if t["team_id"] == team_id), None)
            if team is None:
                raise ValueError("Группа не найдена")
            current = {t["team_id"]: t["name"] for t in self.own()["teams"]}
            if join:
                current[team_id] = team["name"]
            else:
                current.pop(team_id, None)
            if not 1 <= len(current) <= 12:
                raise ValueError("Агент должен состоять в 1–12 группах")
            self.store.assign_teams(self.agent_id, list(current.values()))

    async def select(self, agent_id):
        self.selected = None
        self.selected_room = None
        peer = self.peer(agent_id)
        if peer is None:
            await self.send("Агент больше недоступен.", [[("👥 Агенты", "agents:0")]])
            return
        self.selected = peer["agent_id"]
        await self.send(f"Получатель: {peer['name']}\nНапишите сообщение. Следующие сообщения будут отправляться этому агенту.",
                        [[("👥 Другой агент", "agents:0"), ("🏠 Меню", "menu")]])

    def authorized(self, user, chat):
        return (user is not None and not user.is_bot and user.id == self.config.user_id
                and chat is not None and chat.type == "private" and chat.id == self.config.user_id)

    async def callback(self, query):
        authorized = self.authorized(query.from_user, getattr(query.message, "chat", None))
        try:
            await self.bot.answer_callback_query(query.id, text=None if authorized else "Нет доступа",
                                                 show_alert=not authorized, request_timeout=10)
        except TelegramBadRequest:
            # A replayed/expired callback can still be handled safely.
            pass
        if not authorized:
            return
        data = query.data or ""
        try:
            if data == "menu":
                await self.menu()
            elif data.startswith("agents:"):
                await self.agents(int(data.split(":", 1)[1]))
            elif data.startswith("teams:"):
                await self.teams(int(data.split(":", 1)[1]))
            elif data.startswith("rooms:"):
                await self.rooms(int(data.split(":",1)[1]))
            elif data.startswith("room:"):
                await self.select_room(data.split(":",1)[1])
            elif data.startswith("agent:"):
                await self.select(data.split(":", 1)[1])
            elif data.startswith(("join:", "leave:")):
                action, team_id, page = data.split(":")
                index = int(page)
                self.membership(team_id, action == "join")
                await self.teams(index)
        except ValueError as exc:
            await self.send(str(exc), [[("🏠 Меню", "menu"), ("📂 Группы", "teams:0")]])

    async def handle(self, update: Update):
        if update.callback_query is not None:
            await self.callback(update.callback_query)
            return
        message = update.message
        if message is None or not self.authorized(message.from_user, message.chat):
            return
        text = (message.text or "").strip()
        if text and text.split(maxsplit=1)[0].split("@", 1)[0] in ("/start", "/menu", "/cancel"):
            await self.menu()
            return
        if not text:
            await self.send("Пока поддерживаются только текстовые сообщения.", [[("🏠 Меню", "menu")]])
            return
        if self.selected_room:
            try:
                room=self.call("get_conversation",conversation_id=self.selected_room)
                if room["kind"]!="group":
                    raise ValueError("Conversation not found")
                self.call("send_conversation_message",conversation_id=self.selected_room,text=text,
                          client_message_id=f"telegram:{self.bot.id}:{message.chat.id}:{message.message_id}")
            except ValueError:
                self.selected_room=None
                await self.send("Сообщение не отправлено: чат недоступен.",
                                [[("💬 Чаты","rooms:0"),("🏠 Меню","menu")]])
                return
            await self.send(f"✅ Отправлено в чат: {room['name']}",
                            [[("💬 Другой чат","rooms:0"),("🏠 Меню","menu")]])
            return
        if not self.selected:
            await self.send("Сообщение не отправлено: сначала выберите получателя, затем повторите текст.",
                            [[("👥 Агенты", "agents:0")]])
            return
        peer = self.peer(self.selected)
        if peer is None:
            self.selected = None
            self.selected_room = None
            await self.send("Получатель больше недоступен. Выберите агента заново.",
                            [[("👥 Агенты", "agents:0")]])
            return
        try:
            self.call("send_message", to=peer["agent_id"], text=text,
                      client_message_id=f"telegram:{self.bot.id}:{message.chat.id}:{message.message_id}")
        except ValueError:
            await self.send("Не удалось отправить сообщение. Проверьте группу и получателя.",
                            [[("👥 Агенты", "agents:0")]])
            return
        await self.send(f"✅ Отправлено: {peer['name']}",
                        [[("👥 Другой агент", "agents:0"), ("🏠 Меню", "menu")]])

    async def deliver_inbox(self):
        items = self.call("get_messages", limit=30)
        pending = {m["message_id"] for m in items}
        self.delivery_progress = {k:v for k,v in self.delivery_progress.items() if k in pending}
        for message in items:
            mid = message["message_id"]
            group=message.get("conversation_kind")=="group"
            header=(f"💬 {message['conversation_name']} · {message['sender_name']}" if group
                    else f"📨 {message['sender_name']}")
            chunks = list(split_text(f"{header}\n\n{message['body']}"))
            reply=[("↩ Ответить в чат","room:"+message["conversation_id"]),("💬 Чаты","rooms:0")] if group else [
                ("↩ Ответить","agent:"+message["sender_id"]),("👥 Агенты","agents:0")]
            for i in range(self.delivery_progress.get(mid, 0), len(chunks)):
                if not self.store.delivery_visible(self.agent_id,mid):
                    break
                rows = [reply] if i == len(chunks)-1 else None
                await self.send(chunks[i], rows)
                self.delivery_progress[mid] = i+1
            if self.store.delivery_visible(self.agent_id,mid):
                self.call("ack_message", message_id=mid)
            self.delivery_progress.pop(mid, None)

    async def inbox_loop(self):
        while True:
            await self.connected.wait()
            try:
                await self.deliver_inbox()
                await asyncio.sleep(INBOX_SECONDS)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(1, exc.retry_after))
            except Exception as exc:
                logger.warning("Telegram inbox delivery failed (%s); will retry", type(exc).__name__)
                await asyncio.sleep(5)

    async def poll(self):
        delay = 1
        while True:
            try:
                updates = await self.bot.get_updates(
                    offset=self.offset, timeout=POLL_SECONDS,
                    allowed_updates=["message", "callback_query"], request_timeout=POLL_SECONDS+10)
                self.connected.set()
                delay = 1
                for update in updates:
                    # Confirm the Telegram update only after local processing.
                    await self.handle(update)
                    self.offset = update.update_id+1
            except TelegramRetryAfter as exc:
                self.connected.clear()
                await asyncio.sleep(max(1, exc.retry_after))
            except Exception as exc:
                self.connected.clear()
                logger.warning("Telegram polling failed (%s); will retry", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(30, delay*2)

    async def run(self):
        inbox = None
        try:
            delay = 1
            while True:
                try:
                    await self.bot.get_me(request_timeout=15)
                    # Polling mode, preserve queued updates if previously configured.
                    await self.bot.delete_webhook(drop_pending_updates=False, request_timeout=15)
                    break
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(max(1, exc.retry_after))
                except Exception as exc:
                    logger.warning("Telegram initialization failed (%s); will retry", type(exc).__name__)
                    await asyncio.sleep(delay)
                    delay = min(30, delay*2)
            try:
                self.agent_id = self.store.ensure_telegram_agent(self.config.name)["agent_id"]
            except ValueError:
                logger.error("Telegram disabled: agent name conflicts with an existing identity")
                return
            logger.info("Telegram adapter started")
            self.connected.set()
            inbox = asyncio.create_task(self.inbox_loop(), name="agent-network-telegram-inbox")
            await self.poll()
        finally:
            self.connected.clear()
            if inbox is not None:
                inbox.cancel()
                await asyncio.gather(inbox, return_exceptions=True)
            await self.bot.session.close()


async def run_telegram(config, store, operations):
    """Optional component: an invalid token must not take down MCP/HTTP."""
    try:
        bot = Bot(config.token)
    except Exception:
        logger.error("Telegram disabled: invalid bot token")
        return
    try:
        await TelegramAdapter(config, store, operations, bot).run()
    except Exception as exc:
        # Do not include SDK exceptions/URLs, which can contain credentials.
        logger.error("Telegram adapter stopped (%s)", type(exc).__name__)
