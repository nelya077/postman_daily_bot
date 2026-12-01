import asyncio
import html
import logging
import os
import re
import time
from enum import Enum, auto
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

import db
import llm
from fetcher import fetch_source, search_google_news
from schedule import due
from sources import CATALOG
from topics import PRESETS, expand, normalize
from work_limits import ACTIVE_LIMIT, reserve

log = logging.getLogger(__name__)
POOL_SIZE = 60
PAGE_LIMIT = 3800
NEWS_PER_PAGE = 5
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


class Delivery(Enum):
    SENT = auto()
    EMPTY = auto()
    UNAVAILABLE = auto()


def selected_sources(user: dict) -> list[str]:
    keys = [k for k in user["sources"].split(",") if k in CATALOG]
    return keys or list(CATALOG)


def user_topics(user: dict) -> list[str]:
    return normalize(user["topics"].split(","))


def _usable_link(link: str) -> bool:
    if not isinstance(link, str) or any(c.isspace() or ord(c) < 32 for c in link):
        return False
    try:
        url = urlsplit(link)
        return bool(
            url.scheme in {"http", "https"} and url.hostname and url.username is None
            and (url.port is None or 1 <= url.port <= 65535)
            and len(html.escape(link, quote=True)) <= 1500
        )
    except ValueError:
        return False


async def _collect_results(awaitables, label: str) -> tuple[list[dict], bool]:
    results = await asyncio.gather(*awaitables, return_exceptions=True)
    items = []
    available = False
    for result in results:
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            log.warning("%s: %s", label, type(result).__name__)
        elif result is not None:
            available = True
            items.extend(result)
    return items, available


def _matches(item: dict, patterns: list[re.Pattern]) -> bool:
    text = f"{item['title']} {item['summary']}"
    return any(pattern.search(text) for pattern in patterns)


def _patterns(topics: list[str]) -> list[re.Pattern]:
    return [re.compile(r"\b" + re.escape(term), re.IGNORECASE) for term in expand(topics)]


async def _prepare(
    chat_id: int, items: list[dict], topics: list[str], *, exclude_sent: bool, omit_id: str = "",
) -> tuple[list[dict], dict[str, int]]:
    hidden, weights = await db.preferences(chat_id)
    if omit_id:
        hidden.add(omit_id)
    valid = [item for item in items if item["title"].strip() and _usable_link(item["link"])]
    sent = await db.get_sent(chat_id, [item["link"] for item in valid]) if exclude_sent else set()
    rules = [(topic, _patterns([topic])) for topic in (topics or PRESETS)]
    titles: set[str] = set()
    links: set[str] = set()
    unique = []
    for item in sorted(valid, key=lambda x: x["ts"], reverse=True):
        link = item["link"]
        title = item["title"].casefold()
        if link in sent or link in links or title in titles or db.article_id(link) in hidden:
            continue
        matches = [topic for topic, patterns in rules if _matches(item, patterns)]
        topic = item.get("topic") or max(matches, key=lambda t: _weight(t, weights), default="")
        unique.append({**item, "topic": topic})
        titles.add(title)
        links.add(link)
    return _rank(unique, weights), weights


def _weight(topic: str, weights: dict[str, int]) -> int:
    return max(-5, min(5, weights.get(topic.casefold(), 0)))


def _rank(items: list[dict], weights: dict[str, int]) -> list[dict]:
    return sorted(items, key=lambda item: _weight(item["topic"], weights), reverse=True)


async def _ai_selection(items: list[dict], topics: list[str], limit: int):
    if llm.enabled() and items:
        try:
            return await asyncio.wait_for(llm.pick_and_summarize(items[:POOL_SIZE], topics, limit), 35)
        except TimeoutError:
            log.warning("GigaChat не ответил вовремя. Используется обычный отбор.")
    return None


async def build_digest(chat_id: int, user: dict) -> tuple[list[dict], bool]:
    topics = user_topics(user)
    limit = user["limit_n"]
    keys = selected_sources(user)
    results, available = await _collect_results((fetch_source(k) for k in keys), "Ошибка RSS")
    items, weights = await _prepare(chat_id, results, topics, exclude_sent=True)
    chosen = await _ai_selection(items, topics, limit)
    if chosen is None:
        patterns = _patterns(topics)
        chosen = ([item for item in items if _matches(item, patterns)] if patterns else items)[:limit]
    if os.getenv("WEB_SEARCH_IN_DIGEST", "1") == "1" and topics and len(chosen) < limit:
        extra, web_available = await search_news(chat_id, topics, limit - len(chosen), exclude=chosen)
        available |= web_available
        chosen += extra
    return _rank(chosen, weights), available


