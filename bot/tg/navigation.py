"""Compact navigation, editable tool hub and pending-input dispatch."""

from __future__ import annotations

from pyrogram import filters
from pyrogram.types import ReplyKeyboardMarkup, ReplyKeyboardRemove

from .. import media_tools as mt
from .. import speech, translation
from ..errors import UserFacingError
from ..ui_state import Pending
from . import keyboards as kb
from . import texts
from .handlers_media import UploadSession, header, menu
from .i18n import _, _f, load_catalog
from .pipeline import Session
from .util import extract_urls, normalize_url, trim

N_ = texts.N_
LABELS = {
    "tools": N_("🧰 Tools"),
    "song": N_("🎵 Find a song"),
    "history": N_("🕘 History"),
    "settings": N_("⚙️ Settings"),
    "status": N_("👤 Account"),
    "help": N_("❓ Help"),
}
MEDIA = ("audio", "voice", "video", "video_note", "animation")
VIDEO = ("video", "video_note", "animation")
SPEECH = ("audio", "voice", "video", "video_note")
TOOLS = {
    "convert": (
        N_("🔄 Convert"),
        N_("Send audio, video, an image, PDF, document, spreadsheet or presentation, then choose a format."),
        (*MEDIA, "file", "textfile"),
    ),
    "compress": (N_("📦 Compress"), N_("Send a video. Choose a smaller resolution or a target file size."), VIDEO),
    "trim": (N_("✂️ Clip"), N_("Send audio or video, then choose a time range."), MEDIA),
    "gif": (N_("🎞 To GIF"), N_("Send a video. GIFs can be at most 15 seconds."), VIDEO),
    "extract": (N_("🎵 Extract audio"), N_("Send a video to extract its audio as M4A."), ("video", "video_note")),
    "identify": (
        N_("🎧 Identify song"),
        N_("Send audio, video or a voice note with a clear music clip. Up to 12 seconds are checked."),
        SPEECH,
    ),
    "transcribe": (
        N_("📜 Transcript"),
        N_(
            "Send a video link, audio, video or a voice note. Captions are free; speech needs confirmation before audio is sent to an external service."
        ),
        (*SPEECH, "url"),
    ),
    "translate": (
        N_("🌐 Translate"),
        N_(
            "Send text, a forwarded message, a .txt/.srt file, a video link or a voice note. YouTube captions are tried first. Other text goes to an external translation service."
        ),
        ("text", "url", *SPEECH, "textfile"),
    ),
    "lyrics": (
        N_("📝 Lyrics"),
        N_("Send a song title or artist (up to 200 characters), then choose a result."),
        ("text",),
    ),
    "song": (
        N_("🎵 Find a song"),
        N_("Send a song name or artist (up to 200 characters), then choose a result."),
        ("text",),
    ),
}
HUB_RE = r"^ui:(home|cancel|help|help:(download|music|tools|access)|ly:[A-Za-z0-9_-]{8}:[0-5]|tool:(convert|compress|trim|gif|extract|identify|transcribe|translate|lyrics|song)|go:(convert|compress|trim|gif|extract|identify|transcribe|translate|lyrics|song))$"


def match_label(text):
    # Exact whole-message matching only, including labels from stale keyboards.
    for action, label in LABELS.items():
        if text == label or any(text == load_catalog(lang).get(label, label) for lang in ("nl",)):
            return action
    return None


def reply_keyboard(user):
    if not user.settings.keyboard:
        return ReplyKeyboardRemove()
    return ReplyKeyboardMarkup(
        [[_(LABELS[k]) for k in pair] for pair in (("tools", "song"), ("history", "status"), ("settings", "help"))],
        resize_keyboard=True,
        is_persistent=True,
        placeholder=_("Paste a link or type a song…"),
    )


def hub_kb():
    buttons = [
        kb.Btn(_(label), callback_data="ui:tool:" + key)
        for key, (label, description, accepts) in TOOLS.items()
        if key != "song"
    ]
    return kb.Markup([buttons[i : i + 2] for i in range(0, len(buttons), 2)] + [kb.menu_row()])


def help_kb(topic=False):
    return kb.Markup(
        [
            [
                kb.Btn(_("🔗 Downloading"), callback_data="ui:help:download"),
                kb.Btn(_("🎵 Music"), callback_data="ui:help:music"),
            ],
            [
                kb.Btn(_("🧰 Tools"), callback_data="ui:help:tools"),
                kb.Btn(_("🔑 Access"), callback_data="ui:help:access"),
            ],
        ]
        + ([[kb.Btn(_("« Back"), callback_data="ui:help")]] if topic else [])
        + [kb.menu_row()]
    )


def help_topic(topic):
    body = {
        "download": N_(
            "Paste a public video or playlist link. Quick mode downloads immediately; Ask mode offers quality choices. Use /history to get a file again and /following for new uploads."
        ),
        "music": N_(
            "Type a song name to search. Music links work too. Use Tools to identify a music clip, extract audio or find lyrics."
        ),
        "tools": N_(
            "Open /tools to convert, compress, trim, make a GIF, identify songs, transcribe or translate. Each tool shows its limits before asking for input. Use /cancel to stop."
        ),
        "access": N_(
            "This is a private bot: only its owner and the people they add can use it. /status shows your access and today's usage. If a site keeps blocking downloads, the owner can add fresh cookies."
        ),
    }[topic]
    return _(body)


