"""Saved downloads that run during quiet hours."""

import json

from .common import _one, _run

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, url TEXT NOT NULL,
    choice TEXT NOT NULL, reply_to INTEGER, tags TEXT NOT NULL,
    next_check INTEGER NOT NULL DEFAULT 0, running INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_scheduled_user ON scheduled_downloads(user_id);
CREATE INDEX IF NOT EXISTS idx_scheduled_due ON scheduled_downloads(running, next_check);
"""


class ScheduledMixin:
    async def scheduled_add(self, user_id, chat_id, url, choice, reply_to, tags, limit=10):
        async def add(conn):
            count = await _one(conn, "SELECT COUNT(*) AS n FROM scheduled_downloads WHERE user_id=?", (user_id,))
            if count["n"] >= limit:
                return False
            await _run(
                conn,
                "INSERT INTO scheduled_downloads (user_id, chat_id, url, choice, reply_to, tags) VALUES (?,?,?,?,?,?)",
                (user_id, chat_id, url, choice, reply_to, json.dumps(tags)),
            )
            return True

        return await self._tx(add)

    async def scheduled_list(self, user_id):
        return await self._read(
            "SELECT id, url FROM scheduled_downloads WHERE user_id=? AND running=0 ORDER BY id", (user_id,)
        )

    async def scheduled_claim(self, now):
        async def claim(conn):
            row = await _one(
                conn,
                "SELECT * FROM scheduled_downloads WHERE running=0 AND next_check<=? ORDER BY id LIMIT 1",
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
        async def reset(conn):
            await _run(conn, "UPDATE scheduled_downloads SET running=0 WHERE running=1")

        await self._tx(reset)

    async def scheduled_remove(self, user_id, row_id, *, running=False):
        async def remove(conn):
            count, _ = await _run(
                conn,
                "DELETE FROM scheduled_downloads WHERE user_id=? AND id=? AND running=?",
                (user_id, row_id, int(running)),
            )
            return bool(count)

        return await self._tx(remove)
