"""Private-bot gate: only the owner and people the owner /grant-ed can use the bot.

Runs before every normal handler (group -2). Anyone else gets one short card that says this is a private bot and
shows their Telegram user id (so they can send it to the owner), at most once every CARD_COOLDOWN seconds.
Nothing else happens for them: no download, no search, no tools, and nothing they send is stored or forwarded.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineQuery, Message

from . import texts
from .ctx import access_lost
from .i18n import _, set_lang

log = logging.getLogger(__name__)

CARD_COOLDOWN = 20.0


class Cooldown:
    """At most one card per user per CARD_COOLDOWN seconds (memory-bounded)."""

    def __init__(self, seconds: float = CARD_COOLDOWN) -> None:
        self.seconds = seconds
        self._last: dict[int, float] = {}

    def due(self, uid: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if now - self._last.get(uid, -1e9) < self.seconds:
            return False
        self._last[uid] = now
        if len(self._last) > 5000:
            for k in [k for k, t in self._last.items() if now - t > self.seconds]:
                self._last.pop(k, None)
        return True


def register_access_gate(app: Client, ctx: Any) -> None:
    cooldown = Cooldown()

    @app.on_message(filters.private & filters.incoming, group=-2)
    async def _gate_msg(_c: Client, m: Message) -> None:
        if m.from_user is None or m.from_user.is_bot:
            m.stop_propagation()
        user = await ctx.load_user(m.from_user)
        if not access_lost(ctx, user):
            return
        set_lang(user.lang)
        if cooldown.due(user.id):
            try:
                await ctx.send(m.chat.id, texts.private_bot(ctx.cfg.brand, user.id))
            except Exception:  # noqa: BLE001
                log.debug("private-bot card failed", exc_info=True)
        m.stop_propagation()

    @app.on_callback_query(group=-2)
    async def _gate_cb(_c: Client, q: CallbackQuery) -> None:
        user = await ctx.load_user(q.from_user)
        if not access_lost(ctx, user):
            return
        set_lang(user.lang)
        try:
            await q.answer(_("🔒 This is a private bot."), show_alert=False)
        except Exception:  # noqa: BLE001
            log.debug("private-bot toast failed", exc_info=True)
        q.stop_propagation()

    @app.on_inline_query(group=-2)
    async def _gate_inline(_c: Client, iq: InlineQuery) -> None:
        user = await ctx.load_user(iq.from_user)
        if not access_lost(ctx, user):
            return
        try:
            await iq.answer([], cache_time=30, is_personal=True)
        except Exception:  # noqa: BLE001
            log.debug("inline gate answer failed", exc_info=True)
        iq.stop_propagation()
