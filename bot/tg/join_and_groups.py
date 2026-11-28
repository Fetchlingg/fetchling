"""Two optional extras, both off unless the owner turns them on in .env:

* JOIN_CHANNEL: people (not the owner) must be a member of this channel before the bot does anything for
  them. The bot has to be an admin of the channel to see its members.
* ALLOWED_GROUPS: the bot also answers links in these groups. Only the owner and people with access
  (/grant) are served there; everyone else is ignored, silently. History and settings stay private.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .ctx import access_lost
from .i18n import _, set_lang

log = logging.getLogger(__name__)

MEMBER_TTL = 600.0      # a "yes, member" answer is trusted for 10 minutes
NOT_MEMBER_TTL = 30.0   # a "no" is checked again soon (they may have just joined)


class JoinCheck:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self._cache: dict[int, tuple[float, bool]] = {}

    @property
    def channel(self) -> str | int | None:
        raw = (getattr(self.ctx.cfg, "join_channel", "") or "").strip()
        if not raw:
            return None
        return int(raw) if raw.lstrip("-").isdigit() else raw

    def forget(self, uid: int) -> None:
        self._cache.pop(uid, None)

    async def is_member(self, uid: int) -> bool:
        chan = self.channel
        if chan is None or uid in self.ctx.cfg.admin_ids:
            return True
        now = time.monotonic()
        hit = self._cache.get(uid)
        if hit and now - hit[0] < (MEMBER_TTL if hit[1] else NOT_MEMBER_TTL):
            return hit[1]
        ok = True
        try:
            member = await self.ctx.client.get_chat_member(chan, uid)
            status = str(getattr(member, "status", "")).lower()
            ok = not any(s in status for s in ("left", "banned", "kicked"))
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if name in ("UserNotParticipant",):
                ok = False
            else:   # the bot can't check (not an admin there, channel gone): never lock everyone out
                log.warning("join check unavailable (%s); letting people through", name)
                ok = True
        if len(self._cache) > 5000:
            self._cache.clear()
        self._cache[uid] = (now, ok)
        return ok

    def markup(self) -> InlineKeyboardMarkup:
        url = (getattr(self.ctx.cfg, "join_channel_url", "") or "").strip()
        chan = self.channel
        if not url and isinstance(chan, str):
            url = "https://t.me/" + chan.lstrip("@")
        rows = []
        if url.startswith("https://"):
            rows.append([InlineKeyboardButton(_("📢 Join the channel"), url=url)])
        rows.append([InlineKeyboardButton(_("✅ I've joined"), callback_data="jc")])
        return InlineKeyboardMarkup(rows)


def register_join_and_groups(app: Client, ctx: Any, flow: Any) -> None:
    check = ctx.join_check = JoinCheck(ctx)

    # ---- join requirement (after the private-bot gate at -2, before every other handler) -------------
    @app.on_message(filters.private & filters.incoming, group=-1)
    async def _join_msg(_c: Client, m: Message) -> None:
        if check.channel is None or m.from_user is None:
            return
        if await check.is_member(m.from_user.id):
            return
        user = await ctx.load_user(m.from_user)
        set_lang(user.lang)
        await ctx.send(m.chat.id, _("📢 Please join our channel first, then tap “I've joined”."), check.markup())
        m.stop_propagation()

    @app.on_callback_query(group=-1)
    async def _join_cb(_c: Client, q: CallbackQuery) -> None:
        if check.channel is None or q.from_user is None:
            return
        if q.data == "jc":
            check.forget(q.from_user.id)
            if await check.is_member(q.from_user.id):
                await q.answer(_("✅ Thanks! Send me a link."))
                await ctx.delete(q.message.chat.id, q.message.id)
            else:
                await q.answer(_("You haven't joined yet."), show_alert=True)
            q.stop_propagation()
            return
        if not await check.is_member(q.from_user.id):
            await q.answer(_("📢 Please join our channel first."), show_alert=True)
            q.stop_propagation()

    # ---- groups ----------------------------------------------------------------------------------------
    def _allowed_group(_f: Any, _c: Client, m: Message) -> bool:
        return bool(m.chat) and m.chat.id in (getattr(ctx.cfg, "allowed_groups", frozenset()) or frozenset())

    allowed_group = filters.create(_allowed_group, name="AllowedGroup")

    @app.on_message(filters.group & filters.text & allowed_group)
    async def _group_text(_c: Client, m: Message) -> None:
        from .util import extract_urls
        if m.from_user is None or m.from_user.is_bot or not extract_urls(m.text or ""):
            return
        user = await ctx.gate(m.from_user)
        if user is None or access_lost(ctx, user):
            return   # not granted: ignored, nothing stored
        if not await check.is_member(user.id):
            return
        ctx.spawn(flow.handle_text_urls(user, m.chat.id, m.text or "", m.id), "group-urls")
