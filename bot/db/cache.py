"""SQLite queries for cache."""

from __future__ import annotations

import json

import aiosqlite

from .common import (
    _now,
    _one,
    _parse_json_list,
    _run,
)


class CacheMixin:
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

    async def alias_put(self, url: str, base: str) -> None:
        async def fn(conn: aiosqlite.Connection) -> None:
            await _run(conn, "INSERT OR REPLACE INTO url_alias (url, base) VALUES (?, ?)", (url, base))

        await self._tx(fn)