async def search_news(
    chat_id: int, topics: list[str], limit: int, *, exclude: list[dict] | None = None, omit_id: str = "",
) -> tuple[list[dict], bool]:
    queries = topics[:3]
    results, available = await _collect_results((search_google_news(q) for q in queries), "Ошибка поиска")
    if exclude is not None:
        links = {item["link"] for item in exclude}
        titles = {item["title"].casefold() for item in exclude}
        results = [item for item in results if item["link"] not in links and item["title"].casefold() not in titles]
    items, weights = await _prepare(chat_id, results, queries, exclude_sent=exclude is not None, omit_id=omit_id)
    chosen = await _ai_selection(items, queries, limit)
    return (_rank(chosen, weights) if chosen is not None else items[:limit]), available


def _short(text: str, n: int) -> str:
    return html.escape(text[:n] + ("…" if len(text) > n else ""))


def _format_item(item: dict, number: int) -> str:
    link = html.escape(item["link"], quote=True)
    title = _short(item["title"], 240)
    source = _short(item["source"], 60)
    lines = [f'{number}. <a href="{link}">{title}</a> <i>({source})</i>']
    if item["summary"]:
        lines.append(_short(item["summary"], 140))
    return "\n".join(lines)


def format_digest(items: list[dict], title: str = "Почтальон: подборка новостей"):
    header = f"📬 <b>{html.escape(title)}</b>"
    current: list[dict] = []
    blocks = [header]
    first = 1
    for number, item in enumerate(items, 1):
        block = _format_item(item, number)
        length = len("\n\n".join((*blocks, block)).encode("utf-16-le")) // 2
        if current and (length > PAGE_LIMIT or len(current) == NEWS_PER_PAGE):
            yield "\n\n".join(blocks), current, first
            blocks, current, first = [header], [], number
        blocks.append(block)
        current.append(item)
    if current:
        yield "\n\n".join(blocks), current, first


async def send_pages(
    bot: Bot, chat_id: int, items: list[dict], *, mark_sent: bool = False,
    title: str = "Почтальон: подборка новостей",
):
    for text, page, first in format_digest(items, title):
        buttons = [
            InlineKeyboardButton(text=f"Оценить №{n}", callback_data=f"news:{db.article_id(item['link'])}")
            for n, item in enumerate(page, first)
        ]
        keyboard = InlineKeyboardMarkup(inline_keyboard=[buttons])
        await bot.send_message(chat_id, text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
        await db.remember_articles(chat_id, page, mark_sent=mark_sent)


async def send_digest(
    bot: Bot, chat_id: int, user: dict, *, preview: bool = False, scheduled: bool = False,
) -> Delivery:
    items, available = await build_digest(chat_id, user)
    if not items:
        return Delivery.EMPTY if available else Delivery.UNAVAILABLE
    if scheduled:
        current = await db.find_user(chat_id)
        if not current or not current["enabled"] or current["schedule_after"] != user["schedule_after"]:
            return Delivery.EMPTY
    title = "Предпросмотр дайджеста" if preview else "Почтальон: подборка новостей"
    await send_pages(bot, chat_id, items, mark_sent=not preview, title=title)
    return Delivery.SENT


async def _scheduled_send(bot: Bot, chat_id: int):
    with reserve(chat_id) as acquired:
        if not acquired:
            return
        now = time.time()
        user = await db.find_user(chat_id)
        if not user or not user["enabled"] or user["retry_at"] > now or not due(user, now):
            return
        try:
            result = await send_digest(bot, chat_id, user, scheduled=True)
        except TelegramForbiddenError:
            await db.record_schedule_result(user, enabled=0, retry_at=0, failures=0)
            return
        except TelegramRetryAfter as exc:
            await db.record_schedule_result(user, retry_at=time.time() + max(exc.retry_after, 60))
            return
        except TelegramAPIError as exc:
            log.warning("Ошибка доставки: %s", type(exc).__name__)
            result = Delivery.UNAVAILABLE
        except Exception:
            log.exception("Не удалось собрать дайджест для чата %s", chat_id)
            result = Delivery.UNAVAILABLE

        if result is Delivery.SENT:
            await db.record_schedule_result(user, last_sent=now, retry_at=0, failures=0)
        elif result is Delivery.EMPTY:
            await db.record_schedule_result(user, retry_at=time.time() + 3600, failures=0)
        else:
            failures = min(user["failures"] + 1, 5)
            delay = min(300 * 2 ** (failures - 1), 3600)
            await db.record_schedule_result(user, retry_at=time.time() + delay, failures=failures)


async def tick(bot: Bot):
    now = time.time()
    users = [user for user in await db.scheduled_users(now) if due(user, now)]
    for i in range(0, len(users), ACTIVE_LIMIT):
        results = await asyncio.gather(
            *(_scheduled_send(bot, user["chat_id"]) for user in users[i:i + ACTIVE_LIMIT]),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                log.error("Не удалось сохранить результат рассылки", exc_info=result)
