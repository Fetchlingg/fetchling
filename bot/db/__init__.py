"""Async SQLite access layer.

Concurrency model: one connection, one asyncio.Lock. Every statement (read or write) runs under
the lock; every write runs inside BEGIN IMMEDIATE ... COMMIT, so multi-statement operations are
atomic and no other coroutine can interleave a commit or rollback with them.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import aiosqlite

from .cache import CacheMixin
from .common import _all, _dict_factory
from .common import _dec_extra as _dec_extra
from .common import _enc_extra as _enc_extra
from .common import _one as _one
from .common import _run as _run
from .feeds import FeedsMixin
from .history import HistoryMixin
from .queues import QueuesMixin
from .scheduled import SCHEMA as SCHEDULED_SCHEMA
from .scheduled import ScheduledMixin
from .stats import StatsMixin
from .users import UsersMixin

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    joined_at INTEGER,
    access_until INTEGER NOT NULL DEFAULT 0,   -- set by /grant, cleared by /revoke (the owner never needs it)
    settings TEXT NOT NULL DEFAULT '{}',
    day TEXT NOT NULL DEFAULT '',
    day_count INTEGER NOT NULL DEFAULT 0,
    total_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    media TEXT NOT NULL,
    title TEXT,
    size INTEGER,
    created_at INTEGER,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS url_alias (
    url TEXT PRIMARY KEY,
    base TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    url TEXT,
    key TEXT,
    cached INTEGER,
    ok INTEGER,
    error TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_ids TEXT NOT NULL,           -- JSON list of the delivered message ids in the user's own chat
    url TEXT,
    key TEXT,                        -- cache key (base|choice token) used to re-send / re-download
    title TEXT,
    kind TEXT,                       -- video | audio | document
    created_at INTEGER,
    last_msg INTEGER                 -- the message carrying the buttons (lets old buttons find their link)
);
CREATE TABLE IF NOT EXISTS feeds (
    url TEXT PRIMARY KEY,            -- normalized channel / playlist URL
    title TEXT,
    seen TEXT NOT NULL DEFAULT '[]', -- JSON list of entry ids already known (newest first, capped)
    last_check INTEGER NOT NULL DEFAULT 0,
    fails INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    feed_url TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'video',  -- video | audio
    created_at INTEGER,
    target_chat_id INTEGER,
    UNIQUE(user_id, feed_url)
);
CREATE TABLE IF NOT EXISTS feed_deliveries (
    user_id INTEGER NOT NULL, feed_url TEXT NOT NULL, entry_id TEXT NOT NULL,
    entry TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(user_id, feed_url, entry_id)
);
-- downloads that a restart cut short or refused: started again by the bot once it is back
CREATE TABLE IF NOT EXISTS pending_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, url TEXT NOT NULL, choice TEXT NOT NULL,
    reply_to INTEGER, extra TEXT, meta TEXT, created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id, id);
CREATE TABLE IF NOT EXISTS live_waits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, url TEXT NOT NULL, choice TEXT NOT NULL,
    reply_to INTEGER, extra TEXT, meta TEXT, title TEXT,
    created_at INTEGER NOT NULL, next_check INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting', attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE(user_id, url, choice)
);
CREATE INDEX IF NOT EXISTS idx_live_due ON live_waits(status, next_check);
CREATE INDEX IF NOT EXISTS idx_history_msg ON history(user_id, last_msg);
CREATE INDEX IF NOT EXISTS idx_subs_feed ON subscriptions(feed_url);
CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at);
"""

# Columns added after the first release. Each is ALTERed onto an existing `users` table if missing,
# so upgrading never loses data and a fresh DB ends up identical. (name, column definition)
_USER_MIGRATIONS: tuple[tuple[str, str], ...] = (("access_until", "INTEGER NOT NULL DEFAULT 0"),)


