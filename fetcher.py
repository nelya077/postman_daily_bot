import asyncio
import calendar
import html
import logging
import re
import time
from urllib.parse import quote_plus

import aiohttp
import feedparser

import tls
from sources import CATALOG

log = logging.getLogger(__name__)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PostmanDailyBot/1.0)"}
MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 150
_source_cache: dict[str, tuple[float, list[dict] | None]] = {}
_source_locks = {key: asyncio.Lock() for key in CATALOG}


def source_status(key: str) -> str:
    status = _source_cache.get(key)
    if not status:
        return "ещё не проверен"
    checked, items = status
    label = "временно недоступен" if items is None else ("есть новости" if items else "лента пуста")
    if time.monotonic() - checked > 900:
        return f"последняя проверка: {label}"
    return label


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


async def _download(url: str) -> bytes | None:
    """Скачивает ленту через aiohttp с проверенным SSL-контекстом (urllib в feedparser на macOS падает на сертификатах)."""
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=HEADERS) as session:
            async with session.get(url, ssl=tls.context()) as resp:
                if resp.status != 200:
                    log.warning("Лента недоступна: %s (HTTP %s)", resp.url.host, resp.status)
                    return None
                content = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > MAX_FEED_BYTES:
                        log.warning("Превышен допустимый размер RSS: %s", resp.url.host)
                        return None
                return bytes(content)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            log.warning(
                "Не удалось проверить сертификат RSS. Проверьте GIGACHAT_CA_BUNDLE в .env."
            )
        else:
            log.warning("Лента недоступна (%s)", type(e).__name__)
        return None


async def _load_feed(url: str):
    content = await _download(url)
    if content is None:
        return None
    feed = await asyncio.to_thread(feedparser.parse, content)
    if not feed.entries and (feed.bozo or not feed.version):
        return None
    return feed


async def fetch_source(key: str) -> list[dict] | None:
    async with _source_locks[key]:
        cached = _source_cache.get(key)
        if cached and time.monotonic() - cached[0] < (300 if cached[1] is not None else 60):
            return cached[1]
        items = await _fetch_source(key)
        _source_cache[key] = (time.monotonic(), items)
        return items


async def _fetch_source(key: str) -> list[dict] | None:
    name, url = CATALOG[key]
    feed = await _load_feed(url)
    if feed is None:
        return None
    items = []
    for e in feed.entries[:MAX_ENTRIES]:
        published = getattr(e, "published_parsed", None)
        items.append({
            "title": _clean(e.get("title", "")),
            "link": e.get("link", ""),
            "summary": _clean(e.get("summary", "")),
            "ts": calendar.timegm(published) if published else 0,
            "source": name,
        })
    return items


async def search_google_news(query: str) -> list[dict] | None:
    """Поиск свежих новостей (за последние 2 дня) по теме через RSS Google Новостей."""
    url = (
        "https://news.google.com/rss/search?q="
        + quote_plus(f"{query} when:2d")
        + "&hl=ru&gl=RU&ceid=RU:ru"
    )
    feed = await _load_feed(url)
    if feed is None:
        return None
    items = []
    for e in feed.entries[:MAX_ENTRIES]:
        title = _clean(e.get("title", ""))
        source = _clean(e.get("source", {}).get("title", ""))
        suffix = f" - {source}"
        if source and title.endswith(suffix):  # заголовки вида «Заголовок - Издание»
            title = title[: -len(suffix)]
        published = getattr(e, "published_parsed", None)
        items.append({
            "title": title,
            "link": e.get("link", ""),
            "summary": "",
            "ts": calendar.timegm(published) if published else 0,
            "source": source or "Google Новости",
            "topic": query,
        })
    return items