def _limit_duration(seconds):
    """3600 -> '60 min', 45 -> '45 s': limits read better in minutes than in raw seconds."""
    seconds = int(seconds)
    return _f("{n} min", n=seconds // 60) if seconds >= 60 else _f("{n} s", n=seconds)


class Navigation:
    def __init__(self, flow):
        self.flow, self.ctx = flow, flow.ctx
        self.pending = Pending(self.ctx.db, "default")

    async def restore(self, user, chat, *, force=False, note=None):
        # Ordinary tools no longer hide the reply keyboard with ForceReply. Telegram only delivers a new reply
        # keyboard with a message, so that message says what just happened instead of a bare "menu ready".
        if force:
            await self.ctx.send(chat, note or _("👋 Welcome!"), reply_keyboard(user))

    async def screen(self, user, chat, tool=None, edit_id=None):
        await self.pending.clear(chat, user.id)
        self.ctx.clear_cut_wait(user.id)
        if tool is None:
            text, markup = _("🧰 <b>Tools</b>\nPick a tool, then send the file, link or text."), hub_kb()
        else:
            if not await self.flow.uploads.allowed(user, chat):
                return
            label, description, _accepts = TOOLS[tool]
            cfg = self.ctx.cfg
            text = _(label) + "\n\n" + _(description)
            if tool != "convert" and set(_accepts).intersection(MEDIA):
                text += "\n\n" + _f(
                    "File limit: {mb} MB · {duration}.",
                    mb=cfg.convert_max_input_mb if tool == "convert" else cfg.media_max_input_mb,
                    duration=_limit_duration(
                        min(cfg.media_max_duration, speech.max_duration(cfg))
                        if tool in ("transcribe", "translate")
                        else cfg.media_max_duration
                    ),
                )
            if tool == "convert":
                text += "\n" + _f(
                    "Up to {mb} MB per file, {duration}, {pages} pages or {pixels} million pixels. Output: up to {output} MB.",
                    mb=cfg.convert_max_input_mb,
                    duration=_limit_duration(cfg.media_max_duration),
                    output=cfg.convert_max_output_mb,
                    pages=cfg.convert_max_pages,
                    pixels=cfg.convert_max_pixels // 1000000,
                )
            if tool == "translate":
                text += "\n" + _f(
                    "Text limit: {chars} characters. Translate to: {language}.",
                    chars=cfg.translate_max_chars,
                    language=translation.LANGUAGES.get(user.settings.translate_to or user.lang, user.lang),
                )
            text += "\n\n" + _("Send it here within 15 minutes, or tap Back.")
            markup = kb.Markup(
                [[kb.Btn(_("« Back"), callback_data="ui:home"), kb.Btn(_("✖ Cancel"), callback_data="ui:cancel")]]
            )
            await self.pending.set(chat, user.id, tool, _accepts)
        try:
            if edit_id and await self.ctx.edit(chat, edit_id, text, markup):
                return
            await self.ctx.send(chat, text, markup)
        except BaseException:
            await self.pending.clear(chat, user.id)
            raise

    async def prompt(self, user, chat, tool):
        # Old Continue buttons remain usable after an update.
        await self.screen(user, chat, tool)

    async def take(self, user, msg, kind):
        tool = await self.pending.take(msg.chat.id, user.id, kind)
        if tool == "expired":
            await self.ctx.send(
                msg.chat.id, _("That tool prompt expired. Open /tools to choose again."), reply_keyboard(user)
            )
            return "expired"
        return tool

    async def text(self, user, msg):
        try:
            return await self._text(user, msg)
        except Exception as exc:
            await self.ctx.send_error(msg.chat.id, self.ctx.error_code(exc, "tool input"), reply_to=msg.id)
            await self.restore(user, msg.chat.id)
            return True

    async def _text(self, user, msg):
        text = msg.text or ""
        if match_label(text) or text.lstrip().startswith("/"):
            return False
        tool = await self.take(user, msg, "url" if extract_urls(text) else "text")
        if not tool:
            return False
        if tool == "expired":
            return True
        self.ctx.spawn(self.run_text(user, msg, tool), "tool-input")
        return True

    async def run_text(self, user, msg, tool):
        try:
            await self.dispatch_text(user, msg, tool)
        except Exception as exc:
            await self.ctx.send_error(msg.chat.id, self.ctx.error_code(exc, "tool input"), reply_to=msg.id)
        finally:
            if not self.ctx.drain_finished:
                await self.restore(user, msg.chat.id)

    async def dispatch_text(self, user, msg, tool):
        text = msg.text or ""
        if not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        if tool == "song":
            if 2 <= len(text.strip()) <= 200:
                await self.flow.search(user, msg.chat.id, text.strip(), msg.id)
        elif tool == "lyrics":
            async with self.flow.features.job(user, msg.chat.id, msg.id) as work:
                if work:
                    choices = await self.flow.lyrics.search(text)
                    self.flow.features.check(work[0], user)
                    if choices:
                        sid = self.ctx.sessions.put(Session(user.id, "", results=choices))
                        rows = [
                            [kb.Btn(trim(f"{item['artist']} - {item['title']}", 60), callback_data=f"ui:ly:{sid}:{i}")]
                            for i, item in enumerate(choices)
                        ]
                        await self.ctx.send(
                            user.id, _("📝 Choose a song for lyrics:"), kb.Markup(rows + [kb.menu_row()])
                        )
                    else:
                        await self.ctx.send(user.id, _("📝 I couldn't find reliable lyrics for this song."))
        elif tool == "transcribe":
            url = normalize_url(extract_urls(text)[0])
            sess = Session(user.id, url)
            sid = self.ctx.sessions.put(sess)
            await self.flow.features.transcript(user, sid, sess, msg)
        elif tool == "translate":
            if extract_urls(text):
                await self.flow.translations.url(user, msg, normalize_url(extract_urls(text)[0]))
            else:
                await self.flow.translations.run(user, msg, text)

    async def media(self, user, msg):
        document = getattr(msg, "document", None)
        textfile = document and (document.file_name or "").lower().endswith((".txt", ".srt"))
        media = mt.media_from_message(msg)
        if not textfile and media is None:
            return False
        tool = await self.take(user, msg, "textfile" if textfile else media.kind)
        if not tool:
            return False
        if tool == "expired":
            return True
        if not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return True
        if textfile and tool != "convert":
            await self.flow.translations.file(user, msg)
            await self.restore(user, msg.chat.id)
            return True
        try:
            if media is None:
                raise UserFacingError("convert_type")
            from ..conversion import IMAGES, extension

            if tool == "convert" and getattr(msg, "media_group_id", None) and extension(media.name) in IMAGES:
                await self.flow.uploads.conversions.album_card(user, msg)
                await self.restore(user, msg.chat.id)
                return True
            self.flow.uploads.metadata_limits(media)
            sess = UploadSession(user.id, media, msg.id)
            sid = self.ctx.sessions.put(sess)
            if tool == "translate":
                await self.flow.translations.voice(user, sid, sess, msg)
            elif tool == "transcribe":
                await self.flow.features.uploaded_transcript(user, sid, sess, msg)
            elif tool == "convert":
                await self.flow.uploads.conversions.show(user, sid, sess, msg.chat.id)
            elif tool in ("compress", "gif"):
                if tool not in mt.operations(media.kind):
                    await self.ctx.send_error(msg.chat.id, "media_failed", reply_to=msg.id)
                else:
                    await self.ctx.send(msg.chat.id, header(media), menu(sid, media.kind, tool), msg.id)
            elif tool == "trim":
                await self.flow.uploads.ask_range(user, sid, sess, msg, "trim")
            else:
                await self.flow.uploads.run(user, sess, msg.chat.id, tool)
        except Exception as exc:
            await self.ctx.send_error(msg.chat.id, self.ctx.error_code(exc, "tool input"), reply_to=msg.id)
        await self.restore(user, msg.chat.id)
        return True


def register_navigation(app, ctx, flow):
    nav = flow.nav

    @app.on_message(filters.private & filters.command(["tools", "convert", "song", "transcribe", "translate"]))
    async def tool_cmd(client, msg):
        user = await ctx.gate(msg.from_user)
        if user is None:
            return
        tool = msg.command[0].split("@")[0]
        await nav.screen(user, msg.chat.id, None if tool == "tools" else tool)

    @app.on_callback_query(filters.regex(HUB_RE))
    async def hub_cb(client, q):
        user = await ctx.gate(q.from_user, q)
        if user is None or q.message is None or q.message.chat.id != user.id:
            return
        await q.answer()
        action = q.data[3:]
        if action.startswith("ly:"):
            prefix, sid, index = action.split(":")
            sess = ctx.sessions.get(sid)
            if not isinstance(sess, Session) or sess.user_id != user.id or int(index) >= len(sess.results or []):
                await ctx.send(user.id, _(texts.SESSION_EXPIRED))
                return
            song = Session(user.id, "", music=sess.results[int(index)])
            ctx.spawn(flow.show_lyrics(user, song, q.message), "lyrics")
        elif action == "cancel":
            await nav.pending.clear(user.id, user.id)
            ctx.clear_cut_wait(user.id)
            await ctx.edit(user.id, q.message.id, texts.error_text("cancelled"), hub_kb())
            await nav.restore(user, user.id)
        elif action == "help" or action.startswith("help:"):
            await nav.pending.clear(user.id, user.id)
            await ctx.edit(
                user.id,
                q.message.id,
                help_topic(action[5:]) if ":" in action else _("❓ <b>Help</b>\nPick a topic to see how it works."),
                help_kb(topic=action.startswith("help:")),
            )
        elif action.startswith("go:"):
            await nav.screen(user, user.id, action[3:], q.message.id)
        else:
            await nav.screen(user, user.id, action[5:] if action.startswith("tool:") else None, q.message.id)
