"""Saved downloads that run during quiet hours."""

import json
import sqlite3

from .common import _one, _run
from .users import consume_quota

MAX_ATTEMPTS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, url TEXT NOT NULL,
    choice TEXT NOT NULL, reply_to INTEGER, tags TEXT NOT NULL,
    next_check INTEGER NOT NULL DEFAULT 0, running INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, delivered INTEGER NOT NULL DEFAULT 0, pick TEXT
);
CREATE INDEX IF NOT EXISTS idx_scheduled_user ON scheduled_downloads(user_id);
CREATE INDEX IF NOT EXISTS idx_scheduled_due ON scheduled_downloads(running, next_check);
"""


class ScheduledMixin:
    async def scheduled_add(self, user_id, chat_id, url, choice, reply_to, tags, limit=10, pick=None):
        """True = queued. False = the queue is full. A repeated `pick` (a double tap) queues nothing more."""

        async def add(conn):
            count = await _one(conn, "SELECT COUNT(*) AS n FROM scheduled_downloads WHERE user_id=?", (user_id,))
            if count["n"] >= limit:
                return False
            try:
                await _run(
                    conn,
                    "INSERT INTO scheduled_downloads (user_id, chat_id, url, choice, reply_to, tags, pick) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (user_id, chat_id, url, choice, reply_to, json.dumps(tags), pick),
                )
            except sqlite3.IntegrityError:
                pass  # this exact picker choice is already queued
            return True

        return await self._tx(add)

    async def scheduled_list(self, user_id):
        return await self._read(
            "SELECT id, url FROM scheduled_downloads WHERE user_id=? AND running=0 AND delivered=0 ORDER BY id",
            (user_id,),
        )

    async def scheduled_claim(self, now):
        async def claim(conn):
            row = await _one(
                conn,
                "SELECT * FROM scheduled_downloads WHERE running=0 AND delivered=0 AND next_check<=? ORDER BY id LIMIT 1",
                (now,),
            )
            if row:
                await _run(conn, "UPDATE scheduled_downloads SET running=1 WHERE id=?", (row["id"],))
                row["tags"] = json.loads(row["tags"])
            return row

        return await self._tx(claim)

    async def scheduled_release(self, row_id, next_check):
        async def release(conn):
            await _run(conn, "UPDATE scheduled_downloads SET running=0, next_check=? WHERE id=?", (next_check, row_id))

        await self._tx(release)

    async def scheduled_reset(self):
        """At startup: whatever was delivered (and charged) before a restart is done; the rest runs again."""

        async def reset(conn):
            await _run(conn, "DELETE FROM scheduled_downloads WHERE delivered=1")
            await _run(conn, "UPDATE scheduled_downloads SET running=0 WHERE running=1")

        await self._tx(reset)

    async def scheduled_complete(self, row_id, user_id, limit):
        """Mark a scheduled download delivered and count it against the daily limit in one step, so a
        restart right after delivery neither sends it again nor charges it twice."""

        async def complete(conn):
            count, _ = await _run(
                conn, "UPDATE scheduled_downloads SET delivered=1 WHERE id=? AND delivered=0", (row_id,)
            )
            if count:
                await consume_quota(conn, user_id, limit)

        await self._tx(complete)

    async def scheduled_failed(self, row_id, next_check):
        """Count a failed run. True = it has now failed MAX_ATTEMPTS times and was removed."""

        async def failed(conn):
            await _run(
                conn,
                "UPDATE scheduled_downloads SET running=0, attempts=attempts+1, next_check=? WHERE id=?",
                (next_check, row_id),
            )
            row = await _one(conn, "SELECT attempts FROM scheduled_downloads WHERE id=?", (row_id,))
            if row and row["attempts"] >= MAX_ATTEMPTS:
                await _run(conn, "DELETE FROM scheduled_downloads WHERE id=?", (row_id,))
                return True
            return False

        return await self._tx(failed)

    async def scheduled_remove(self, user_id, row_id, *, running=False):
        async def remove(conn):
            count, _ = await _run(
                conn,
                "DELETE FROM scheduled_downloads WHERE user_id=? AND id=? AND running=?",
                (user_id, row_id, int(running)),
            )
            return bool(count)

        return await self._tx(remove)
