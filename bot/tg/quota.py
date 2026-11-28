"""Keep each limited user's quota check and charge together."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import wraps

from .ctx import Ctx, UserCtx


@dataclass
class _UserLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class DailyQuota:
    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self._locks: dict[int, _UserLock] = {}

    @asynccontextmanager
    async def guard(self, user: UserCtx):
        if user.plan.daily_limit <= 0:
            yield
            return
        state = self._locks.get(user.id)
        if state is None:
            state = self._locks[user.id] = _UserLock()
        state.users += 1
        try:
            async with state.lock:
                yield
        finally:
            state.users -= 1
            if state.users == 0:
                del self._locks[user.id]

    async def blocked(self, user: UserCtx) -> bool:
        limit = user.plan.daily_limit
        return limit > 0 and await self.ctx.db.get_usage_today(user.id) >= limit

    async def consume(self, user: UserCtx) -> None:
        await self.ctx.db.try_consume_quota(user.id, max(0, user.plan.daily_limit))


def quota_serialized(fn):
    @wraps(fn)
    async def wrapped(self, req, *args, **kwargs):
        async with self.quota_guard(req.user):
            return await fn(self, req, *args, **kwargs)

    return wrapped
