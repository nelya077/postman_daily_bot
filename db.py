import hashlib
import os
import time
from contextlib import asynccontextmanager

import aiosqlite

# база лежит рядом с кодом, а не там, откуда запущен бот
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pochtalon.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id INTEGER PRIMARY KEY,
    topics TEXT NOT NULL DEFAULT '',
    sources TEXT NOT NULL DEFAULT '',
    limit_n INTEGER NOT NULL DEFAULT 5,
    every_hours INTEGER NOT NULL DEFAULT 24,
    last_sent REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sent_news (
    chat_id INTEGER NOT NULL,
    link TEXT NOT NULL,
    PRIMARY KEY (chat_id, link)
);
CREATE TABLE IF NOT EXISTS usage (
    chat_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    bucket INTEGER NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (chat_id, action)
);
CREATE TABLE IF NOT EXISTS feedback (
    chat_id INTEGER NOT NULL,
    article_id TEXT NOT NULL,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    reaction INTEGER,
    created REAL NOT NULL,
    PRIMARY KEY (chat_id, article_id)
);
"""

SCHEDULE_COLUMNS = {
    "enabled": "INTEGER NOT NULL DEFAULT 1",
    "local_time": "TEXT NOT NULL DEFAULT ''",
    "timezone": "TEXT NOT NULL DEFAULT 'Europe/Moscow'",
    "schedule_after": "REAL NOT NULL DEFAULT 0",
    "retry_at": "REAL NOT NULL DEFAULT 0",
    "failures": "INTEGER NOT NULL DEFAULT 0",
}
ALLOWED = {"topics", "sources", "limit_n", "every_hours", "last_sent", *SCHEDULE_COLUMNS}


@asynccontextmanager
async def connect():
    async with aiosqlite.connect(DB_PATH, timeout=10) as db:
        db.row_factory = aiosqlite.Row
        yield db


async def init_db():
    async with connect() as db:
        async with db.execute("PRAGMA journal_mode=WAL") as cur:
            await cur.fetchone()
        await db.executescript(SCHEMA)
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("PRAGMA table_info(users)") as cur:
            columns = {row["name"] for row in await cur.fetchall()}
        for column, definition in SCHEDULE_COLUMNS.items():
            if column not in columns:
                await db.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
        await db.commit()


async def user_exists(chat_id: int) -> bool:
    async with connect() as db:
        cur = await db.execute("SELECT 1 FROM users WHERE chat_id = ?", (chat_id,))
        return await cur.fetchone() is not None


async def find_user(chat_id: int) -> dict | None:
    async with connect() as db:
        async with db.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None


async def get_user(chat_id: int) -> dict:
    async with connect() as db:
        async with db.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            await db.execute(
                "INSERT OR IGNORE INTO users (chat_id, enabled) VALUES (?, 0)", (chat_id,)
            )
            async with db.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)) as cur:
                row = await cur.fetchone()
            await db.commit()
        return dict(row)


async def update_user(chat_id: int, **fields):
    fields = {k: v for k, v in fields.items() if k in ALLOWED}
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with connect() as db:
        await db.execute(f"UPDATE users SET {sets} WHERE chat_id = ?", (*fields.values(), chat_id))
        await db.commit()


async def scheduled_users(now: float) -> list[dict]:
    async with connect() as db:
        cur = await db.execute(
            """SELECT * FROM users WHERE chat_id > 0 AND enabled = 1 AND retry_at <= ?
               ORDER BY MAX(last_sent, schedule_after), chat_id""",
            (now,),
        )
        return [dict(r) for r in await cur.fetchall()]


async def record_schedule_result(user: dict, **fields):
    sets = ", ".join(f"{key} = ?" for key in fields if key in ALLOWED)
    if not sets or not fields.keys() <= ALLOWED:
        raise ValueError("Недопустимое поле расписания")
    async with connect() as db:
        await db.execute(
            f"UPDATE users SET {sets} WHERE chat_id = ? AND enabled = 1 AND schedule_after = ?",
            (*fields.values(), user["chat_id"], user["schedule_after"]),
        )
        await db.commit()


async def take_quota(chat_id: int, action: str, bucket: int, limit: int) -> bool:
    async with connect() as db:
        cur = await db.execute(
            """INSERT INTO usage (chat_id, action, bucket) VALUES (?, ?, ?)
               ON CONFLICT(chat_id, action) DO UPDATE SET
                   count = CASE WHEN excluded.bucket = usage.bucket THEN usage.count + 1 ELSE 1 END,
                   bucket = excluded.bucket
               WHERE excluded.bucket > usage.bucket OR
                     (excluded.bucket = usage.bucket AND usage.count < ?)""",
            (chat_id, action, bucket, limit),
        )
        await db.commit()
        return cur.rowcount == 1


async def take_digest_slot(chat_id: int, cooldown: int) -> bool:
    now = int(time.time())
    async with connect() as db:
        cur = await db.execute(
            """INSERT INTO usage (chat_id, action, bucket) VALUES (?, 'digest', ?)
               ON CONFLICT(chat_id, action) DO UPDATE SET bucket = excluded.bucket
               WHERE usage.bucket <= excluded.bucket - ?""",
            (chat_id, now, cooldown),
        )
        await db.commit()
        return cur.rowcount == 1


async def delete_user(chat_id: int):
    async with connect() as db:
        for table in ("users", "sent_news", "usage", "feedback"):
            await db.execute(f"DELETE FROM {table} WHERE chat_id = ?", (chat_id,))
        await db.commit()


async def get_sent(chat_id: int, links: list[str]) -> set[str]:
    found: set[str] = set()
    async with connect() as db:
        for i in range(0, len(links), 500):  # SQLite ограничивает число параметров в запросе
            chunk = links[i:i + 500]
            marks = ",".join("?" * len(chunk))
            cur = await db.execute(
                f"SELECT link FROM sent_news WHERE chat_id = ? AND link IN ({marks})",
                (chat_id, *chunk),
            )
            found.update(r[0] for r in await cur.fetchall())
    return found


def article_id(link: str) -> str:
    return hashlib.sha256(link.encode()).hexdigest()[:24]


async def remember_articles(chat_id: int, items: list[dict], *, mark_sent: bool):
    async with connect() as db:
        if mark_sent:
            await db.executemany(
                "INSERT OR IGNORE INTO sent_news (chat_id, link) VALUES (?, ?)",
                [(chat_id, item["link"]) for item in items],
            )
        await db.executemany(
            """INSERT INTO feedback (chat_id, article_id, title, topic, created)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(chat_id, article_id) DO UPDATE SET created = excluded.created""",
            [(chat_id, article_id(item["link"]), item["title"][:300], item["topic"], time.time())
             for item in items],
        )
        await db.execute(
            "DELETE FROM feedback WHERE chat_id = ? AND created < ?",
            (chat_id, time.time() - 30 * 86400),
        )
        await db.commit()


async def react(chat_id: int, key: str, reaction: int | None):
    async with connect() as db:
        if reaction is not None:
            await db.execute(
                "UPDATE feedback SET reaction = ?, created = ? WHERE chat_id = ? AND article_id = ?",
                (reaction, time.time(), chat_id, key),
            )
            await db.commit()
        async with db.execute(
            "SELECT title, topic FROM feedback WHERE chat_id = ? AND article_id = ?", (chat_id, key),
        ) as cur:
            return await cur.fetchone()


async def preferences(chat_id: int) -> tuple[set[str], dict[str, int]]:
    async with connect() as db:
        async with db.execute(
            "SELECT article_id, topic, reaction FROM feedback WHERE chat_id = ? AND reaction IS NOT NULL",
            (chat_id,),
        ) as cur:
            rows = await cur.fetchall()
    hidden = {row["article_id"] for row in rows if row["reaction"] == 0}
    weights: dict[str, int] = {}
    for row in rows:
        if row["topic"]:
            key = row["topic"].casefold()
            weights[key] = weights.get(key, 0) + row["reaction"]
    return hidden, weights
