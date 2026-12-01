import asyncio
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import Chat, Message, Update

import db
import digest
from handlers import router
from schedule import due
from topics import normalize
from work_limits import ACTIVE_LIMIT, reserve


def article(number, *, title=None, link=None):
    return {
        "link": link or f"https://example.org/news/{number}",
        "title": title or f"Новость {number}",
        "source": "Редакция",
        "summary": "",
        "ts": number,
        "topic": "Наука",
    }


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = patch.object(db, "DB_PATH", str(Path(directory.name) / "test.db"))
        path.start()
        self.addCleanup(path.stop)
        await db.init_db()

    async def test_migration_preserves_existing_subscription(self):
        old_path = Path(db.DB_PATH).with_name("old.db")
        with closing(sqlite3.connect(old_path)) as connection, connection:
            connection.executescript(
                """CREATE TABLE users (chat_id INTEGER PRIMARY KEY, topics TEXT, sources TEXT,
                   limit_n INTEGER, every_hours INTEGER, last_sent REAL NOT NULL DEFAULT 0);
                   INSERT INTO users VALUES (42, 'Наука', 'habr', 7, 12, 123);"""
            )
        with patch.object(db, "DB_PATH", str(old_path)):
            await db.init_db()
            await db.init_db()
            user = await db.get_user(42)
            self.assertEqual((user["topics"], user["limit_n"], user["last_sent"]), ("Наука", 7, 123))
            self.assertEqual(user["enabled"], 1)
            self.assertEqual((await db.get_user(43))["enabled"], 0)
            async with db.connect() as connection:
                row = await (await connection.execute("PRAGMA journal_mode")).fetchone()
                self.assertEqual(row[0], "wal")

    async def test_quota_is_atomic_and_rolls_over(self):
        allowed = await asyncio.gather(*(db.take_quota(42, "search", 100, 4) for _ in range(10)))
        self.assertEqual(sum(allowed), 4)
        self.assertTrue(await db.take_quota(42, "search", 101, 4))
        with patch("db.time.time", return_value=1000):
            self.assertTrue(await db.take_digest_slot(42, 120))
        with patch("db.time.time", return_value=1119):
            self.assertFalse(await db.take_digest_slot(42, 120))
        with patch("db.time.time", return_value=1120):
            self.assertTrue(await db.take_digest_slot(42, 120))

    async def test_partial_delivery_marks_only_delivered_page(self):
        items = [article(n) for n in range(digest.NEWS_PER_PAGE + 1)]
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=[None, RuntimeError("offline")]))
        with self.assertRaises(RuntimeError):
            await digest.send_pages(bot, 42, items, mark_sent=True)
        sent = await db.get_sent(42, [item["link"] for item in items])
        self.assertEqual(sent, {item["link"] for item in items[:-1]})

    async def test_preview_does_not_mark_delivery(self):
        item = article(1)
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch("digest.build_digest", new=AsyncMock(return_value=([item], True))):
            result = await digest.send_digest(bot, 42, {"chat_id": 42}, preview=True)
        self.assertIs(result, digest.Delivery.SENT)
        self.assertEqual(await db.get_sent(42, [item["link"]]), set())
        self.assertIsNotNone(await db.react(42, db.article_id(item["link"]), None))

    async def test_retry_does_not_advance_last_sent(self):
        await db.get_user(42)
        await db.update_user(42, enabled=1, last_sent=1)
        method = SendMessage(chat_id=42, text="test")
        failure = TelegramNetworkError(method=method, message="test network failure")
        with patch("digest.send_digest", new=AsyncMock(side_effect=failure)):
            await digest.tick(object())
        user = await db.get_user(42)
        self.assertEqual(user["last_sent"], 1)
        self.assertEqual(user["failures"], 1)
        self.assertGreater(user["retry_at"], time.time())

        await db.update_user(42, retry_at=0)
        with patch("digest.send_digest", new=AsyncMock(return_value=digest.Delivery.EMPTY)):
            await digest.tick(object())
        self.assertEqual((await db.get_user(42))["last_sent"], 1)

        await db.update_user(42, retry_at=0)
        with patch("digest.send_digest", new=AsyncMock(return_value=digest.Delivery.SENT)):
            await digest.tick(object())
        user = await db.get_user(42)
        self.assertGreater(user["last_sent"], 1)
        self.assertEqual(user["retry_at"], 0)

    async def test_forbidden_pauses_and_groups_do_not_receive(self):
        await db.get_user(42)
        await db.get_user(-43)
        await db.update_user(42, enabled=1)
        await db.update_user(-43, enabled=1)
        error = TelegramForbiddenError(method=SendMessage(chat_id=42, text="test"), message="test")
        with patch("digest.send_digest", new=AsyncMock(side_effect=error)) as send:
            await digest.tick(object())
        send.assert_awaited_once()
        self.assertEqual((await db.get_user(42))["enabled"], 0)

    async def test_feedback_and_deletion_are_scoped_to_chat(self):
        item = article(1)
        for chat in (42, 43):
            await db.get_user(chat)
            await db.remember_articles(chat, [item], mark_sent=True)
        await db.take_quota(42, "search", 100, 1)
        key = db.article_id(item["link"])
        await db.react(42, key, -1)
        self.assertEqual((await db.preferences(42))[1], {"наука": -1})
        await db.react(42, key, 0)
        self.assertEqual((await db.preferences(42))[0], {key})
        self.assertEqual(await db.preferences(43), (set(), {}))
        await db.delete_user(42)
        self.assertIsNone(await db.find_user(42))
        self.assertEqual(await db.get_sent(42, [item["link"]]), set())
        self.assertIsNone(await db.react(42, key, None))
        self.assertTrue(await db.take_quota(42, "search", 100, 1))
        self.assertIsNotNone(await db.react(43, key, None))

    async def test_search_filters_seen_before_limiting_web_top_up(self):
        old, fresh = article(2), article(1)
        await db.remember_articles(42, [old], mark_sent=True)
        with (patch("digest.search_google_news", new=AsyncMock(return_value=[old, fresh])),
              patch("digest.llm.enabled", return_value=False)):
            found, available = await digest.search_news(42, ["Наука"], 1, exclude=[])
        self.assertTrue(available)
        self.assertEqual([item["link"] for item in found], [fresh["link"]])

    async def test_all_sources_down_differs_from_empty_feed(self):
        user = await db.get_user(42)
        with patch("digest.fetch_source", new=AsyncMock(return_value=None)):
            self.assertEqual(await digest.build_digest(42, user), ([], False))
        with patch("digest.fetch_source", new=AsyncMock(return_value=[])):
            self.assertEqual(await digest.build_digest(42, user), ([], True))

    async def test_guests_can_still_get_news_when_gigachat_is_unavailable(self):
        user = await db.get_user(42)
        item = article(1)
        with (patch("digest.fetch_source", new=AsyncMock(return_value=[item])),
              patch("digest.llm.enabled", return_value=True),
              patch("digest.llm.pick_and_summarize", new=AsyncMock(return_value=None))):
            found, available = await digest.build_digest(42, user)
        self.assertTrue(available)
        self.assertEqual([x["link"] for x in found], [item["link"]])

    async def test_hidden_articles_and_topic_priority_affect_selection(self):
        science = article(1, title="Научное исследование")
        others = [article(2, title="Футбол"), article(3, title="Чемпионат")]
        for item in others:
            item["topic"] = "Спорт"
        await db.remember_articles(42, [science, *others], mark_sent=False)
        await db.react(42, db.article_id(science["link"]), 1)
        await db.react(42, db.article_id(others[1]["link"]), 0)
        ranked, _ = await digest._prepare(42, [science, *others], [], exclude_sent=False)
        self.assertEqual([item["link"] for item in ranked], [science["link"], others[0]["link"]])


