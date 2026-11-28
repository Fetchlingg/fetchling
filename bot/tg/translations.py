"""Owned, bounded translation cards with in-place Original/Translated toggles."""

from __future__ import annotations

import asyncio
import io
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from pyrogram import enums, filters
from pyrogram import errors as tg_errors
from pyrogram.types import InputMediaDocument

from .. import transcripts as tr
from .. import translation as trn
from ..errors import UserFacingError
from . import keyboards as kb
from . import texts
from .i18n import _
from .pipeline import Session
from .util import with_flood_retry

CALLBACK_RE = r"^tt:([A-Za-z0-9_-]{8}):(go|o|t)$"


@dataclass
class TextCard:
    user_id: int
    original: str
    translated: str = ""
    srt: bool = False
    expires: float = 0
    message_id: int = 0
    document: bool = False
    source: object = None
    working: bool = False


def card_kb(sid, ready=False):
    return kb.Markup(
        [
            [
                kb.Btn(_("Original"), callback_data=f"tt:{sid}:o"),
                kb.Btn(
                    _("Translated") if ready else _("🌐 Translate"),
                    callback_data=f"tt:{sid}:t" if ready else f"tt:{sid}:go",
                ),
            ],
            [kb.Btn(_("« Back"), callback_data="ui:home")],
        ]
    )


