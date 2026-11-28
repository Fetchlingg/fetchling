"""SQLite queries for history."""

from __future__ import annotations

import json

import aiosqlite

from .common import (
    _all,
    _now,
    _one,
    _parse_json_list,
    _run,
)


class HistoryMixin:
    HISTORY_KEEP = 300  # newest entries kept per user

    async def history_add(
        self, user_id: int, chat_id: int, msg_ids: list[int], url: str, key: str, title: str | None, kind: str
    ) -> None:
        if not msg_ids:
            return
        now = _now()
        payload = json.dumps([int(m) for m in msg_ids])

        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(
                conn,
                "INSERT INTO history (user_id, chat_id, msg_ids, url, key, title, kind, created_at, "
                "last_msg) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, chat_id, payload, url, key, (title or "")[:300], kind, now, int(msg_ids[-1])),
            )
            await _run(
                conn,
                "DELETE FROM history WHERE user_id = ? AND id NOT IN "
                "(SELECT id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
                (user_id, user_id, self.HISTORY_KEEP),
            )

        await self._tx(fn)

    async def history_page(self, user_id: int, offset: int, limit: int) -> tuple[list[dict], int]:
        """(rows newest first, total count) - ONLY this user's rows."""
        async with self._lock:
            rows = await _all(
                self._c,
                "SELECT id, title, kind, created_at FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (user_id, limit, max(0, offset)),
            )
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
            await _run(
                conn,
                "UPDATE history SET msg_ids = ?, last_msg = ? WHERE id = ? AND user_id = ?",
                (payload, int(msg_ids[-1]) if msg_ids else None, entry_id, user_id),
            )

        await self._tx(fn)

    async def history_by_msg(self, user_id: int, msg_id: int) -> dict | None:
        """The history row whose buttons sit on message `msg_id` in this user's chat (owner-checked in SQL)."""
        return await self._read(
            "SELECT * FROM history WHERE user_id = ? AND last_msg = ? ORDER BY id DESC LIMIT 1",
            (user_id, msg_id),
            one=True,
        )

    async def history_delete(self, user_id: int, entry_id: int) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "DELETE FROM history WHERE id = ? AND user_id = ?", (entry_id, user_id))

        await self._tx(fn)

    async def history_clear(self, user_id: int) -> int:
        async def fn(conn: aiosqlite.Connection) -> int:
            n, _ = await _run(conn, "DELETE FROM history WHERE user_id = ?", (user_id,))
            return n

        return await self._tx(fn)