class RulesTests(unittest.TestCase):
    def test_digest_pages_keep_markup_under_limit(self):
        items = [article(n, title="<&😀" * 1500, link=f"https://example.org/{n}/" + "a" * 1400)
                 for n in range(11)]
        pages = list(digest.format_digest(items))
        self.assertEqual(sum(len(items) for _, items, _ in pages), 11)
        self.assertLessEqual(max(len(text.encode("utf-16-le")) // 2 for text, _, _ in pages), digest.PAGE_LIMIT)
        self.assertIn("&lt;&amp;", pages[0][0])
        self.assertFalse(digest._usable_link("tg://example.org"))
        self.assertFalse(digest._usable_link("https://example.org/" + "a" * 1600))

    def test_local_time_is_once_per_day_even_when_clocks_move_back(self):
        zone = ZoneInfo("Europe/Berlin")
        first = datetime(2026, 10, 25, 2, 30, tzinfo=zone).timestamp()
        second = datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=1).timestamp()
        user = {"local_time": "02:30", "timezone": zone.key, "schedule_after": first - 3600, "last_sent": 0}
        self.assertFalse(due(user, first - 60))
        self.assertTrue(due(user, first))
        user["last_sent"] = first
        self.assertFalse(due(user, second))

    def test_normalization_and_work_limits(self):
        self.assertEqual(normalize(["  Python ", "PYTHON", "a" * 80]), ["Python", "a" * 40])
        with reserve(42) as first, reserve(42) as duplicate, reserve(43) as second, reserve(44) as third:
            self.assertTrue(first and second and third)
            self.assertFalse(duplicate)
            self.assertEqual(ACTIVE_LIMIT, 3)
            with reserve(45) as over_limit:
                self.assertFalse(over_limit)
        with reserve(42) as released:
            self.assertTrue(released)


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=method.message_id if isinstance(method, EditMessageText) else 100 + len(self.calls),
                date=datetime.now().astimezone(),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
            ).as_(bot)
        raise AssertionError(f"Unexpected Telegram call: {type(method).__name__}")

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected media request")
        yield b""


class TelegramFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_onboarding_and_confirmed_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(db, "DB_PATH", str(Path(directory) / "test.db")):
                await db.init_db()
                await self._run_flow()

    async def _run_flow(self):
        session = FakeTelegram()
        bot = Bot("100000:placeholder", session=session)
        dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
        dispatcher.include_router(router)
        user = {"id": 42, "is_bot": False, "first_name": "<Тест>"}

        async def message(text, chat_type="private"):
            chat_id = 42 if chat_type == "private" else -10042
            command = text.split()[0]
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": 1,
                "message": {"message_id": 10, "chat": {"id": chat_id, "type": chat_type}, "date": 1,
                            "from": user, "text": text,
                            "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}]},
            }))

        async def callback(data, message_id=100):
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": 2,
                "callback_query": {"id": "test", "from": user, "chat_instance": "test", "data": data,
                                   "message": {"message_id": message_id, "date": 1,
                                               "chat": {"id": 42, "type": "private"}}},
            }))

        try:
            await message("/start", chat_type="group")
            self.assertEqual(session.calls, [])
            self.assertIsNone(await db.find_user(-10042))
            await message("/start")
            self.assertIn("&lt;Тест&gt;", session.calls[-1].text)
            self.assertEqual((await db.get_user(42))["enabled"], 0)
            await message("/at 09:00 Asia/Yekaterinburg")
            self.assertEqual((await db.get_user(42))["timezone"], "Asia/Yekaterinburg")
            await callback("schedule:on")
            self.assertEqual((await db.get_user(42))["enabled"], 1)
            await message("/every 0")
            self.assertEqual((await db.get_user(42))["local_time"], "09:00")
            await message("/privacy")
            await callback("privacy:confirm")
            confirm_id = 100 + next(i for i, method in reversed(list(enumerate(session.calls, 1)))
                                    if isinstance(method, SendMessage))
            await callback("privacy:delete", message_id=confirm_id + 1)
            self.assertIsNotNone(await db.find_user(42))
            await callback("privacy:delete", message_id=confirm_id)
            self.assertIsNone(await db.find_user(42))
            await message("/start")
            await callback("privacy:delete", message_id=confirm_id)
            self.assertIsNotNone(await db.find_user(42))
        finally:
            router._parent_router = None
            await dispatcher.fsm.close()
            await bot.session.close()


if __name__ == "__main__":
    unittest.main()
