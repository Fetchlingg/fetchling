"""Persisted translation budget, leases, cooldown and circuit breaker (UTC, per instance DB).

Reservations are charged atomically before encoding/upload; only proven pre-upload failures refund.
Expired leases release concurrency after a crash, never the money reservation. No media/text/keys stored.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from .db import _one, _run
from .errors import UserFacingError

SCHEMA = """
CREATE TABLE IF NOT EXISTS translate_usage (
    day TEXT NOT NULL, user_id INTEGER NOT NULL, chars INTEGER NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, user_id)
);
CREATE TABLE IF NOT EXISTS translate_requests (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, day TEXT NOT NULL, chars INTEGER NOT NULL,
    started REAL NOT NULL, lease_until REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    uploaded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_translate_active ON translate_requests(active, lease_until);
CREATE TABLE IF NOT EXISTS translate_state (
    id INTEGER PRIMARY KEY CHECK(id=1), failures INTEGER NOT NULL DEFAULT 0,
    open_until REAL NOT NULL DEFAULT 0, budget_alert TEXT NOT NULL DEFAULT '',
    breaker_alert TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO translate_state(id) VALUES (1);
"""


def dates(now):
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    return day, day[:7]


class BreakerOpen(UserFacingError):
    def __init__(self):
        super().__init__("translate_unavailable")


class Guard:
    def __init__(self, db, cfg, *, clock=time.time, alert=None):
        self.db, self.cfg, self.clock, self.alert = db, cfg, clock, alert

    async def notify(self, kind):
        if not self.alert:
            return
        day, _ = dates(self.clock())
        column = "budget_alert" if kind == "budget" else "breaker_alert"

        async def tx(conn):
            row = await _one(conn, "SELECT * FROM translate_state WHERE id=1")
            if row[column] == day:
                return False
            await _run(conn, f"UPDATE translate_state SET {column}=? WHERE id=1", (day,))
            return True

        if await self.db._tx(tx):
            try:
                await self.alert(kind)
            except Exception:
                pass  # Alert transport failure must not log provider data or reopen the budget.

    async def access(self, conn, uid, now):
        row = await _one(conn, "SELECT access_until FROM users WHERE id=?", (uid,))
        admin = uid in self.cfg.admin_ids
        if not admin and (not row or row["access_until"] <= now):
            raise UserFacingError("translate_unavailable")
        return admin

    async def reserve(self, uid, length):
        cfg, now = self.cfg, self.clock()
        if (
            not isinstance(length, (int, float))
            or not math.isfinite(length)
            or not 0 < length <= cfg.translate_max_chars
        ):
            raise UserFacingError("translate_limit")
        chars = math.ceil(length)  # round up; input character reservations
        day, month = dates(now)

        async def tx(conn):
            admin = await self.access(conn, uid, now)
            state = await _one(conn, "SELECT * FROM translate_state WHERE id=1")
            if state["open_until"] > now:
                return "breaker", None
            total = await _one(conn, "SELECT COALESCE(SUM(chars),0) AS chars FROM translate_usage WHERE day=?", (day,))
            monthly = await _one(
                conn, "SELECT COALESCE(SUM(chars),0) AS chars FROM translate_usage WHERE substr(day,1,7)=?", (month,)
            )
            if (
                total["chars"] + chars > cfg.translate_global_daily_chars
                or monthly["chars"] + chars > cfg.translate_global_monthly_chars
            ):
                return "budget", None
            usage = await _one(conn, "SELECT * FROM translate_usage WHERE day=? AND user_id=?", (day, uid))
            if (
                not admin
                and usage
                and (
                    usage["chars"] + chars > cfg.translate_user_daily_chars
                    or usage["calls"] >= cfg.translate_user_daily_calls
                )
            ):
                return "user", None
            if not admin and (chars > cfg.translate_user_daily_chars or cfg.translate_user_daily_calls <= 0):
                return "user", None
            active = await _one(
                conn,
                "SELECT COUNT(*) AS n, COALESCE(SUM(user_id=?),0) AS own "
                "FROM translate_requests WHERE active=1 AND lease_until>?",
                (uid, now),
            )
            last = await _one(conn, "SELECT MAX(started) AS stamp FROM translate_requests WHERE user_id=?", (uid,))
            if active["own"] or active["n"] >= 1:
                return "busy", None
            if last["stamp"] is not None and now - last["stamp"] < cfg.translate_cooldown:
                return "busy", None
            await _run(
                conn,
                "INSERT INTO translate_usage(day,user_id,chars,calls) VALUES(?,?,?,1) "
                "ON CONFLICT(day,user_id) DO UPDATE SET chars=chars+excluded.chars,calls=calls+1",
                (day, uid, chars),
            )
            _, rid = await _run(
                conn,
                "INSERT INTO translate_requests(user_id,day,chars,started,lease_until) VALUES(?,?,?,?,?)",
                (uid, day, chars, now, now + cfg.translate_timeout * 40 + 120),
            )
            return "", rid

        reason, rid = await self.db._tx(tx)
        if reason:
            if reason in ("budget", "breaker"):
                await self.notify(reason)
            if reason == "breaker":
                raise BreakerOpen()
            raise UserFacingError(
                "translate_busy"
                if reason == "busy"
                else "translate_limit"
                if reason == "user"
                else "translate_unavailable"
            )
        return rid

    async def uploading(self, rid):
        """Last access/breaker check and conservative billing boundary, immediately before HTTP."""
        now = self.clock()

        async def tx(conn):
            row = await _one(conn, "SELECT * FROM translate_requests WHERE id=? AND active=1", (rid,))
            if not row or row["lease_until"] <= now:
                raise UserFacingError("translate_unavailable")
            await self.access(conn, row["user_id"], now)
            state = await _one(conn, "SELECT * FROM translate_state WHERE id=1")
            if state["open_until"] > now:
                raise BreakerOpen()
            await _run(conn, "UPDATE translate_requests SET uploaded=1 WHERE id=?", (rid,))

        await self.db._tx(tx)

    async def budget_alert(self):
        today, monthly, _ = await self.snapshot()
        if today >= self.cfg.translate_global_daily_chars or monthly >= self.cfg.translate_global_monthly_chars:
            await self.notify("budget")

    async def settle(self, rid, *, not_uploaded=False):
        async def tx(conn):
            row = await _one(conn, "SELECT * FROM translate_requests WHERE id=? AND active=1", (rid,))
            if row:
                if not row["uploaded"] or not_uploaded:
                    await _run(
                        conn,
                        "UPDATE translate_usage SET chars=chars-?, calls=calls-1 WHERE day=? AND user_id=?",
                        (row["chars"], row["day"], row["user_id"]),
                    )
                await _run(conn, "UPDATE translate_requests SET active=0 WHERE id=?", (rid,))

        await self.db._tx(tx)

    async def result(self, status=None):
        now, cfg = self.clock(), self.cfg

        async def tx(conn):
            state = await _one(conn, "SELECT * FROM translate_state WHERE id=1")
            if status is None:
                # A racing success must not close a breaker opened by another in-flight call.
                await _run(conn, "UPDATE translate_state SET failures=0 WHERE id=1")
                return False
            failures = state["failures"] + 1
            delay = cfg.translate_auth_cooldown if status in (401, 402, 403) else cfg.translate_breaker_cooldown
            opened = status in (401, 402, 403) or failures >= cfg.translate_failure_limit
            await _run(
                conn,
                "UPDATE translate_state SET failures=?,open_until=? WHERE id=1",
                (failures, max(state["open_until"], now + delay) if opened else state["open_until"]),
            )
            return opened

        if await self.db._tx(tx):
            await self.notify("breaker")

    async def snapshot(self):
        day, month = dates(self.clock())

        async def tx(conn):
            today = await _one(conn, "SELECT COALESCE(SUM(chars),0) AS n FROM translate_usage WHERE day=?", (day,))
            monthly = await _one(
                conn, "SELECT COALESCE(SUM(chars),0) AS n FROM translate_usage WHERE substr(day,1,7)=?", (month,)
            )
            state = await _one(conn, "SELECT * FROM translate_state WHERE id=1")
            return today["n"], monthly["n"], state["open_until"] > self.clock()

        return await self.db._tx(tx)