class Database(UsersMixin, CacheMixin, QueuesMixin, FeedsMixin, HistoryMixin, StatsMixin, ScheduledMixin):
    def __init__(self) -> None:
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._subs_path: Path | None = None

    @property
    def _c(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected; call connect() first")
        return self._conn

    async def connect(self, path: Path) -> None:
        if self._conn is not None:
            raise RuntimeError("Database is already connected")
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(path))
        conn.row_factory = _dict_factory
        await _run(conn, "PRAGMA journal_mode=WAL")
        await _run(conn, "PRAGMA synchronous=NORMAL")
        from ..stt_guard import SCHEMA as STT_SCHEMA
        from ..translate_guard import SCHEMA as TRANSLATE_SCHEMA
        from ..ui_state import SCHEMA as UI_SCHEMA

        await conn.executescript(SCHEMA + STT_SCHEMA + UI_SCHEMA + TRANSLATE_SCHEMA + SCHEDULED_SCHEMA)
        await self._migrate(conn)
        await conn.commit()
        self._conn = conn
        self._subs_path = path.parent / "grants.json"
        await self._import_subs()
        log.info("database opened: %s", path)

    @staticmethod
    async def _migrate(conn: aiosqlite.Connection) -> None:
        """Add columns introduced after the first release (idempotent; never drops/rewrites data)."""
        cols = {r["name"] for r in await _all(conn, "PRAGMA table_info(users)")}
        for name, ddl in _USER_MIGRATIONS:
            if name not in cols:
                await _run(conn, f"ALTER TABLE users ADD COLUMN {name} {ddl}")
                log.info("migrated users table: added column %s", name)

        await _run(conn, "CREATE INDEX IF NOT EXISTS idx_users_access ON users(access_until)")
        # Older versions kept user ids, full links and media ids in the download stats: keep only the site.
        old = await _all(
            conn,
            "SELECT id, url, key FROM downloads WHERE user_id IS NOT NULL "
            "OR (key LIKE '%:_%') OR (url LIKE 'http%://%/_%')",
        )
        for r in old:
            try:
                host = urlsplit(r["url"] or "").hostname or ""
            except ValueError:
                host = ""
            k = r["key"] or ""
            await _run(
                conn,
                "UPDATE downloads SET user_id = NULL, url = ?, key = ? WHERE id = ?",
                (f"https://{host}/" if host else "", (k.split(":", 1)[0] + ":") if ":" in k else "", r["id"]),
            )
        if old:
            log.info("privacy: anonymised %d old download stat rows", len(old))

        cols = {r["name"] for r in await _all(conn, "PRAGMA table_info(feed_deliveries)")}
        if "attempts" not in cols:
            await _run(conn, "ALTER TABLE feed_deliveries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")

        cols = {r["name"] for r in await _all(conn, "PRAGMA table_info(subscriptions)")}
        if "target_chat_id" not in cols:
            await _run(conn, "ALTER TABLE subscriptions ADD COLUMN target_chat_id INTEGER")

        cols = {r["name"] for r in await _all(conn, "PRAGMA table_info(scheduled_downloads)")}
        for name, ddl in (
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("delivered", "INTEGER NOT NULL DEFAULT 0"),
            ("pick", "TEXT"),
        ):
            if name not in cols:
                await _run(conn, f"ALTER TABLE scheduled_downloads ADD COLUMN {name} {ddl}")
        await _run(
            conn,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_scheduled_pick ON scheduled_downloads(pick) WHERE pick IS NOT NULL",
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def backup_to(self, dest: Path) -> None:
        """Write a consistent copy of the live database to `dest` (SQLite online backup; the bot keeps running)."""
        dest = Path(dest)
        dest.unlink(missing_ok=True)
        async with self._lock:
            async with aiosqlite.connect(str(dest)) as out:
                await self._c.backup(out)

    async def _tx(self, fn: Callable[[aiosqlite.Connection], Awaitable[Any]]) -> Any:
        """Run fn(conn) under the lock inside BEGIN IMMEDIATE; commit on success, rollback on error."""
        async with self._lock:
            conn = self._c
            await _run(conn, "BEGIN IMMEDIATE")
            try:
                result = await fn(conn)
                await conn.commit()
                return result
            except BaseException:
                await conn.rollback()
                raise

    async def _read(self, sql: str, params: tuple = (), *, one: bool = False) -> Any:
        async with self._lock:
            if one:
                return await _one(self._c, sql, params)
            return await _all(self._c, sql, params)
