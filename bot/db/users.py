"""SQLite queries for users."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

import aiosqlite

from .common import (
    _all,
    _ensure_user,
    _now,
    _one,
    _parse_json_object,
    _run,
    _today,
)

log = logging.getLogger("bot.db")
_DAY = 86400


def _user_out(row: dict | None) -> dict | None:
    if row is not None:
        row["settings"] = _parse_json_object(row.get("settings"))
    return row


async def consume_quota(conn: aiosqlite.Connection, user_id: int, limit: int) -> bool:
    """Count one download for today (UTC) inside the caller's transaction. limit <= 0 = unlimited."""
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


class UsersMixin:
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
            for uid, entry in data.items() if isinstance(data, dict) else []:
                try:
                    uid, until = int(uid), int(entry["until"])
                except (KeyError, TypeError, ValueError):
                    continue
                await _ensure_user(conn, uid)
                rowcount, _ = await _run(
                    conn, "UPDATE users SET access_until = ? WHERE id = ? AND access_until < ?", (until, uid, until)
                )
                n += rowcount
            return n

        restored = await self._tx(fn)
        if restored:
            log.info("restored %d grant(s) from %s", restored, self._subs_path)

    async def _export_subs(self) -> None:
        rows = await self._read(
            "SELECT id, username, first_name, access_until FROM users WHERE access_until > 0 ORDER BY id"
        )
        data = {
            str(r["id"]): {
                "until": int(r["access_until"]),
                "until_utc": datetime.fromtimestamp(int(r["access_until"]), timezone.utc).strftime("%Y-%m-%d %H:%M"),
                "username": r["username"],
                "first_name": r["first_name"],
            }
            for r in rows
        }
        tmp = self._subs_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._subs_path)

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
                await _run(conn, "DELETE FROM scheduled_downloads WHERE user_id = ?", (user_id,))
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
            if int(ts) <= _now():
                await _run(conn, "DELETE FROM scheduled_downloads WHERE user_id = ?", (user_id,))

        await self._tx(fn)
        await self._export_subs()

    async def list_granted(self) -> list[dict]:
        """Everyone whose access hasn't ended yet, soonest end first."""
        return await self._read(
            "SELECT id, username, first_name, access_until FROM users WHERE access_until > ? ORDER BY access_until, id",
            (_now(),),
        )

    async def try_consume_quota(self, user_id: int, limit: int) -> bool:
        """Atomically count one download for today (UTC). limit <= 0 means unlimited (still counted)."""

        return await self._tx(lambda conn: consume_quota(conn, user_id, limit))

    async def get_usage_today(self, user_id: int) -> int:
        row = await self._read("SELECT day, day_count FROM users WHERE id = ?", (user_id,), one=True)
        if row is None or row["day"] != _today():
            return 0
        return int(row["day_count"])
