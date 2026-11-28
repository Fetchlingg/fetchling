"""SQLite queries for queues."""

from __future__ import annotations

import json

import aiosqlite

from .common import (
    _all,
    _dec_extra,
    _enc_extra,
    _now,
    _one,
    _parse_json_object,
    _run,
)


class QueuesMixin:
    async def pending_add(
        self,
        user_id: int,
        chat_id: int,
        url: str,
        choice: str,
        reply_to: int | None,
        extra: dict | None,
        meta: dict | None,
    ) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(
                conn,
                "DELETE FROM pending_requests WHERE user_id = ? AND url = ? AND choice = ?",
                (user_id, url, choice),
            )
            await _run(
                conn,
                "INSERT INTO pending_requests (user_id, chat_id, url, choice, reply_to, extra, meta, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    chat_id,
                    url,
                    choice,
                    reply_to,
                    json.dumps(_enc_extra(extra)) if extra else None,
                    json.dumps(meta) if meta else None,
                    _now(),
                ),
            )

        await self._tx(fn)

    async def pending_peek(self, after_id: int = 0, max_age: int = 900, limit: int = 50) -> list[dict]:
        """Saved requests newer than `after_id`, still in the table (old ones are dropped). The caller removes
        each row with pending_remove() only when it starts it, so a second crash loses nothing."""

        async def fn(conn: aiosqlite.Connection) -> list[dict]:
            await _run(conn, "DELETE FROM pending_requests WHERE created_at < ?", (_now() - max_age,))
            return await _all(
                conn, "SELECT * FROM pending_requests WHERE id > ? ORDER BY id LIMIT ?", (after_id, limit)
            )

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

    async def live_add(self, user_id, chat_id, url, choice, reply_to, extra, meta, title, now, limit) -> bool:
        async def fn(conn):
            old = await _one(
                conn, "SELECT id FROM live_waits WHERE user_id=? AND url=? AND choice=?", (user_id, url, choice)
            )
            if old:
                return True
            count = await _one(conn, "SELECT COUNT(*) AS n FROM live_waits WHERE user_id=?", (user_id,))
            if count["n"] >= limit:
                return False
            await _run(
                conn,
                "INSERT INTO live_waits (user_id,chat_id,url,choice,reply_to,extra,meta,title,created_at,next_check) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (user_id, chat_id, url, choice, reply_to, json.dumps(extra), json.dumps(meta), title, now, now + 120),
            )
            return True

        return await self._tx(fn)

    async def live_list(self, user_id=None, now=None):
        if user_id is not None:
            return await self._read("SELECT * FROM live_waits WHERE user_id=? ORDER BY id", (user_id,))
        return await self._read(
            "SELECT * FROM live_waits WHERE status='waiting' AND next_check<=? ORDER BY next_check LIMIT 50", (now,)
        )

    async def live_update(self, row_id, next_check, attempts):
        async def fn(conn):
            await _run(
                conn,
                "UPDATE live_waits SET next_check=?,attempts=? WHERE id=? AND status='waiting'",
                (next_check, attempts, row_id),
            )

        await self._tx(fn)

    async def live_claim(self, row_id, choice=None, extra=None) -> int | None:
        """Atomically hand a ready wait to the existing restart request queue.
        No crash window between removing the wait and persisting the download."""

        async def fn(conn):
            row = await _one(conn, "SELECT * FROM live_waits WHERE id=? AND status='waiting'", (row_id,))
            if row is None:
                return None
            if choice is not None:
                row["choice"], row["extra"] = choice, json.dumps(extra)
            await _run(
                conn,
                "DELETE FROM pending_requests WHERE user_id=? AND url=? AND choice=?",
                (row["user_id"], row["url"], row["choice"]),
            )
            _, pending_id = await _run(
                conn,
                "INSERT INTO pending_requests "
                "(user_id,chat_id,url,choice,reply_to,extra,meta,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    row["user_id"],
                    row["chat_id"],
                    row["url"],
                    row["choice"],
                    row["reply_to"],
                    row["extra"],
                    row["meta"],
                    _now(),
                ),
            )
            await _run(conn, "DELETE FROM live_waits WHERE id=?", (row_id,))
            return pending_id

        return await self._tx(fn)

    async def pending_remove(self, row_id):
        async def fn(conn):
            await _run(conn, "DELETE FROM pending_requests WHERE id=?", (row_id,))

        await self._tx(fn)

    async def live_remove(self, user_id, row_id=None) -> int:
        async def fn(conn):
            sql, args = "DELETE FROM live_waits WHERE user_id=?", (user_id,)
            if row_id is not None:
                sql, args = sql + " AND id=?", args + (row_id,)
            count, _ = await _run(conn, sql, args)
            return count

        return await self._tx(fn)
