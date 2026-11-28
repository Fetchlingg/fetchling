"""Async SQLite access layer (aiosqlite, WAL). See SPEC.md, "bot/db.py".

Concurrency model: one connection, one asyncio.Lock. Every statement (read or write) runs under
the lock; every write runs inside BEGIN IMMEDIATE ... COMMIT, so multi-statement operations are
atomic and no other coroutine can interleave a commit or rollback with them.
"""

from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiosqlite

log = logging.getLogger(__name__)

_DAY = 86400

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


def _now() -> int:
    return int(time.time())


def _today() -> str:
    """Quota day: current UTC date as YYYY-MM-DD."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_day_start() -> int:
    now = datetime.now(timezone.utc)
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _dict_factory(cursor: aiosqlite.Cursor, row: tuple) -> dict[str, Any]:
    return {column[0]: value for column, value in zip(cursor.description, row)}


def _enc_extra(extra: dict) -> dict:
    """Custom yt-dlp options as JSON. --download-sections becomes a function in yt-dlp: keep its ranges."""
    out = {}
    for k, v in extra.items():
        if k == "download_ranges" and callable(v):
            out[k] = {"__ranges__": [list(r) for r in (getattr(v, "ranges", None) or [])],
                      "__chapters__": [getattr(c, "pattern", c) for c in (getattr(v, "chapters", None) or [])],
                      "__from_info__": bool(getattr(v, "from_info", False))}
        else:
            out[k] = v
    return out


def _dec_extra(extra: dict | None) -> dict | None:
    if not extra or not isinstance(extra.get("download_ranges"), dict):
        return extra
    from yt_dlp.utils import download_range_func
    d = extra["download_ranges"]
    return {**extra, "download_ranges": download_range_func(
        d.get("__chapters__") or None, [tuple(r) for r in d.get("__ranges__") or []] or None,
        bool(d.get("__from_info__")))}


def _parse_json_object(text: Any) -> dict:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _parse_json_list(text: Any) -> list | None:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, list) else None


def _user_out(row: dict | None) -> dict | None:
    if row is not None:
        row["settings"] = _parse_json_object(row.get("settings"))
    return row


# Helpers that operate on a connection already held by the caller (lock held, usually in a tx).

async def _one(conn: aiosqlite.Connection, sql: str, params: tuple = ()) -> dict | None:
    cursor = await conn.execute(sql, params)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def _all(conn: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[dict]:
    cursor = await conn.execute(sql, params)
    try:
        return await cursor.fetchall()
    finally:
        await cursor.close()


async def _run(conn: aiosqlite.Connection, sql: str, params: tuple = ()) -> tuple[int, int | None]:
    """Execute a statement; returns (rowcount, lastrowid)."""
    cursor = await conn.execute(sql, params)
    try:
        return cursor.rowcount, cursor.lastrowid
    finally:
        await cursor.close()


async def _ensure_user(conn: aiosqlite.Connection, user_id: int) -> None:
    await _run(conn, "INSERT OR IGNORE INTO users (id, joined_at) VALUES (?, ?)", (user_id, _now()))


class Database:
    def __init__(self) -> None:
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._subs_path: Path | None = None

    # ----- lifecycle -------------------------------------------------------------------------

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
        from .stt_guard import SCHEMA as STT_SCHEMA
        from .ui_state import SCHEMA as UI_SCHEMA
        from .translate_guard import SCHEMA as TRANSLATE_SCHEMA
        await conn.executescript(SCHEMA + STT_SCHEMA + UI_SCHEMA + TRANSLATE_SCHEMA)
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
        old = await _all(conn, "SELECT id, url, key FROM downloads WHERE user_id IS NOT NULL "
                               "OR (key LIKE '%:_%') OR (url LIKE 'http%://%/_%')")
        for r in old:
            try:
                host = urlsplit(r["url"] or "").hostname or ""
            except ValueError:
                host = ""
            k = r["key"] or ""
            await _run(conn, "UPDATE downloads SET user_id = NULL, url = ?, key = ? WHERE id = ?",
                       (f"https://{host}/" if host else "", (k.split(":", 1)[0] + ":") if ":" in k else "", r["id"]))
        if old:
            log.info("privacy: anonymised %d old download stat rows", len(old))

        cols = {r["name"] for r in await _all(conn, "PRAGMA table_info(feed_deliveries)")}
        if "attempts" not in cols:
            await _run(conn, "ALTER TABLE feed_deliveries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")

    # ----- grants file (human-readable mirror of access_until; restores grants into a lost/reset DB) ----

    async def _import_subs(self) -> None:
        try:
            data = json.loads(self._subs_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("grants.json unreadable, not imported", exc_info=True)
            return

        async def fn(conn: aiosqlite.Connection) -> int:
            # Only a database without any grant history is restored; otherwise the DB is the truth
            # (a stale mirror left by a crash must never undo a /revoke).
            if await _all(conn, "SELECT 1 FROM users WHERE access_until != 0 LIMIT 1"):
                return 0
            n = 0
            for uid, entry in (data.items() if isinstance(data, dict) else []):
                try:
                    uid, until = int(uid), int(entry["until"])
                except (KeyError, TypeError, ValueError):
                    continue
                await _ensure_user(conn, uid)
                rowcount, _ = await _run(
                    conn, "UPDATE users SET access_until = ? WHERE id = ? AND access_until < ?", (until, uid, until))
                n += rowcount
            return n

        restored = await self._tx(fn)
        if restored:
            log.info("restored %d grant(s) from %s", restored, self._subs_path)

    async def _export_subs(self) -> None:
        rows = await self._read(
            "SELECT id, username, first_name, access_until FROM users WHERE access_until > 0 ORDER BY id")
        data = {
            str(r["id"]): {
                "until": int(r["access_until"]),
                "until_utc": datetime.fromtimestamp(int(r["access_until"]), timezone.utc).strftime("%Y-%m-%d %H:%M"),
                "username": r["username"], "first_name": r["first_name"],
            }
            for r in rows
        }
        tmp = self._subs_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._subs_path)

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

    # ----- transaction plumbing --------------------------------------------------------------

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

    # ----- users -----------------------------------------------------------------------------

    async def upsert_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        now = _now()

        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(
                conn,
                "INSERT INTO users (id, username, first_name, joined_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET username = excluded.username, "
                "first_name = excluded.first_name",
                (user_id, username, first_name, now),
            )

        await self._tx(fn)

    async def get_user(self, user_id: int) -> dict | None:
        row = await self._read("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
        return _user_out(row)

    async def set_settings(self, user_id: int, settings: dict) -> None:
        payload = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))

        async def fn(conn: aiosqlite.Connection) -> None:
            await _ensure_user(conn, user_id)
            await _run(conn, "UPDATE users SET settings = ? WHERE id = ?", (payload, user_id))

        await self._tx(fn)

    async def has_access(self, user_id: int) -> bool:
        row = await self._read("SELECT access_until FROM users WHERE id = ?", (user_id,), one=True)
        return row is not None and int(row["access_until"]) > _now()

    async def grant_access(self, user_id: int, days: int) -> int:
        """Give `user_id` access for `days` from now (or from the end of their current access). Returns the end."""
        async def fn(conn: aiosqlite.Connection) -> int:
            now = _now()
            await _ensure_user(conn, user_id)
            row = await _one(conn, "SELECT access_until FROM users WHERE id = ?", (user_id,))
            if int(row["access_until"] or 0) <= now:
                # access was off: uploads queued meanwhile never arrive (same transaction as the grant)
                await _run(conn, "DELETE FROM feed_deliveries WHERE user_id = ?", (user_id,))
            base = max(now, int(row["access_until"] or 0))
            new_until = min(base + int(days) * _DAY, now + 36500 * _DAY)
            await _run(conn, "UPDATE users SET access_until = ? WHERE id = ?", (new_until, user_id))
            return new_until

        until = await self._tx(fn)
        await self._export_subs()
        return until

    async def set_access_until(self, user_id: int, ts: int) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _ensure_user(conn, user_id)
            await _run(conn, "UPDATE users SET access_until = ? WHERE id = ?", (int(ts), user_id))

        await self._tx(fn)
        await self._export_subs()

    async def list_granted(self) -> list[dict]:
        """Everyone whose access hasn't ended yet, soonest end first."""
        return await self._read(
            "SELECT id, username, first_name, access_until FROM users WHERE access_until > ? "
            "ORDER BY access_until, id", (_now(),))

    async def try_consume_quota(self, user_id: int, limit: int) -> bool:
        """Atomically count one download for today (UTC). limit <= 0 means unlimited (still counted)."""

        async def fn(conn: aiosqlite.Connection) -> bool:
            today = _today()
            await _ensure_user(conn, user_id)
            row = await _one(conn, "SELECT day, day_count FROM users WHERE id = ?", (user_id,))
            day_count = int(row["day_count"]) if row["day"] == today else 0
            allowed = not (limit > 0 and day_count >= limit)
            new_count = day_count + 1 if allowed else day_count
            await _run(
                conn,
                "UPDATE users SET day = ?, day_count = ?, total_count = total_count + ? WHERE id = ?",
                (today, new_count, 1 if allowed else 0, user_id),
            )
            return allowed

        return await self._tx(fn)

    async def get_usage_today(self, user_id: int) -> int:
        row = await self._read("SELECT day, day_count FROM users WHERE id = ?", (user_id,), one=True)
        if row is None or row["day"] != _today():
            return 0
        return int(row["day_count"])

    async def all_user_ids(self, only_active_days: int | None = None) -> list[int]:
        """All user ids, or (with only_active_days=N) users whose last quota day falls in the last N days."""
        if only_active_days is None:
            rows = await self._read("SELECT id FROM users ORDER BY id")
        else:
            cutoff = (datetime.now(timezone.utc).date() - timedelta(days=max(0, only_active_days - 1)))
            rows = await self._read(
                "SELECT id FROM users WHERE day >= ? ORDER BY id", (cutoff.isoformat(),)
            )
        return [int(row["id"]) for row in rows]

    # ----- cache -----------------------------------------------------------------------------

    async def cache_get(self, key: str) -> list[dict] | None:
        async def fn(conn: aiosqlite.Connection) -> list[dict] | None:
            row = await _one(conn, "SELECT media FROM cache WHERE key = ?", (key,))
            if row is None:
                return None
            await _run(conn, "UPDATE cache SET hits = hits + 1 WHERE key = ?", (key,))
            return _parse_json_list(row["media"])

        return await self._tx(fn)

    async def cache_put(self, key: str, media: list[dict], title: str | None, size: int | None) -> None:
        payload = json.dumps(media, ensure_ascii=False, separators=(",", ":"))
        now = _now()

        async def fn(conn: aiosqlite.Connection) -> None:
            # hits are kept when an entry is refreshed
            await _run(
                conn,
                "INSERT INTO cache (key, media, title, size, created_at, hits) VALUES (?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(key) DO UPDATE SET media = excluded.media, title = excluded.title, "
                "size = excluded.size, created_at = excluded.created_at",
                (key, payload, title, size, now),
            )

        await self._tx(fn)

    async def cache_delete_exact(self, key: str) -> int:
        async def fn(conn: aiosqlite.Connection) -> int:
            rowcount, _ = await _run(conn, "DELETE FROM cache WHERE key = ?", (key,))
            return rowcount

        return await self._tx(fn)

    async def cache_delete(self, key_prefix: str) -> int:
        """Delete entries whose key starts with key_prefix (exact, case-sensitive). Returns count."""
        length = len(key_prefix)

        async def fn(conn: aiosqlite.Connection) -> int:
            rowcount, _ = await _run(
                conn, "DELETE FROM cache WHERE substr(key, 1, ?) = ?", (length, key_prefix)
            )
            return rowcount

        return await self._tx(fn)

    async def alias_get(self, url: str) -> str | None:
        row = await self._read("SELECT base FROM url_alias WHERE url = ?", (url,), one=True)
        return row["base"] if row else None

    async def pending_add(self, user_id: int, chat_id: int, url: str, choice: str, reply_to: int | None,
                          extra: dict | None, meta: dict | None) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "DELETE FROM pending_requests WHERE user_id = ? AND url = ? AND choice = ?",
                       (user_id, url, choice))
            await _run(conn, "INSERT INTO pending_requests (user_id, chat_id, url, choice, reply_to, extra, meta, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (user_id, chat_id, url, choice, reply_to, json.dumps(_enc_extra(extra)) if extra else None,
                        json.dumps(meta) if meta else None, _now()))

        await self._tx(fn)

    async def pending_peek(self, after_id: int = 0, max_age: int = 900, limit: int = 50) -> list[dict]:
        """Saved requests newer than `after_id`, still in the table (old ones are dropped). The caller removes
        each row with pending_remove() only when it starts it, so a second crash loses nothing."""
        async def fn(conn: aiosqlite.Connection) -> list[dict]:
            await _run(conn, "DELETE FROM pending_requests WHERE created_at < ?", (_now() - max_age,))
            return await _all(conn, "SELECT * FROM pending_requests WHERE id > ? ORDER BY id LIMIT ?",
                              (after_id, limit))

        rows = await self._tx(fn)
        for r in rows:
            r["extra"] = _dec_extra(_parse_json_object(r.get("extra"))) or None
            r["meta"] = _parse_json_object(r.get("meta")) or None
        return rows

    async def pending_take(self, max_age: int = 900, limit: int = 50) -> list[dict]:
        """Remove and return the saved requests that are still fresh (older ones are dropped)."""
        async def fn(conn: aiosqlite.Connection) -> list[dict]:
            await _run(conn, "DELETE FROM pending_requests WHERE created_at < ?", (_now() - max_age,))
            rows = await _all(conn, "SELECT * FROM pending_requests ORDER BY id LIMIT ?", (limit,))
            for r in rows:
                await _run(conn, "DELETE FROM pending_requests WHERE id = ?", (r["id"],))
            return rows

        rows = await self._tx(fn)
        for r in rows:
            r["extra"] = _dec_extra(_parse_json_object(r.get("extra"))) or None
            r["meta"] = _parse_json_object(r.get("meta")) or None
        return rows

    # ----- persistent live / premiere waits (clock is injected by the polling service) ------------
    async def live_add(self, user_id, chat_id, url, choice, reply_to, extra, meta, title, now, limit) -> bool:
        async def fn(conn):
            old = await _one(conn, 'SELECT id FROM live_waits WHERE user_id=? AND url=? AND choice=?',
                             (user_id, url, choice))
            if old:
                return True
            count = await _one(conn, 'SELECT COUNT(*) AS n FROM live_waits WHERE user_id=?', (user_id,))
            if count['n'] >= limit:
                return False
            await _run(conn, 'INSERT INTO live_waits (user_id,chat_id,url,choice,reply_to,extra,meta,title,created_at,next_check) '
                            'VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (user_id, chat_id, url, choice, reply_to, json.dumps(extra), json.dumps(meta), title, now, now+120))
            return True
        return await self._tx(fn)

    async def live_list(self, user_id=None, now=None):
        if user_id is not None:
            return await self._read('SELECT * FROM live_waits WHERE user_id=? ORDER BY id', (user_id,))
        return await self._read("SELECT * FROM live_waits WHERE status='waiting' AND next_check<=? ORDER BY next_check LIMIT 50",
                                (now,))

    async def live_update(self, row_id, next_check, attempts):
        async def fn(conn):
            await _run(conn, "UPDATE live_waits SET next_check=?,attempts=? WHERE id=? AND status='waiting'",
                       (next_check, attempts, row_id))
        await self._tx(fn)

    async def live_claim(self, row_id, choice=None, extra=None) -> int | None:
        """Atomically hand a ready wait to the existing restart request queue.
        No crash window between removing the wait and persisting the download."""
        async def fn(conn):
            row = await _one(conn, "SELECT * FROM live_waits WHERE id=? AND status='waiting'", (row_id,))
            if row is None:
                return None
            if choice is not None:
                row['choice'], row['extra'] = choice, json.dumps(extra)
            await _run(conn, 'DELETE FROM pending_requests WHERE user_id=? AND url=? AND choice=?',
                       (row['user_id'], row['url'], row['choice']))
            _, pending_id = await _run(conn, 'INSERT INTO pending_requests '
                '(user_id,chat_id,url,choice,reply_to,extra,meta,created_at) VALUES (?,?,?,?,?,?,?,?)',
                (row['user_id'], row['chat_id'], row['url'], row['choice'], row['reply_to'], row['extra'], row['meta'], _now()))
            await _run(conn, 'DELETE FROM live_waits WHERE id=?', (row_id,))
            return pending_id
        return await self._tx(fn)

    async def pending_remove(self, row_id):
        async def fn(conn):
            await _run(conn, 'DELETE FROM pending_requests WHERE id=?', (row_id,))
        await self._tx(fn)

    async def live_remove(self, user_id, row_id=None) -> int:
        async def fn(conn):
            sql, args = 'DELETE FROM live_waits WHERE user_id=?', (user_id,)
            if row_id is not None:
                sql, args = sql + ' AND id=?', args + (row_id,)
            count, _ = await _run(conn, sql, args)
            return count
        return await self._tx(fn)

    async def alias_put(self, url: str, base: str) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "INSERT OR REPLACE INTO url_alias (url, base) VALUES (?, ?)", (url, base))

        await self._tx(fn)

    async def feed_stage(self, url, seen, title, deliveries):
        async def fn(conn):
            for uid, eid, entry, kind in deliveries:
                # only while they still follow it: an unfollow during the check must not bring rows back
                await _run(conn, "INSERT OR IGNORE INTO feed_deliveries "
                    "(user_id,feed_url,entry_id,entry,kind,title) SELECT ?,?,?,?,?,? WHERE EXISTS "
                    "(SELECT 1 FROM subscriptions WHERE user_id=? AND feed_url=?)",
                    (uid,url,eid,json.dumps(entry),kind,title or url,uid,url))
            await _run(conn, "UPDATE feeds SET seen=?,title=COALESCE(?,title),last_check=?,fails=0 WHERE url=?",
                       (json.dumps(seen[:500]),title,_now(),url))
        await self._tx(fn)

    async def feed_pending(self, url):
        return await self._read("SELECT * FROM feed_deliveries WHERE feed_url = ? ORDER BY rowid", (url,))

    async def still_following(self, user_id: int, url: str) -> bool:
        return bool(await self._read("SELECT 1 FROM subscriptions WHERE user_id = ? AND feed_url = ?",
                                     (user_id, url)))

    async def feed_ack(self, uid, url, eid):
        async def fn(conn):
            await _run(conn, "DELETE FROM feed_deliveries WHERE user_id=? AND feed_url=? AND entry_id=?", (uid,url,eid))
        await self._tx(fn)

    async def feed_failed(self, uid, url, eid, max_attempts):
        """Count a failed delivery; drop the item once it has used all its tries. True if it was dropped."""
        async def fn(conn):
            await _run(conn, "UPDATE feed_deliveries SET attempts=attempts+1 WHERE user_id=? AND feed_url=? AND entry_id=?",
                       (uid,url,eid))
            n, _ = await _run(conn, "DELETE FROM feed_deliveries WHERE user_id=? AND feed_url=? AND entry_id=? AND attempts>=?",
                              (uid,url,eid,max_attempts))
            return n > 0
        return await self._tx(fn)

    # ----- download history (strictly per user) -----------------------------------------------

    HISTORY_KEEP = 300  # newest entries kept per user

    async def history_add(self, user_id: int, chat_id: int, msg_ids: list[int], url: str, key: str,
                          title: str | None, kind: str) -> None:
        if not msg_ids:
            return
        now = _now()
        payload = json.dumps([int(m) for m in msg_ids])

        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "INSERT INTO history (user_id, chat_id, msg_ids, url, key, title, kind, created_at, "
                             "last_msg) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (user_id, chat_id, payload, url, key, (title or "")[:300], kind, now, int(msg_ids[-1])))
            await _run(conn, "DELETE FROM history WHERE user_id = ? AND id NOT IN "
                             "(SELECT id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
                       (user_id, user_id, self.HISTORY_KEEP))

        await self._tx(fn)

    async def history_page(self, user_id: int, offset: int, limit: int) -> tuple[list[dict], int]:
        """(rows newest first, total count) - ONLY this user's rows."""
        async with self._lock:
            rows = await _all(self._c, "SELECT id, title, kind, created_at FROM history WHERE user_id = ? "
                                       "ORDER BY id DESC LIMIT ? OFFSET ?", (user_id, limit, max(0, offset)))
            total = await _one(self._c, "SELECT COUNT(*) AS n FROM history WHERE user_id = ?", (user_id,))
        return rows, int(total["n"]) if total else 0

    async def history_get(self, user_id: int, entry_id: int) -> dict | None:
        """One history row, only if it belongs to `user_id` (the ownership check lives in the SQL itself)."""
        row = await self._read("SELECT * FROM history WHERE id = ? AND user_id = ?", (entry_id, user_id), one=True)
        if row is not None:
            row["msg_ids"] = _parse_json_list(row.get("msg_ids")) or []
        return row

    async def history_update_msgs(self, user_id: int, entry_id: int, msg_ids: list[int]) -> None:
        payload = json.dumps([int(m) for m in msg_ids])

        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "UPDATE history SET msg_ids = ?, last_msg = ? WHERE id = ? AND user_id = ?",
                       (payload, int(msg_ids[-1]) if msg_ids else None, entry_id, user_id))

        await self._tx(fn)

    async def history_by_msg(self, user_id: int, msg_id: int) -> dict | None:
        """The history row whose buttons sit on message `msg_id` in this user's chat (owner-checked in SQL)."""
        return await self._read("SELECT * FROM history WHERE user_id = ? AND last_msg = ? ORDER BY id DESC LIMIT 1",
                                (user_id, msg_id), one=True)

    async def history_delete(self, user_id: int, entry_id: int) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "DELETE FROM history WHERE id = ? AND user_id = ?", (entry_id, user_id))

        await self._tx(fn)

    async def history_clear(self, user_id: int) -> int:
        async def fn(conn: aiosqlite.Connection) -> int:
            n, _ = await _run(conn, "DELETE FROM history WHERE user_id = ?", (user_id,))
            return n

        return await self._tx(fn)

    # ----- channel / playlist subscriptions ----------------------------------------------------

    async def sub_add(self, user_id: int, feed_url: str, kind: str, title: str | None, seen: list[str],
                      *, limit: int = 0) -> bool | None:
        """Follow a feed, marking its current entries seen. False for a duplicate, None at the cap."""
        now = _now()
        seen_json = json.dumps(seen[:500])

        async def fn(conn: aiosqlite.Connection) -> bool | None:
            if limit:
                if await _one(conn, "SELECT 1 FROM subscriptions WHERE user_id = ? AND feed_url = ?",
                              (user_id, feed_url)):
                    return False
                row = await _one(conn, "SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (user_id,))
                if row and row["n"] >= limit:
                    return None
            await _run(conn, "INSERT OR IGNORE INTO feeds (url, title, seen, last_check) VALUES (?, ?, ?, ?)",
                       (feed_url, title, seen_json, now))
            n, _ = await _run(conn, "INSERT OR IGNORE INTO subscriptions (user_id, feed_url, kind, created_at) "
                                    "VALUES (?, ?, ?, ?)", (user_id, feed_url, kind, now))
            return n > 0

        return await self._tx(fn)

    async def sub_list(self, user_id: int) -> list[dict]:
        return await self._read(
            "SELECT s.id, s.feed_url, s.kind, s.created_at, f.title FROM subscriptions s "
            "LEFT JOIN feeds f ON f.url = s.feed_url WHERE s.user_id = ? ORDER BY s.id", (user_id,))

    async def sub_count(self, user_id: int) -> int:
        row = await self._read("SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (user_id,), one=True)
        return int(row["n"]) if row else 0

    async def forget_follows(self, user_id: int) -> None:
        """Drop a person's followed feeds, queued feed deliveries and live-stream waits (used by /revoke)."""
        async def fn(conn: aiosqlite.Connection) -> None:
            for table in ("subscriptions", "feed_deliveries", "live_waits"):
                await _run(conn, f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            await _run(conn, "DELETE FROM feeds WHERE url NOT IN (SELECT feed_url FROM subscriptions)")

        await self._tx(fn)

    async def sub_remove(self, user_id: int, sub_id: int) -> bool:
        async def fn(conn: aiosqlite.Connection) -> bool:
            n, _ = await _run(conn, "DELETE FROM subscriptions WHERE id = ? AND user_id = ?", (sub_id, user_id))
            await _run(conn, "DELETE FROM feed_deliveries WHERE user_id=? AND feed_url NOT IN (SELECT feed_url FROM subscriptions WHERE user_id=?)", (user_id,user_id))
            await _run(conn, "DELETE FROM feeds WHERE url NOT IN (SELECT feed_url FROM subscriptions)")
            return n > 0

        return await self._tx(fn)

    async def feeds_due(self, older_than: int, limit: int = 50, owners: frozenset[int] | None = None) -> list[dict]:
        """Feeds to check now. With `owners`, only feeds someone may still use (an owner or an unexpired grant)."""
        if owners is None:
            rows = await self._read("SELECT * FROM feeds WHERE last_check <= ? ORDER BY last_check LIMIT ?",
                                    (older_than, limit))
        else:
            ids = sorted(int(i) for i in owners) or [0]
            marks = ",".join("?" * len(ids))
            rows = await self._read(
                "SELECT * FROM feeds f WHERE f.last_check <= ? AND EXISTS (SELECT 1 FROM subscriptions s "
                "LEFT JOIN users u ON u.id = s.user_id WHERE s.feed_url = f.url AND "
                f"(s.user_id IN ({marks}) OR u.access_until > ?)) ORDER BY f.last_check LIMIT ?",
                (older_than, *ids, _now(), limit))
        for r in rows:
            r["seen"] = _parse_json_list(r.get("seen")) or []
        return rows

    async def feed_subscribers(self, feed_url: str) -> list[dict]:
        return await self._read(
            "SELECT s.id, s.user_id, s.kind, u.username, u.first_name, u.access_until FROM subscriptions s "
            "LEFT JOIN users u ON u.id = s.user_id WHERE s.feed_url = ?", (feed_url,))

    async def feed_update(self, feed_url: str, *, seen: list[str] | None = None, title: str | None = None,
                          failed: bool = False) -> None:
        now = _now()

        async def fn(conn: aiosqlite.Connection) -> None:
            if failed:
                await _run(conn, "UPDATE feeds SET last_check = ?, fails = fails + 1 WHERE url = ?", (now, feed_url))
                return
            await _run(conn, "UPDATE feeds SET last_check = ?, fails = 0, seen = COALESCE(?, seen), "
                             "title = COALESCE(?, title) WHERE url = ?",
                       (now, json.dumps(seen[:500]) if seen is not None else None, title, feed_url))

        await self._tx(fn)

    # ----- health ------------------------------------------------------------------------------

    async def recent_downloads(self, since: int) -> list[dict]:
        return await self._read("SELECT url, key, ok, error, cached FROM downloads WHERE created_at >= ?", (since,))

    # ----- stats -----------------------------------------------------------------------------

    async def log_download(
        self, user_id: int | None, url: str, key: str, cached: bool, ok: bool, error: str | None
    ) -> None:
        # Health stats only need the site: store "https://host/" and the extractor name, no user id,
        # path or media id, so backups never contain who downloaded what.
        now = _now()
        user_id = None
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        url = f"https://{host}/" if host else ""
        key = (key.split(":", 1)[0] + ":") if key and ":" in key else ""

        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(
                conn,
                "INSERT INTO downloads (user_id, url, key, cached, ok, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, url, key, 1 if cached else 0, 1 if ok else 0, error, now),
            )

        await self._tx(fn)

    async def stats(self) -> dict:
        now = _now()
        today = _today()
        day_start = _utc_day_start()

        async with self._lock:
            conn = self._c

            async def count(sql: str, params: tuple = ()) -> int:
                row = await _one(conn, sql, params)
                return int(row["n"]) if row else 0

            users_total = await count("SELECT COUNT(*) AS n FROM users")
            users_granted = await count(
                "SELECT COUNT(*) AS n FROM users WHERE access_until > ?", (now,)
            )
            users_today = await count("SELECT COUNT(*) AS n FROM users WHERE day = ?", (today,))
            downloads_today = await count(
                "SELECT COUNT(*) AS n FROM downloads WHERE created_at >= ?", (day_start,)
            )
            downloads_total = await count("SELECT COUNT(*) AS n FROM downloads")
            cache_hits_today = await count(
                "SELECT COUNT(*) AS n FROM downloads WHERE cached = 1 AND created_at >= ?", (day_start,)
            )
            cache_entries = await count("SELECT COUNT(*) AS n FROM cache")

        return {
            "users_total": users_total,
            "users_granted": users_granted,
            "users_today": users_today,
            "downloads_today": downloads_today,
            "downloads_total": downloads_total,
            "cache_hits_today": cache_hits_today,
            "cache_entries": cache_entries,
        }
