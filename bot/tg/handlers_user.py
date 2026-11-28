"""/start /help /settings /status /cancel, generic callbacks, deep links and inline mode."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from pyrogram import Client, filters
from pyrogram import errors as tg_errors
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultCachedDocument,
    InlineQueryResultCachedVideo,
    InputTextMessageContent,
    Message,
)

from .. import spotify
from ..downloader import Choice
from ..errors import UserFacingError
from . import keyboards as kb
from . import texts
from .ctx import Ctx, UserCtx
from .follow_targets import targets_enabled
from .handlers_download import DownloadFlow
from .i18n import _, _f, set_lang
from .navigation import help_kb, match_label, reply_keyboard
from .pipeline import Req, Session, access_lost
from .site_defaults import choice_label, site_name
from .util import BLOCKED_ERRORS, b64_decode, b64_encode, extract_urls, normalize_url, trim

log = logging.getLogger(__name__)

INLINE_HEIGHTS = (1080, 720, 480, 360, 0)


# --------------------------------------------------------------------------- views


async def plan_summary(ctx: Ctx, user: UserCtx) -> str:
    used = await ctx.usage_today(user)
    return texts.plan_line(user.plan.name, user.plan.until, used, user.plan.daily_limit)


def settings_view(ctx: Ctx, user: UserCtx) -> tuple[str, Any]:
    eff = user.settings.effective_quality(user.plan)
    return (
        texts.settings_text(user.plan.name, user.plan.max_height),
        kb.settings_kb(user.settings, eff, user.lang, ctx.cfg.languages),
    )


def site_defaults_view(ctx: Ctx, user: UserCtx) -> tuple[str, Any]:
    defaults = user.settings.site_defaults
    sites = sorted(defaults)
    sid = ctx.sessions.put(Session(user.id, "", extra=sites))
    rows = [
        [
            kb.Btn(
                _f("Reset {site} · {choice}", site=site_name(site), choice=choice_label(defaults[site])),
                callback_data=f"st:site-reset:{sid}:{index}",
            )
        ]
        for index, site in enumerate(sites)
    ]
    if sites:
        rows.append([kb.Btn(_("Reset all site defaults"), callback_data="st:site-clear")])
    rows.append([kb.Btn(_("« Back"), callback_data="st:open")])
    return (_("🌐 Site defaults") if sites else _("No site defaults set."), kb.Markup(rows))


def deep_link_payload(ctx: Ctx, user_id: int, url: str) -> str:
    """Start-parameter (<= 64 chars): inline base64 for short URLs, else an in-memory session id."""
    inline = "u" + b64_encode(url)
    if len(inline) <= 64:
        return inline
    return "s" + ctx.sessions.put(Session(user_id, url))


def resolve_payload(ctx: Ctx, user_id: int, payload: str) -> str | None:
    try:
        if payload.startswith("u"):
            url = b64_decode(payload[1:])
            return url if extract_urls(url) else None
        if payload.startswith("s"):
            sess = ctx.sessions.get(payload[1:])
            return sess.url if isinstance(sess, Session) and sess.user_id == user_id else None
    except (ValueError, UnicodeDecodeError):
        return None
    return None


async def cached_inline_media(ctx: Ctx, flow: DownloadFlow, user: UserCtx, url: str) -> dict[str, dict]:
    """First cached video/audio/document entry for the URL, keyed by 'video' / 'audio'."""
    from .pipeline import _blocked_media

    pipe = flow.pipe
    found: dict[str, dict] = {}
    if await pipe.quota_blocked(user, cached=True):
        return found
    base = await pipe.resolve_base(url)
    if not base:
        return found
    tried: set[str] = set()
    video_choices = [pipe.make_choice(user)] + [pipe.make_choice(user, height=h) for h in INLINE_HEIGHTS]
    audio_choices = [pipe.make_choice(user, kind="audio"), pipe.make_choice(user, kind="audio", audio_fmt="mp3")]
    for group, choices in (("video", video_choices), ("audio", audio_choices)):
        for choice in choices:
            key, _ = pipe.key_for(base, choice)
            if key in tried:
                continue
            tried.add(key)
            media = await ctx.db.cache_get(key)
            if media and len(media) == 1 and (user.plan.allow_any_filetype or not _blocked_media(media)):
                found[group] = media[0]
                break
    return found


def inline_result(entry: dict) -> Any:
    cap, title = entry.get("cap", ""), trim(entry.get("title") or "Media", 60)
    kind = entry.get("type")
    if kind == "audio":
        return InlineQueryResultCachedAudio(audio_file_id=entry["file_id"], caption=cap)
    if kind in ("video", "animation"):
        return InlineQueryResultCachedVideo(
            video_file_id=entry["file_id"], title=("🎬 " if kind == "video" else "") + title, caption=cap
        )
    return InlineQueryResultCachedDocument(document_file_id=entry["file_id"], title=title, caption=cap)


# --------------------------------------------------------------------------- registration


def register_user_handlers(app: Client, ctx: Ctx, flow: DownloadFlow) -> None:

    def user_is_owner(m: Any) -> bool:
        return bool(getattr(m, "from_user", None)) and m.from_user.id in ctx.cfg.admin_ids

    async def send_welcome(user: UserCtx, chat_id: int, message_id: int | None = None) -> None:
        text = texts.welcome(ctx.cfg.brand, user.first_name, await plan_summary(ctx, user))
        if message_id is None:
            await ctx.send(chat_id, text, reply_keyboard(user) if user.settings.keyboard else kb.start_kb())
        elif not await ctx.edit(chat_id, message_id, text, kb.start_kb()):
            await ctx.send(chat_id, text, kb.start_kb())

    @app.on_message(filters.private & filters.command("start"))
    async def start_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        await flow.nav.pending.clear(m.chat.id, user.id)
        if len(m.command) > 1 and m.command[1] in ("tools", "convert", "song", "translate"):
            await flow.nav.restore(user, m.chat.id, force=True)
            await flow.nav.screen(user, m.chat.id, None if m.command[1] == "tools" else m.command[1])
            return
        if len(m.command) > 1:
            url = resolve_payload(ctx, user.id, m.command[1])
            if url:
                ctx.spawn(flow.process_url(user, m.chat.id, normalize_url(url), m.id), "deeplink")
                return
        await send_welcome(user, m.chat.id)

    @app.on_message(filters.private & filters.command("help"))
    async def help_cmd(client: Client, m: Message) -> None:
        if await ctx.gate(m.from_user) is None:
            return
        await ctx.send(m.chat.id, texts.help_text(ctx.cfg.brand, user_is_owner(m)), help_kb())

    @app.on_message(filters.private & filters.command("settings"))
    async def settings_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        text, markup = settings_view(ctx, user)
        await ctx.send(m.chat.id, text, markup)

    @app.on_message(filters.private & filters.command("status"))
    async def status_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        used = await ctx.usage_today(user)
        total = int(user.row.get("total_count") or 0)
        mb = user.plan.max_bytes // (1024 * 1024)
        text = texts.status_text(user.plan.name, user.plan.until, used, user.plan.daily_limit, total, mb, user.id)
        jobs = [j for j in ctx.user_jobs.all() if j.user_id == user.id]
        rows = []
        if jobs:  # what is running right now, each with its own cancel button
            import time as _t
            from urllib.parse import urlsplit

            text += "\n\n" + _f("⏳ <b>Running now: {n}</b>", n=len(jobs))
            for j in jobs[:10]:
                url = getattr(getattr(j, "resume", None), "url", "") or ""
                site = (urlsplit(url).hostname or "").removeprefix("www.") if url else _("a file")
                mins = int((_t.monotonic() - j.created) // 60)
                label = f"✖ {site} · {mins} min"
                rows.append([kb.Btn(label[:60], callback_data=f"c:{j.id}")])
            if len(jobs) > 1:
                rows.append([kb.Btn(_("✖ Cancel all"), callback_data="ca")])
        if getattr(user.settings, "advanced", False) and getattr(ctx.cfg, "quiet_hours", None):
            from urllib.parse import urlsplit

            queued = await ctx.db.scheduled_list(user.id)
            if queued:
                text += "\n\n" + _f("🌙 <b>Queued for quiet hours: {n}</b>", n=len(queued))
                for item in queued:
                    site = (urlsplit(item["url"]).hostname or "").removeprefix("www.")
                    rows.append([kb.Btn(_f("✖ Cancel {site}", site=site[:48]), callback_data=f"tc:{item['id']}")])
        await ctx.send(m.chat.id, text, kb.Markup(rows) if rows else None)

    @app.on_callback_query(filters.regex(r"^tc:\d{1,19}$"))
    async def cancel_scheduled(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None or access_lost(ctx, user):
            return
        removed = await ctx.db.scheduled_remove(user.id, int(q.data[3:]))
        await q.answer(_f("✖ Cancelled {n}.", n=int(removed)))

    @app.on_callback_query(filters.regex(r"^ca$"))
    async def cancel_all_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None:
            return
        n = 0
        for j in [j for j in ctx.user_jobs.all() if j.user_id == user.id]:
            n += bool(ctx.user_jobs.cancel(j.id, user.id))
        await q.answer(_f("✖ Cancelled {n}.", n=n))

    @app.on_message(filters.private & filters.command("cancel"))
    async def cancel_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        pending = await flow.nav.pending.clear(m.chat.id, user.id)
        ctx.clear_cut_wait(user.id)
        n = ctx.user_jobs.cancel_user(user.id)
        if ctx.db is not None:
            n += await ctx.db.live_remove(user.id)
        await ctx.send(
            m.chat.id, _(texts.CANCELLING) if n or pending else _(texts.NO_ACTIVE_JOBS), reply_keyboard(user), m.id
        )

    async def navigation_text(user, m):
        action = match_label(m.text or "")
        if not action:
            return False
        await flow.nav.pending.clear(m.chat.id, user.id)
        ctx.clear_cut_wait(user.id)
        if action in ("tools", "song"):
            await flow.nav.screen(user, m.chat.id, "song" if action == "song" else None)
        elif action == "settings":
            await ctx.send(m.chat.id, *settings_view(ctx, user))
        elif action == "history":
            await show_history(user, m.chat.id, 0)
        elif action == "status":
            await status_cmd(client=ctx.client, m=m)
        elif action == "help":
            await ctx.send(m.chat.id, texts.help_text(ctx.cfg.brand, user.id in ctx.cfg.admin_ids), help_kb())
        return True

    flow.navigation_text = navigation_text

    # ---- generic callbacks ---------------------------------------------------------------------
    async def show_screen(q: CallbackQuery, text: str, markup: Any) -> None:
        """Replace a text message with this screen (the main menu is one); media messages get a new message."""
        if q.message.text and await ctx.edit(q.message.chat.id, q.message.id, text, markup):
            return
        await ctx.send(q.message.chat.id, text, markup)

    @app.on_callback_query(filters.regex(r"^(x|xx|help)$"))
    async def misc_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None or q.message is None:
            return
        await q.answer()
        if q.data == "xx":  # ✖ Close: remove the message
            await ctx.delete(q.message.chat.id, q.message.id)
        elif q.data == "x":  # 🏠 Main menu
            await flow.nav.pending.clear(user.id, user.id)
            ctx.clear_cut_wait(user.id)
            await send_welcome(user, q.message.chat.id, q.message.id if q.message.text else None)
        else:
            await show_screen(q, texts.help_text(ctx.cfg.brand, user.id in ctx.cfg.admin_ids), help_kb())

    @app.on_callback_query(filters.regex(r"^st:"))
    async def settings_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None or q.message is None:
            return
        parts = q.data.split(":")
        action = parts[1]
        s = user.settings
        view: tuple[str, Any] | None = None
        if action == "open":
            view = settings_view(ctx, user)
        elif action in ("sites", "site-reset", "site-clear"):
            if not s.advanced or access_lost(ctx, user):
                await q.answer()
                return
            if action == "site-reset":
                selection = flow.get_session(parts[2], user.id) if len(parts) == 4 else None
                if selection is None or not isinstance(selection.extra, list) or not parts[3].isdigit():
                    await q.answer(_(texts.SESSION_EXPIRED))
                    return
                index = int(parts[3])
                if index < len(selection.extra):
                    s.site_defaults.pop(selection.extra[index], None)
                    await ctx.save_settings(user)
            elif action == "site-clear":
                s.site_defaults.clear()
                await ctx.save_settings(user)
            view = site_defaults_view(ctx, user)
        elif action == "keyboard":
            s.keyboard = not s.keyboard
        elif action == "target":
            from ..translation import LANGUAGES

            rows = [[kb.Btn(name, callback_data="st:settarget:" + code)] for code, name in LANGUAGES.items()]
            rows.insert(0, [kb.Btn(_("Interface language"), callback_data="st:settarget:auto")])
            view = (
                _("🌐 Choose a translation language:"),
                kb.Markup(rows + [[kb.Btn(_("« Back"), callback_data="st:open")]]),
            )
        elif action == "settarget":
            from ..translation import LANGUAGES

            if len(parts) < 3 or parts[2] not in (*LANGUAGES, "auto"):
                await q.answer()
                return
            s.translate_to = "" if parts[2] == "auto" else parts[2]
        elif action == "lang":
            view = (texts.language_text(), kb.language_kb(user.lang, ctx.cfg.languages))
        elif action == "setl":
            code = parts[2] if len(parts) > 2 else ""
            if code not in ctx.cfg.languages:
                await q.answer()
                return
            s.lang = code
            user.lang = code
            set_lang(code)
        elif action == "mode":
            s.mode = "ask" if s.mode == "quick" else "quick"
        elif action == "adv":
            s.advanced = not s.advanced
        elif action in ("codec", "alang", "slang"):
            field, order = {
                "codec": ("codec", kb.CODECS),
                "alang": ("audio_lang", kb.AUDIO_LANGS),
                "slang": ("sub_langs", kb.SUB_LANGS),
            }[action]
            cur = getattr(s, field)
            setattr(s, field, order[(order.index(cur) + 1) % len(order)] if cur in order else order[0])
        elif action == "af":
            order = kb.AUDIO_FORMATS
            s.audio = order[(order.index(s.audio) + 1) % len(order)]
        elif action in ("doc", "sb", "subs"):
            setattr(s, action, not getattr(s, action))
        elif action == "q":
            eff = s.effective_quality(user.plan)
            view = (texts.quality_picker_text(), kb.quality_picker_kb(eff, user.plan.max_height))
        elif action == "setq":
            value = int(parts[2])
            if value not in kb.QUALITY_STEPS:
                await q.answer()
                return
            s.quality = value
        else:
            await q.answer()
            return
        if action not in ("open", "q", "lang", "target", "sites", "site-reset", "site-clear"):
            await ctx.save_settings(user)
        if action in ("setl", "keyboard"):
            note = (
                _("✅ Language changed.")
                if action == "setl"
                else _("⌨️ Keyboard is on.")
                if user.settings.keyboard
                else _("⌨️ Keyboard hidden.")
            )
            await flow.nav.restore(user, q.message.chat.id, force=True, note=note)
        await q.answer()
        text, markup = view or settings_view(ctx, user)
        await ctx.edit(q.message.chat.id, q.message.id, text, markup)

    # ---- history (private: every query is scoped to the caller's own user id) -------------------
    async def show_history(user: UserCtx, chat_id: int, offset: int, edit_id: int | None = None) -> None:
        rows, total = await ctx.db.history_page(user.id, offset, kb.HISTORY_PAGE)
        if not rows and offset:
            offset = 0
            rows, total = await ctx.db.history_page(user.id, 0, kb.HISTORY_PAGE)
        text, markup = texts.history_header(total, offset, len(rows)), kb.history_kb(rows, offset, total)
        if edit_id is None or not await ctx.edit(chat_id, edit_id, text, markup):
            await ctx.send(chat_id, text, markup)

    @app.on_message(filters.private & filters.command("history"))
    async def history_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        await show_history(user, m.chat.id, 0)

    @app.on_callback_query(filters.regex(r"^(hp:\d{1,5}|hx|hxy|h:\d{1,12})$"))
    async def history_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None or q.message is None:
            return
        chat_id, data = q.message.chat.id, q.data
        if chat_id != user.id:  # history only ever lives in the user's own private chat
            await q.answer()
            return
        if data.startswith("hp:"):
            await q.answer()
            await show_history(user, chat_id, int(data[3:]), q.message.id)
        elif data == "hx":
            await q.answer()
            await ctx.edit(chat_id, q.message.id, texts.history_clear_confirm(), kb.history_clear_kb())
        elif data == "hxy":
            n = await ctx.db.history_clear(user.id)
            await q.answer(texts.history_cleared(n))
            await show_history(user, chat_id, 0, q.message.id)
        else:
            row = await ctx.db.history_get(user.id, int(data[2:]))
            if row is None:
                await q.answer(texts.history_gone(), show_alert=True)
                return
            await q.answer()
            ctx.spawn(resend(user, row), "history-resend")

    async def resend(user: UserCtx, row: dict) -> None:
        """Get a history entry again: copy the old message(s) -> cached file -> fresh download."""
        pipe = flow.pipe
        if access_lost(ctx, user):
            return
        async with pipe.quota_guard(user), ctx.track_activity():
            if access_lost(ctx, user):
                return
            if ctx.drain_finished:
                await ctx.send_error(user.id, "restarting")
                return
            if await pipe.quota_blocked(user, cached=True):
                await ctx.send_error(user.id, "quota")
                return
            choice = Choice(kind="audio") if row.get("kind") == "audio" else None
            markup = (
                None
                if row.get("kind") == "photo"
                else kb.delivered_kb(pipe.new_session(user.id, row["url"], None, choice), share_url=row["url"])
            )
            ids: list[int] = []
            msg_ids = row.get("msg_ids") or []
            try:
                for i, mid in enumerate(msg_ids, 1):
                    if access_lost(ctx, user):  # /revoke landed while the parts were being copied
                        return
                    sent = await app.copy_message(
                        user.id, user.id, int(mid), reply_markup=markup if i == len(msg_ids) else None
                    )
                    ids.append(sent.id)
            except BLOCKED_ERRORS:
                return
            except (tg_errors.RPCError, AttributeError, ValueError):
                ids = []  # the user deleted the old message(s)
            if ids:
                await pipe.consume(user, cached=True)
                await ctx.db.history_update_msgs(user.id, row["id"], ids)
                return
            media = await ctx.db.cache_get(row.get("key") or "")
            if media:
                try:
                    sent_ids = await pipe.send_cached(user.id, media, markup, user=user)
                except UserFacingError:
                    return  # /revoke landed while sending
                if sent_ids:
                    await pipe.consume(user, cached=True)
                    await ctx.db.history_update_msgs(user.id, row["id"], sent_ids)
                    return
        token = (row.get("key") or "").partition("|")[2]
        kind = row.get("kind") if row.get("kind") in ("video", "audio") else "video"
        try:
            choice = Choice.parse(token) if token else pipe.make_choice(user, kind=kind)
        except ValueError:
            choice = pipe.make_choice(user, kind=kind)
        if choice.extra:
            if not spotify.is_spotify_url(row["url"]):
                # the custom options themselves aren't kept, so this exact version can't be made again;
                # say so instead of quietly sending a different file (the history entry stays)
                await ctx.send(user.id, texts.history_custom_gone())
                return
            choice = replace(choice, extra="")  # a Spotify track: the match is looked up again from the link
        if row.get("kind") == "photo" and (row.get("key") or "").endswith(":doc"):
            choice = replace(choice, as_document=True)
        req = Req(user, user.id, row["url"], choice)
        if await pipe.request(req) and req.remembered:
            await ctx.db.history_delete(user.id, row["id"])  # delivered and the new entry was saved

    # ---- following -------------------------------------------------------------------------------
    @app.on_message(filters.private & filters.command("following"))
    async def following_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        text, markup = await ctx.subs.list_text(user)
        await ctx.send(m.chat.id, text, markup)

    @app.on_callback_query(filters.regex(r"^(sl|(su|ft|fp):\d{1,12})$"))
    async def following_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None or q.message is None:
            return
        if q.data.startswith(("ft:", "fp:")):
            if q.message.chat.id != user.id or not user.settings.advanced or not targets_enabled(ctx, user):
                await q.answer()
                return
            sub_id = int(q.data[3:])
            if q.data.startswith("ft:"):
                await q.answer()
                await ctx.subs.prompt_target(user, sub_id)
                return
            await ctx.db.sub_set_target(user.id, sub_id, None)
            await q.answer()
        elif q.data.startswith("su:"):
            removed = await ctx.db.sub_remove(user.id, int(q.data[3:]))
            await q.answer(texts.unfollowed() if removed else "")
        else:
            await q.answer()
        text, markup = await ctx.subs.list_text(user)
        if not await ctx.edit(q.message.chat.id, q.message.id, text, markup):
            await ctx.send(q.message.chat.id, text, markup)

    # ---- inline mode -----------------------------------------------------------------------------
    @app.on_inline_query()
    async def inline_query(client: Client, iq: InlineQuery) -> None:
        user = await ctx.gate(iq.from_user)
        if user is None or access_lost(ctx, user):
            await iq.answer([], cache_time=5)
            return
        urls = extract_urls(iq.query or "")
        if not urls:
            await iq.answer([], cache_time=5, switch_pm_text=_("Paste a link to share it"), switch_pm_parameter="help")
            return
        url = normalize_url(urls[0])
        # Telegram doesn't tell the bot which inline result was sent, so a daily limit couldn't count it:
        # people with a limit get the "open the bot" card, where the download is counted as usual.
        found = {} if user.plan.daily_limit > 0 else await cached_inline_media(ctx, flow, user, url)
        results = [inline_result(found[k]) for k in ("video", "audio") if k in found]
        payload = deep_link_payload(ctx, user.id, url)
        link = f"https://t.me/{ctx.bot_username}?start={payload}"
        if not results:
            results = [
                InlineQueryResultArticle(
                    title=_("⬇️ Open the bot to download"),
                    description=trim(url, 70),
                    input_message_content=InputTextMessageContent(
                        f"🔗 {url}\n\n" + _f("Get it with the bot: {link}", link=link)
                    ),
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(_("⬇️ Open bot"), url=link)]]),
                )
            ]
        await iq.answer(
            results,
            cache_time=10,
            is_personal=True,
            switch_pm_text=_("Open bot") if not found else "",
            switch_pm_parameter=payload if not found else "",
        )
