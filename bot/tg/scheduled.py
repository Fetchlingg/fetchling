"""Run saved downloads when quiet hours are open."""

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..downloader import Choice
from .ctx import access_lost
from .i18n import _, use_lang
from .pipeline_types import Req


def window_end(hours: tuple[int, int], now: datetime) -> datetime | None:
    start, end = hours
    if start < end:
        if not start <= now.hour < end:
            return None
    elif end <= now.hour < start:
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(days=int(now.hour >= end), hours=end)


def next_quota_day() -> int:
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    return int(tomorrow.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


@dataclass(frozen=True)
class ScheduledPick:
    chat_id: int
    reply_to: int | None


class ScheduledDownloads:
    def __init__(self, pipe, ctx):
        self.pipe = pipe
        self.ctx = ctx

    @property
    def hours(self):
        return getattr(self.ctx.cfg, "quiet_hours", None)

    def available(self, user, info):
        return bool(
            self.hours
            and getattr(user.settings, "advanced", False)
            and info is not None
            and not info.is_playlist
            and not info.is_live
        )

    async def enqueue(self, req):
        if not self.hours or access_lost(self.ctx, req.user) or req.choice.extra or req.extra_opts:
            return False
        tags = self.ctx.tags_for(req.user.id, req.url)
        return await self.ctx.db.scheduled_add(
            req.user.id, req.chat_id, req.url, req.choice.token(), req.reply_to, tags
        )

    async def loop(self):
        await self.ctx.db.scheduled_reset()
        while not self.ctx.draining:
            worked = await self.run_one()
            await asyncio.sleep(2 if worked else 30)

    async def run_one(self, now=None):
        ctx = self.ctx
        if not self.hours or ctx.draining:
            return False
        end = window_end(self.hours, now or datetime.now())
        if end is None:
            return False
        row = await ctx.db.scheduled_claim(int(time.time()))
        if row is None:
            return False
        try:
            req, sent = await self._request(row, end)
            if req is not None and (req.defer_until or (ctx.draining and not sent and not req.remembered)):
                await ctx.db.scheduled_release(row["id"], req.defer_until)
            else:
                await ctx.db.scheduled_remove(row["user_id"], row["id"], running=True)
        except asyncio.CancelledError:
            await ctx.db.scheduled_release(row["id"], 0)
            raise
        except Exception as exc:
            await ctx.db.scheduled_release(row["id"], int(time.time()) + 60)
            await ctx.errors.report(exc, "scheduled download")
        return True

    async def _request(self, row, end):
        ctx = self.ctx
        user = await ctx.user_by_id(row["user_id"])
        if user is None or access_lost(ctx, user):
            return None, False
        chat = row["chat_id"]
        if chat != user.id and chat not in getattr(ctx.cfg, "allowed_groups", ()):
            return None, False
        join = getattr(ctx, "join_check", None)
        if join is not None and not await join.is_member(user.id):
            return None, False
        reply_to = row["reply_to"]
        if reply_to and getattr(await ctx.client.get_messages(chat, reply_to), "empty", False):
            reply_to = None
        with use_lang(user.lang):
            req = Req(
                user,
                chat,
                row["url"],
                Choice.parse(row["choice"]),
                reply_to,
                tags=row["tags"],
                quiet_deadline=end.timestamp(),
            )
            sent = await self.pipe.request(req)
            if req.quota_deferred and not access_lost(ctx, user):
                await ctx.send(
                    chat,
                    _("🌙 Daily limit reached. I'll try this download during the next quiet hours."),
                    reply_to=req.reply_to,
                )
            return req, sent
