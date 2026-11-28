"""SQLite queries for stats."""

from __future__ import annotations

from urllib.parse import urlsplit

import aiosqlite

from .common import (
    _now,
    _one,
    _run,
    _today,
    _utc_day_start,
)


class StatsMixin:
    async def recent_downloads(self, since: int) -> list[dict]:
        return await self._read("SELECT url, key, ok, error, cached FROM downloads WHERE created_at >= ?", (since,))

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
