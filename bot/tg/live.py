"""Persistent metadata-only waits, atomically handed to the existing restart queue."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from datetime import datetime, timezone

from pyrogram import filters

from ..downloader import Choice
from . import keyboards as kb
from . import texts
from .i18n import _, _f, use_lang
from .pipeline import Req, Session, access_lost

log = logging.getLogger(__name__)


def waiting(info):
    return info.is_live or info.raw.get("live_status") in ("is_live", "is_upcoming")


def next_delay(info, now):
    start = info.raw.get("release_timestamp") or info.raw.get("timestamp") or 0
    if info.raw.get("live_status") == "is_upcoming" and isinstance(start, (int, float)):
        return max(120, min(3600, int(start - now - 120)))
    return 120


class LiveWaits:
    def __init__(self, flow, clock=time.time):
        self.flow, self.ctx, self.pipe, self.clock = flow, flow.ctx, getattr(flow, "pipe", flow), clock

    async def schedule(self, row, next_check, attempts):
        await self.ctx.db.live_update(
            row["id"], min(next_check, row["created_at"] + self.ctx.cfg.live_wait_hours * 3600), attempts
        )

    async def offer(self, req, info):
        if req.quiet:
            return
        sid = self.ctx.sessions.put(Session(req.user.id, req.url, info, extra=dataclasses.replace(req, info=None)))
        stamp = info.raw.get("release_timestamp")
        when = (
            datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            if isinstance(stamp, (int, float)) and 0 < stamp < 32_503_680_000
            else ""
        )
        text = (
            _f("⏰ This starts at {time}.", time=when)
            if when and info.raw.get("live_status") == "is_upcoming"
            else _("🔴 This stream is live or waiting to start.")
        )
        text += "\n" + _("I can wait for the finished video. I do not record live streams.")
        await self.ctx.send(
            req.chat_id,
            text,
            kb.Markup(
                [
                    [kb.Btn(_("🔔 Notify me & download when it ends"), callback_data=f"lw:{sid}")],
                    [kb.Btn(_("✖ Cancel"), callback_data="xx")],
                ]
            ),
            req.reply_to,
        )

    async def subscribe(self, user, sess, msg):
        if not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        req = sess.extra
        if not isinstance(req, Req):
            await self.ctx.send(msg.chat.id, _(texts.SESSION_EXPIRED))
            return
        ok = await self.ctx.db.live_add(
            user.id,
            msg.chat.id,
            req.url,
            req.choice.token(),
            req.reply_to,
            req.extra_opts,
            req.meta,
            sess.info.title,
            int(self.clock()),
            self.ctx.cfg.live_wait_limit,
        )
        await self.ctx.send(
            msg.chat.id,
            _("🔔 Saved. See /waiting; /cancel also removes your waits.")
            if ok
            else _("Your live wait list is full. Remove one with /waiting first."),
        )

    async def check_once(self):
        ctx, now = self.ctx, int(self.clock())
        if ctx.draining:
            return
        for row in await ctx.db.live_list(now=now):
            if ctx.draining:
                return
            uid = row["user_id"]
            # Bypass the interactive 20-second cache for access revocation/expiry at start time.
            ctx._user_rows.pop(uid, None)
            user = await ctx.user_by_id(uid)
            if user is None:
                await ctx.db.live_remove(uid, row["id"])
                continue
            with use_lang(user.lang):
                if access_lost(ctx, user):
                    await ctx.db.live_remove(uid, row["id"])
                    await ctx.send(row["chat_id"], _("Your live wait was removed because your access expired."))
                    continue
                if now - row["created_at"] >= ctx.cfg.live_wait_hours * 3600:
                    await ctx.db.live_remove(uid, row["id"])
                    await ctx.send(
                        row["chat_id"], _("Your live wait expired before a downloadable video became available.")
                    )
                    continue
                try:
                    info = await ctx.run_extraction(lambda: ctx.downloader.probe_live(row["url"]), 45)
                    if int(self.clock()) - row["created_at"] >= ctx.cfg.live_wait_hours * 3600:
                        await ctx.db.live_remove(uid, row["id"])
                        await ctx.send(
                            row["chat_id"], _("Your live wait expired before a downloadable video became available.")
                        )
                        continue
                    if waiting(info):
                        await self.schedule(row, now + next_delay(info, now), 0)
                        continue
                    if info.raw.get("live_status") not in (
                        "was_live",
                        "not_live",
                        "post_live",
                        None,
                    ) or not info.raw.get("formats"):
                        raise ValueError("VOD not available yet")
                    if info.raw.get("live_status") == "post_live":
                        raise ValueError("VOD processing")
                    if ctx.draining:
                        return
                    if user.plan.max_jobs > 0 and ctx.user_jobs.count(uid) >= user.plan.max_jobs:
                        await self.schedule(row, now + 120, row["attempts"])
                        continue
                    # Re-read access after the metadata call, which may have taken tens of seconds.
                    ctx._user_rows.pop(uid, None)
                    user = await ctx.user_by_id(uid)
                    if user is None or access_lost(ctx, user):
                        await ctx.db.live_remove(uid, row["id"])
                        continue
                    req = Req(user, row["chat_id"], row["url"], self.pipe.make_choice(user), row["reply_to"], info)
                    saved = Choice.parse(row["choice"])
                    # Keep original options but clamp quality against the user's current plan.
                    height = (
                        self.pipe.make_choice(user, height=saved.height).height
                        if saved.kind == "video"
                        else saved.height
                    )
                    req.choice = dataclasses.replace(saved, height=height)
                    req.extra_opts, req.meta = json.loads(row["extra"]), json.loads(row["meta"])
                    if req.extra_opts and not user.plan.extra_args:
                        req.extra_opts = None
                        req.choice = dataclasses.replace(req.choice, extra="")
                    # Save the options after current-plan clamping, including the durable restart copy.
                    pending_id = await ctx.db.live_claim(row["id"], req.choice.token(), req.extra_opts)
                    if pending_id is None:
                        continue  # cancelled or claimed by an earlier tick
                    ctx.spawn(self.start(req, pending_id), "live-vod")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    attempts = row["attempts"] + 1
                    if attempts >= 6:
                        await ctx.db.live_remove(uid, row["id"])
                        await ctx.send(
                            row["chat_id"],
                            _("The finished video is still unavailable. Please send the link again later."),
                        )
                    else:
                        await self.schedule(row, now + min(1800, 120 * 2**attempts), attempts)

    async def start(self, req, pending_id):
        remove = True
        try:
            with use_lang(req.user.lang):
                try:
                    await self.ctx.send(req.chat_id, _("▶️ The stream ended. Starting your download now."))
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001  the notice is optional; the download is not
                    log.info("could not send the stream-ended notice", exc_info=True)
                await self.pipe.request(req)
        except asyncio.CancelledError:
            remove = not self.ctx.draining
            raise
        finally:
            if remove:
                await self.ctx.db.pending_remove(pending_id)

    async def loop(self):
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("live wait poll failed", exc_info=True)
            await asyncio.sleep(30)

    def register(self, app):
        @app.on_message(filters.private & filters.command("waiting"))
        async def show(client, msg):
            user = await self.ctx.gate(msg.from_user)
            if user is None:
                return
            rows = await self.ctx.db.live_list(user_id=user.id)
            buttons = [
                [kb.Btn(_f("✖ Remove: {title}", title=(r["title"] or r["url"])[:45]), callback_data=f"wd:{r['id']}")]
                for r in rows
            ]
            await self.ctx.send(
                msg.chat.id,
                _("🔔 Pending live waits") if rows else _("No pending live waits."),
                kb.Markup(buttons + [kb.close_row()]),
            )

        @app.on_callback_query(filters.regex(r"^wd:\d+$"))
        async def remove(client, query):
            user = await self.ctx.gate(query.from_user, query)
            if user is None:
                return
            await self.ctx.db.live_remove(user.id, int(query.data[3:]))
            await query.answer(_("Removed."))
            if query.message:
                await self.ctx.delete(query.message.chat.id, query.message.id)
