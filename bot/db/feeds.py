"""SQLite queries for feeds."""

from __future__ import annotations

import json

import aiosqlite

from .common import (
    _now,
    _one,
    _parse_json_list,
    _run,
)


class FeedsMixin:
    async def feed_stage(self, url, seen, title, deliveries):
        async def fn(conn):
            for uid, eid, entry, kind in deliveries:
                # only while they still follow it: an unfollow during the check must not bring rows back
                await _run(
                    conn,
                    "INSERT OR IGNORE INTO feed_deliveries "
                    "(user_id,feed_url,entry_id,entry,kind,title) SELECT ?,?,?,?,?,? WHERE EXISTS "
                    "(SELECT 1 FROM subscriptions WHERE user_id=? AND feed_url=?)",
                    (uid, url, eid, json.dumps(entry), kind, title or url, uid, url),
                )
            await _run(
                conn,
                "UPDATE feeds SET seen=?,title=COALESCE(?,title),last_check=?,fails=0 WHERE url=?",
                (json.dumps(seen[:500]), title, _now(), url),
            )

        await self._tx(fn)

    async def feed_pending(self, url):
        return await self._read(
            "SELECT d.*, s.id AS sub_id, s.target_chat_id FROM feed_deliveries d "
            "LEFT JOIN subscriptions s ON s.user_id=d.user_id AND s.feed_url=d.feed_url "
            "WHERE d.feed_url=? ORDER BY d.rowid",
            (url,),
        )

    async def still_following(self, user_id: int, url: str) -> bool:
        return bool(await self._read("SELECT 1 FROM subscriptions WHERE user_id = ? AND feed_url = ?", (user_id, url)))

    async def feed_ack(self, uid, url, eid):
        async def fn(conn):
            await _run(
                conn, "DELETE FROM feed_deliveries WHERE user_id=? AND feed_url=? AND entry_id=?", (uid, url, eid)
            )

        await self._tx(fn)

    async def feed_failed(self, uid, url, eid, max_attempts):
        """Count a failed delivery; drop the item once it has used all its tries. True if it was dropped."""

        async def fn(conn):
            await _run(
                conn,
                "UPDATE feed_deliveries SET attempts=attempts+1 WHERE user_id=? AND feed_url=? AND entry_id=?",
                (uid, url, eid),
            )
            n, _ = await _run(
                conn,
                "DELETE FROM feed_deliveries WHERE user_id=? AND feed_url=? AND entry_id=? AND attempts>=?",
                (uid, url, eid, max_attempts),
            )
            return n > 0

        return await self._tx(fn)

    async def sub_add(
        self, user_id: int, feed_url: str, kind: str, title: str | None, seen: list[str], *, limit: int = 0
    ) -> bool | None:
        """Follow a feed, marking its current entries seen. False for a duplicate, None at the cap."""
        now = _now()
        seen_json = json.dumps(seen[:500])

        async def fn(conn: aiosqlite.Connection) -> bool | None:
            if limit:
                if await _one(
                    conn, "SELECT 1 FROM subscriptions WHERE user_id = ? AND feed_url = ?", (user_id, feed_url)
                ):
                    return False
                row = await _one(conn, "SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (user_id,))
                if row and row["n"] >= limit:
                    return None
            await _run(
                conn,
                "INSERT OR IGNORE INTO feeds (url, title, seen, last_check) VALUES (?, ?, ?, ?)",
                (feed_url, title, seen_json, now),
            )
            n, _ = await _run(
                conn,
                "INSERT OR IGNORE INTO subscriptions (user_id, feed_url, kind, created_at) VALUES (?, ?, ?, ?)",
                (user_id, feed_url, kind, now),
            )
            return n > 0

        return await self._tx(fn)

    async def sub_list(self, user_id: int) -> list[dict]:
        return await self._read(
            "SELECT s.id, s.feed_url, s.kind, s.created_at, s.target_chat_id, f.title FROM subscriptions s "
            "LEFT JOIN feeds f ON f.url = s.feed_url WHERE s.user_id = ? ORDER BY s.id",
            (user_id,),
        )

    async def sub_get(self, user_id, sub_id):
        return await self._read(
            "SELECT id, kind, target_chat_id FROM subscriptions WHERE user_id=? AND id=?",
            (user_id, sub_id),
            one=True,
        )

    async def sub_set_target(self, user_id, sub_id, chat_id, *, previous=None):
        async def update(conn):
            match = " AND target_chat_id=?" if previous is not None else ""
            params = (chat_id, user_id, sub_id)
            if previous is not None:
                params += (previous,)
            count, _ = await _run(
                conn, "UPDATE subscriptions SET target_chat_id=? WHERE user_id=? AND id=?" + match, params
            )
            return bool(count)

        return await self._tx(update)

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
            await _run(
                conn,
                "DELETE FROM feed_deliveries WHERE user_id=? AND feed_url NOT IN (SELECT feed_url FROM subscriptions WHERE user_id=?)",
                (user_id, user_id),
            )
            await _run(conn, "DELETE FROM feeds WHERE url NOT IN (SELECT feed_url FROM subscriptions)")
            return n > 0

        return await self._tx(fn)

    async def feeds_due(self, older_than: int, limit: int = 50, owners: frozenset[int] | None = None) -> list[dict]:
        """Feeds to check now. With `owners`, only feeds someone may still use (an owner or an unexpired grant)."""
        if owners is None:
            rows = await self._read(
                "SELECT * FROM feeds WHERE last_check <= ? ORDER BY last_check LIMIT ?", (older_than, limit)
            )
        else:
            ids = sorted(int(i) for i in owners) or [0]
            marks = ",".join("?" * len(ids))
            rows = await self._read(
                "SELECT * FROM feeds f WHERE f.last_check <= ? AND EXISTS (SELECT 1 FROM subscriptions s "
                "LEFT JOIN users u ON u.id = s.user_id WHERE s.feed_url = f.url AND "
                f"(s.user_id IN ({marks}) OR u.access_until > ?)) ORDER BY f.last_check LIMIT ?",
                (older_than, *ids, _now(), limit),
            )
        for r in rows:
            r["seen"] = _parse_json_list(r.get("seen")) or []
        return rows

    async def feed_subscribers(self, feed_url: str) -> list[dict]:
        return await self._read(
            "SELECT s.id, s.user_id, s.kind, u.username, u.first_name, u.access_until FROM subscriptions s "
            "LEFT JOIN users u ON u.id = s.user_id WHERE s.feed_url = ?",
            (feed_url,),
        )

    async def feed_update(
        self, feed_url: str, *, seen: list[str] | None = None, title: str | None = None, failed: bool = False
    ) -> None:
        now = _now()

        async def fn(conn: aiosqlite.Connection) -> None:
            if failed:
                await _run(conn, "UPDATE feeds SET last_check = ?, fails = fails + 1 WHERE url = ?", (now, feed_url))
                return
            await _run(
                conn,
                "UPDATE feeds SET last_check = ?, fails = 0, seen = COALESCE(?, seen), "
                "title = COALESCE(?, title) WHERE url = ?",
                (now, json.dumps(seen[:500]) if seen is not None else None, title, feed_url),
            )

        await self._tx(fn)