class Translations:
    def __init__(self, flow):
        self.flow, self.ctx = flow, flow.ctx
        self.cards = OrderedDict()

    async def alert(self, kind):
        admins = sorted(self.ctx.cfg.admin_ids)
        if admins:
            await self.ctx.send(
                admins[0],
                _("🌐 Translation paused: character budget reached (UTC).")
                if kind == "budget"
                else _(
                    "🌐 Translation paused: API circuit breaker opened. Check credentials, balance or service availability."
                ),
            )

    def remember(self, user, text, *, srt=False, source=None):
        card = TextCard(user.id, text, srt=srt, expires=time.monotonic() + 900, source=source)
        sid = self.ctx.sessions.put(card)
        self.cards[sid] = card
        while len(self.cards) > 8:
            _, old = self.cards.popitem(last=False)
            old.original = old.translated = ""
            old.source = None
        return sid, card

    async def deliver(self, user, text, *, srt=False, source=None):
        sid, card = self.remember(user, text, srt=srt, source=source)
        await self.render(user.id, sid, card, text)
        return sid, card

    async def render(self, chat, sid, card, text, *, edit=False):
        markup = card_kb(sid, bool(card.translated))
        document = card.document or card.srt or len(tr.messages(text)) > 1
        if document:
            file = io.BytesIO(text.encode("utf-8"))
            file.name = "translation.srt" if card.srt else "translation.txt"
            if edit:
                try:
                    await with_flood_retry(
                        lambda: self.ctx.client.edit_message_media(
                            chat, card.message_id, InputMediaDocument(file), reply_markup=markup
                        )
                    )
                except tg_errors.MessageNotModified:
                    pass
            else:
                sent = await with_flood_retry(lambda: self.ctx.client.send_document(chat, file, reply_markup=markup))
                card.message_id = sent.id
            card.document = True
        elif edit:
            try:
                await with_flood_retry(
                    lambda: self.ctx.client.edit_message_text(
                        chat, card.message_id, text, parse_mode=enums.ParseMode.DISABLED, reply_markup=markup
                    )
                )
            except tg_errors.MessageNotModified:
                pass
        else:
            sent = await with_flood_retry(
                lambda: self.ctx.client.send_message(
                    chat, text, parse_mode=enums.ParseMode.DISABLED, reply_markup=markup
                )
            )
            card.message_id = sent.id

    async def translated(self, user, card, job):
        target = user.settings.translate_to or user.lang
        # Captions exposed by yt-dlp include YouTube tlang translations. Try those before paid text.
        source = card.source
        if source and source.url:
            try:
                info = await self.flow.features.info(source)
                from urllib.parse import urlsplit

                host = (urlsplit(info.webpage_url).hostname or "").lower()
                if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
                    entry = tr.caption_format(tr.languages(info.raw).get(target, []))
                    if entry:
                        raw = await self.ctx.wait_for_worker(
                            asyncio.to_thread(tr.fetch, entry["url"], info.webpage_url), 45
                        )
                        cues = tr.parse(raw, entry["ext"])
                        if card.srt:
                            # Independent/manual target captions can use a different timeline. Never
                            # replace the original SRT framing with those; use guarded text fallback.
                            original = tr.parse(card.original.encode(), "srt")
                            if [(c.start, c.end) for c in cues] != [(c.start, c.end) for c in original]:
                                raise ValueError("caption timeline differs")
                        result = tr.srt(cues) if card.srt else tr.plain(cues)
                        if result.strip():
                            return result
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # Free provider unavailable: guarded paid fallback.
        return await trn.translate(
            self.ctx.db,
            self.ctx.cfg,
            user.id,
            card.original,
            target,
            check=lambda: self.flow.features.check(job, user),
            alert=self.alert,
        )

    async def run(self, user, msg, text):
        async with self.flow.features.job(user, msg.chat.id, msg.id) as work:
            if not work:
                return
            job, _status = work
            if not text.strip() or len(text) > self.ctx.cfg.translate_max_chars:
                raise UserFacingError("translate_limit")
            sid, card = self.remember(user, text, srt=bool(trn.SRT.match(text.replace("\r\n", "\n"))))
            card.translated = await self.translated(user, card, job)
            self.flow.features.check(job, user)
            await self.render(user.id, sid, card, card.translated)
            await self.flow.pipe.consume(user, cached=False)

    async def from_cues(self, user, msg, cues, job, source=None):
        original = tr.srt(cues)
        sid, card = self.remember(user, original, srt=True, source=source)
        if len(original) > self.ctx.cfg.translate_max_chars:
            raise UserFacingError("translate_limit")
        card.translated = await self.translated(user, card, job)
        self.flow.features.check(job, user)
        await self.render(user.id, sid, card, card.translated)
        await self.flow.pipe.consume(user, cached=False)

    async def url(self, user, msg, url):
        sess = Session(user.id, url)
        sess.translate = True
        sid = self.ctx.sessions.put(sess)
        # Existing transcript extraction, quota, scheduler and speech consent paths.
        await self.flow.features.transcript(user, sid, sess, msg, action="ta")

    async def voice(self, user, sid, sess, msg):
        sess.translate = True
        await self.flow.features.uploaded_transcript(user, sid, sess, msg)

    async def file(self, user, msg):
        if not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        doc = msg.document
        if not 0 < doc.file_size <= self.ctx.cfg.translate_max_chars * 4:
            await self.ctx.send_error(msg.chat.id, "translate_limit", reply_to=msg.id)
            return
        # Bound Telegram receipt too; generated paths only, no original filename on disk.
        with tempfile.TemporaryDirectory(prefix="translate-", dir=self.ctx.cfg.downloads_dir) as root:
            path = Path(root) / "input.txt"

            def progress(current, total):
                if current > self.ctx.cfg.translate_max_chars * 4:
                    self.ctx.client.stop_transmission()

            try:
                await asyncio.wait_for(
                    self.ctx.client.download_media(doc.file_id, file_name=str(path), progress=progress), 60
                )
                if path.stat().st_size > self.ctx.cfg.translate_max_chars * 4:
                    raise ValueError()
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, ValueError, asyncio.TimeoutError):
                await self.ctx.send_error(msg.chat.id, "translate_limit", reply_to=msg.id)
                return
            await self.run(user, msg, text)

    async def translate_card(self, user, msg, sid, card):
        try:
            async with self.flow.features.job(user, user.id, msg.id) as work:
                if not work:
                    return
                job, _status = work
                if len(card.original) > self.ctx.cfg.translate_max_chars:
                    raise UserFacingError("translate_limit")
                card.translated = await self.translated(user, card, job)
                self.flow.features.check(job, user)
                if not card.document and len(tr.messages(card.translated)) > 1:
                    # Telegram cannot turn a text message into a document. Edit the same
                    # card to a preview and send the complete translation as a file.
                    file = io.BytesIO(card.translated.encode())
                    file.name = "translation.txt"
                    await with_flood_retry(lambda: self.ctx.client.send_document(user.id, file))
                await self.render(
                    user.id,
                    sid,
                    card,
                    tr.messages(card.translated)[0] if not card.document else card.translated,
                    edit=True,
                )
                await self.flow.pipe.consume(user, cached=False)
        finally:
            card.working = False


def register_translations(app, ctx, flow):
    @app.on_callback_query(filters.regex(CALLBACK_RE))
    async def toggle(client, q):
        user = await ctx.gate(q.from_user, q)
        if user is None or q.message is None or q.message.chat.id != user.id:
            return
        prefix, sid, action = q.data.split(":")
        cards = flow.translations
        card = cards.cards.get(sid)
        if not card or card.user_id != user.id or card.message_id != q.message.id or card.expires <= time.monotonic():
            await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
            return
        if card.working:
            await q.answer(_(texts.ERRORS["translate_busy"]), show_alert=True)
            return
        await q.answer()
        if not await flow.uploads.allowed(user, user.id):
            return
        if action == "go" and not card.translated:
            if card.working:
                return  # Another callback started it while this one was answering Telegram.
            card.working = True
            ctx.spawn(cards.translate_card(user, q.message, sid, card), "translation")
        else:
            text = card.original if action == "o" else card.translated
            if text:
                await cards.render(user.id, sid, card, tr.messages(text)[0] if not card.document else text, edit=True)
