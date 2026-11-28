"""Scoped convenience state. No input content is stored; next matching input wins atomically."""

import json
import time

from .db import _one, _run

SCHEMA = """
CREATE TABLE IF NOT EXISTS ui_pending (
 instance TEXT NOT NULL, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
 tool TEXT NOT NULL, accepts TEXT NOT NULL, expires REAL NOT NULL,
 PRIMARY KEY(instance, chat_id, user_id)
);
"""


class Pending:
    def __init__(self, db, instance, clock=time.time):
        self.db, self.instance, self.clock = db, instance, clock

    async def set(self, chat, uid, tool, accepts, ttl=900):
        async def tx(conn):
            await _run(
                conn,
                "INSERT OR REPLACE INTO ui_pending VALUES(?,?,?,?,?,?)",
                (self.instance, chat, uid, tool, json.dumps(accepts), self.clock() + ttl),
            )

        await self.db._tx(tx)

    async def clear(self, chat, uid):
        if self.db is None:
            return 0

        async def tx(conn):
            n, _ = await _run(
                conn, "DELETE FROM ui_pending WHERE instance=? AND chat_id=? AND user_id=?", (self.instance, chat, uid)
            )
            return n

        return await self.db._tx(tx)

    async def take(self, chat, uid, kind):
        """Return tool, 'expired', or None. Nonmatching input leaves the pending state alone."""
        if self.db is None:
            return None

        async def tx(conn):
            args = (self.instance, chat, uid)
            row = await _one(conn, "SELECT * FROM ui_pending WHERE instance=? AND chat_id=? AND user_id=?", args)
            if not row:
                return None
            expired = row["expires"] <= self.clock()
            if not expired and kind not in json.loads(row["accepts"]):
                return None
            await _run(conn, "DELETE FROM ui_pending WHERE instance=? AND chat_id=? AND user_id=?", args)
            return "expired" if expired else row["tool"]

        return await self.db._tx(tx)
