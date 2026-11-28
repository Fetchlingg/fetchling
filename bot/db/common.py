"""Small helpers for SQLite rows and saved settings."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

import aiosqlite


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
            out[k] = {
                "__ranges__": [list(r) for r in (getattr(v, "ranges", None) or [])],
                "__chapters__": [getattr(c, "pattern", c) for c in (getattr(v, "chapters", None) or [])],
                "__from_info__": bool(getattr(v, "from_info", False)),
            }
        else:
            out[k] = v
    return out


def _dec_extra(extra: dict | None) -> dict | None:
    if not extra or not isinstance(extra.get("download_ranges"), dict):
        return extra
    from yt_dlp.utils import download_range_func

    d = extra["download_ranges"]
    return {
        **extra,
        "download_ranges": download_range_func(
            d.get("__chapters__") or None,
            [tuple(r) for r in d.get("__ranges__") or []] or None,
            bool(d.get("__from_info__")),
        ),
    }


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
