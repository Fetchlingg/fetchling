"""URL messages, /cut, text search, ask-mode cards, quality/audio/playlist/cancel callbacks."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import logging
import re
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram import errors as tg_errors
from pyrogram.types import CallbackQuery, ForceReply, Message, ReplyParameters

from .. import lyrics, photos, spotify, youtubemusic
from ..downloader import Choice, MediaInfo, extra_digest, parse_user_args
from ..errors import UserFacingError
from . import keyboards as kb
from . import texts
from .ctx import UNLIMITED_HEIGHT, Ctx, UserCtx
from .i18n import _, _f
from .pipeline import (
    EXTRACT_TIMEOUT,
    Pipeline,
    PlaylistPick,
    Req,
    RetryFailed,
    Session,
    access_lost,
    is_audio_only,
    spotify_meta,
)
from .scheduled import ScheduledDownloads, ScheduledPick
from .site_defaults import SITE_CHOICES, SITE_LIMIT, site_key
from .util import (
    BLOCKED_ERRORS,
    MAX_URLS_PER_MESSAGE,
    chat_action,
    extract_urls,
    fmt_size,
    normalize_url,
    parse_cut,
    strip_urls,
    with_flood_retry,
)

log = logging.getLogger(__name__)

STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)
CARD_SESSION = "card"
CHOICE_CALLBACK_RE = (
    r"^(v|m|a|q|b|k|ly|id|sd|r|rf|pl|ps|pt|pa|pg|pf|pk|s|ch|ct|cd|cs|tr|tl|ts|tx|lw|mo|ds|tn|ln|fl|fi|al|sa|mk):"
)


def _streamable(url: str) -> bool:
    """A stream link is only useful (and only shown) when the site doesn't tie it to the bot's server:
    those links carry the server's address and fail anywhere else."""
    from urllib.parse import parse_qs, urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if host.endswith("googlevideo.com"):
        return False
    q = {k.lower() for k in parse_qs(parts.query)}
    return not ({"ip", "ipbits", "client_ip", "clientip", "ip_address"} & q) and "/ip/" not in parts.path


DELIVERED_ACTIONS = frozenset(
    {
        "a",
        "q",
        "b",
        "v",
        "m",
        "k",
        "ly",
        "id",
        "ch",
        "ct",
        "cd",
        "cs",
        "tr",
        "tl",
        "tx",
        "mo",
        "ds",
        "tn",
        "ln",
        "fl",
        "fi",
        "al",
        "sa",
        "mk",
    }
)  # buttons that sit under a delivered file
# the reply to the "Clip" button: "1:30-2:45", "90 - 120", "1:30 to 2:45"
CUT_RANGE_RE = re.compile(r"^\s*\d[\d:.]*\s*(?:-|–|—|to)\s*\d[\d:.]*\s*$", re.IGNORECASE)


# --------------------------------------------------------------------------- pure helpers


def bucket_of(res: int | None) -> int | None:
    """Standard label for a resolution (short side). 5% slack, so a 716px or 1076px encode is 720p / 1080p."""
    if not res:
        return None
    return next((s for s in STANDARD_HEIGHTS if res >= s * 0.95), None)


def quality_buckets(heights: list[int], limit: int = 6) -> list[tuple[int, int]]:
    """Available resolutions -> [(standard_label, source_resolution)], descending, one per label, max `limit`.

    The button for a label requests its source resolution exactly (`res:<source>`), so e.g. "1080p" on a
    1212x2156 reel really gets that file instead of the next smaller one."""
    seen: dict[int, int] = {}
    for h in sorted({int(x) for x in heights if x}, reverse=True):
        bucket = bucket_of(h)
        if bucket and bucket not in seen:
            seen[bucket] = h
    return list(seen.items())[:limit]


def delivered_res(heights: list[int], current: int | None) -> int | None:
    """Resolution yt-dlp picked for a `v<current>` download: the largest one <= current (0 = best)."""
    hs = [int(h) for h in heights if h]
    if current is None or not hs:
        return None
    if current == 0:
        return max(hs)
    below = [h for h in hs if h <= current]
    return max(below) if below else min(hs)


def is_locked(user: UserCtx, height: int) -> bool:
    cap = user.plan.max_height
    if cap >= UNLIMITED_HEIGHT:
        return False
    return height == 0 or height > cap


# --------------------------------------------------------------------------- core entry


class DownloadFlow:
    """Glue between Telegram handlers and the Pipeline (kept as a class so tests can drive it directly)."""

    def __init__(self, ctx: Ctx, pipe: Pipeline | None = None) -> None:
        self.ctx = ctx
        self.pipe = pipe or Pipeline(ctx)
        self.lyrics = lyrics.Client()
        from .handlers_media import UploadFlow

        self.uploads = UploadFlow(self)
        from .features import Features

        self.features = Features(self)
        from .live import LiveWaits

        self.live = LiveWaits(self)
        from .navigation import Navigation
        from .translations import Translations

        self.nav = Navigation(self)
        self.translations = Translations(self)
        self.scheduled = ScheduledDownloads(self.pipe, ctx)
        self._taps: set[tuple] = set()  # button presses still being fetched (a double tap sends once)

    # ---- URL processing ------------------------------------------------------------------
    async def process_url(
        self,
        user: UserCtx,
        chat_id: int,
        url: str,
        reply_to: int | None = None,
        *,
        extra_args: str = "",
        section: str = "",
        tags: list[str] | None = None,
    ) -> None:
        """`tags`: the #tags written next to this link (None when the link did not come from a message)."""
        ctx = self.ctx
        if access_lost(ctx, user):  # private bot: only the owner and granted users (the gate stops the rest)
            return
        if reply_to and not ctx.draining:
            try:
                await asyncio.wait_for(ctx.client.send_reaction(chat_id, reply_to, "👀", big=True), 2)
            except Exception:
                pass  # Optional reaction must never delay/fail a request or retry FloodWait.
        norm = normalize_url(url)
        try:
            youtubemusic.reject_drm(norm)
            if youtubemusic.is_music_url(norm):
                youtubemusic.normalize(norm)  # validate before any network work
        except UserFacingError as exc:
            await ctx.send_error(chat_id, exc.code, reply_to=reply_to)
            return
        if not section and not extra_args and spotify.is_spotify_url(norm):
            await self.spotify_link(user, chat_id, norm, reply_to)
            return
        extra_opts: dict | None = None
        digest = ""
        if extra_args:
            if not user.plan.extra_args:
                return
            try:
                extra_opts, normalized = parse_user_args(extra_args, user.plan.is_admin)
            except UserFacingError as exc:
                await ctx.send_error(chat_id, exc.code, reply_to=reply_to)
                return
            digest = extra_digest(normalized)
        default = ""
        music = youtubemusic.is_music_url(norm)
        defaults = getattr(user.settings, "site_defaults", {})
        if defaults and user.settings.advanced and not section and not extra_args:
            base = await self.pipe.resolve_base(norm) if not music else ""
            default = defaults.get(site_key(norm, base or ""), "")
            if access_lost(ctx, user):
                return
        kind = default if default in ("audio", "video") else ("audio" if music else "video")
        try:
            choice = self.pipe.make_choice(user, kind=kind, section=section, extra=digest)
        except ValueError:
            await ctx.send_error(chat_id, "bad_args", reply_to=reply_to)
            return
        if default == "ask" or (
            not default and user.settings.mode == "ask" and not section and not extra_args and not music
        ):
            await self.ask_card(user, chat_id, norm, reply_to, tags=tags)
            return
        await self.pipe.request(Req(user, chat_id, norm, choice, reply_to, None, extra_opts, tags=tags))

    async def handle_text_urls(self, user: UserCtx, chat_id: int, text: str, reply_to: int | None) -> None:
        from ..tags import split_tags

        text, tags = split_tags(text)
        from ..bulk import links_from_text

        urls = links_from_text(text, limit=max(MAX_URLS_PER_MESSAGE, int(getattr(self.ctx.cfg, "bulk_max_links", 20))))
        for url in urls:
            self.ctx.set_tags(user.id, normalize_url(url), tags)
        extra_args = ""
        if len(urls) == 1:
            rest = strip_urls(text)
            if rest.startswith("-"):
                extra_args = rest
        for url in urls:
            await self.process_url(user, chat_id, url, reply_to, extra_args=extra_args, tags=list(tags))

    async def cut_reply(
        self, user: UserCtx, chat_id: int, cut: tuple[str, str, int], text: str, reply_to: int | None
    ) -> None:
        """The time range sent after tapping "Clip" under a delivered file: cut that link."""
        ctx = self.ctx
        if ctx.get_cut_wait(user.id) != cut:
            return
        if cut[0].startswith("upload:"):
            await self.uploads.cut_reply(user, chat_id, cut, text, reply_to)
            return
        url, kind, _prompt_id = cut
        rng = re.sub(r"\s*(?:–|—|to)\s*", "-", text.strip(), flags=re.IGNORECASE)
        try:
            _url, section = parse_cut(f"{url} {rng}")
            choice = self.pipe.make_choice(user, kind=kind, section=section)
        except ValueError:
            await ctx.send(chat_id, _(texts.CUT_BAD_RANGE), None, reply_to)  # still waiting: they can retype it
            return
        ctx.clear_cut_wait(user.id)
        await self.pipe.request(Req(user, chat_id, url, choice, reply_to))

    # ---- Spotify ------------------------------------------------------------------------------
    async def spotify_link(self, user: UserCtx, chat_id: int, url: str, reply_to: int | None) -> None:
        """Spotify track -> the song (found on YouTube, tagged with Spotify's title/artist).
        Album / playlist -> the usual playlist card; its songs are matched one by one while downloading."""
        ctx, pipe = self.ctx, self.pipe
        if ctx.draining:
            await ctx.send_error(chat_id, "restarting", reply_to=reply_to)
            return
        status = await ctx.send(chat_id, _("🎧 Reading the music link…"), None, reply_to)
        status_id = getattr(status, "id", None)
        try:
            async with chat_action(ctx.client, chat_id, enums.ChatAction.TYPING):
                coll = await ctx.run_extraction(lambda: asyncio.to_thread(spotify.fetch, url), 40)
                if coll.kind != "track":
                    await ctx.delete(chat_id, status_id)
                    info = pipe.spotify_info(url, coll)
                    await pipe.show_playlist_card(
                        Req(user, chat_id, url, pipe.make_choice(user, kind="audio"), reply_to, info), info
                    )
                    return
                track = coll.tracks[0]
                if status_id:
                    await ctx.edit(chat_id, status_id, _f("🔎 Finding <b>{track}</b>…", track=texts.esc(track.label)))
                yt = await pipe.spotify_match(track)
            if not yt:
                await ctx.send_error(
                    chat_id,
                    "not_found",
                    reply_to=reply_to,
                    edit_msg_id=status_id,
                    text=_f("🔍 I couldn't find a reliable match for <b>{track}</b>.", track=texts.esc(track.label)),
                )
                return
            await ctx.delete(chat_id, status_id)
            await pipe.request(
                Req(user, chat_id, yt, pipe.spotify_choice(user, track), reply_to, meta=spotify_meta(track))
            )
        except asyncio.CancelledError:
            raise
        except BLOCKED_ERRORS:
            return
        except Exception as exc:  # noqa: BLE001
            code = ctx.error_code(exc, f"spotify {url}")
            await ctx.send_error(chat_id, code, reply_to=reply_to, edit_msg_id=status_id)

    # ---- ask mode card ---------------------------------------------------------------------
    async def quality_options(
        self,
        user: UserCtx,
        info: MediaInfo,
        current: int | None = None,
    ) -> tuple[list[kb.QualityOption], dict[str, bool]]:
        ctx, pipe = self.ctx, self.pipe
        buckets = quality_buckets(info.heights) if info.has_video else []
        if info.has_video and not buckets:
            buckets = [(0, 0)]
        cur = bucket_of(delivered_res(info.heights, current))
        choices = [
            (b, src, pipe.key_for(info.base_key, pipe.make_choice(user, height=src or b))[0]) for b, src in buckets
        ]
        audio_keys = {
            f: pipe.key_for(info.base_key, pipe.make_choice(user, kind="audio", audio_fmt=f))[0] for f in ("m4a", "mp3")
        }
        found = await asyncio.gather(
            *(ctx.db.cache_get(k) for _, _, k in choices), *(ctx.db.cache_get(k) for k in audio_keys.values())
        )
        options = [
            kb.QualityOption(
                src or b,
                cached=bool(found[i]),
                locked=is_locked(user, b),
                size=info.size_estimates.get(src) if src else None,
                current=(b == cur and b != 0),
                label=b,
            )
            for i, (b, src, _) in enumerate(choices)
        ]
        audio_cached = {f: bool(found[len(choices) + j]) for j, f in enumerate(audio_keys)}
        return options, audio_cached

    async def ask_card(
        self, user: UserCtx, chat_id: int, url: str, reply_to: int | None, *, tags: list[str] | None = None
    ) -> None:
        ctx, pipe = self.ctx, self.pipe
        req = Req(user, chat_id, url, pipe.make_choice(user), reply_to)
        if access_lost(ctx, user):
            await ctx.send(chat_id, texts.no_access(), None, reply_to)
            return
        if await pipe.serve_cached_album(req) is not None:
            return
        if access_lost(ctx, user):  # /revoke landed while waiting for the quota lock
            await ctx.send(chat_id, texts.no_access(), None, reply_to)
            return
        if ctx.draining:
            await ctx.send_error(chat_id, "restarting", reply_to=reply_to)
            return
        status = await ctx.send(chat_id, texts.status_looking_up(), None, reply_to)
        status_id = getattr(status, "id", None)
        try:
            try:
                info = await ctx.run_extraction(lambda: ctx.downloader.extract(url), EXTRACT_TIMEOUT)
            except UserFacingError as exc:
                if not photos.worth_trying(exc.code, url):
                    raise
                # no video: maybe a photo post. Nothing to choose there, so just send it.
                await ctx.delete(chat_id, status_id)
                await pipe.request(Req(user, chat_id, url, pipe.make_choice(user), reply_to, tags=tags))
                return
            if info.is_live:
                await pipe.offer_live(req, info)
                await ctx.delete(chat_id, status_id)
                return
            if await pipe.resolve_base(url) is None:
                await ctx.db.alias_put(url, info.base_key)
            req = Req(user, chat_id, url, pipe.make_choice(user), reply_to, info)
            if info.is_playlist:
                await ctx.delete(chat_id, status_id)
                await pipe.show_playlist_card(req, info)
                return
            options, audio_cached = await self.quality_options(user, info)
            sid = ctx.sessions.put(Session(user.id, url, info, extra=CARD_SESSION, tags=tags))
            markup = kb.quality_kb(
                sid,
                options,
                audio_cached=audio_cached,
                tonight=self.scheduled.available(user, info),
                **pipe.features_for(info),
                **self.grid_extras(info, ""),
            )
            await self._send_card(chat_id, info, markup, reply_to)
            await ctx.delete(chat_id, status_id)
        except asyncio.CancelledError:
            raise
        except BLOCKED_ERRORS:
            return
        except Exception as exc:  # noqa: BLE001
            code = ctx.error_code(exc, f"ask_card {url}")
            await ctx.send_error(chat_id, code, reply_to=reply_to, edit_msg_id=status_id)

    async def _send_card(self, chat_id: int, info: MediaInfo, markup: Any, reply_to: int | None) -> None:
        ctx = self.ctx
        card = texts.video_card(info.title, info.uploader, info.duration)
        if info.thumbnail:
            try:
                await with_flood_retry(
                    lambda: ctx.client.send_photo(
                        chat_id,
                        info.thumbnail,
                        caption=card,
                        reply_markup=markup,
                        reply_parameters=ReplyParameters(message_id=reply_to) if reply_to else None,
                    )
                )
                return
            except BLOCKED_ERRORS:
                raise
            except Exception:  # noqa: BLE001 - thumbnail could not be fetched/sent: fall back to text
                log.info("card thumbnail failed, falling back to text", exc_info=True)
        await ctx.send(chat_id, card, markup, reply_to)

    # ---- search --------------------------------------------------------------------------------
    async def search(self, user: UserCtx, chat_id: int, query: str, reply_to: int | None) -> None:
        ctx = self.ctx
        if access_lost(ctx, user):
            return
        if ctx.draining:
            await ctx.send_error(chat_id, "restarting", reply_to=reply_to)
            return
        status = await ctx.send(chat_id, _("🔎 Searching…"), None, reply_to)
        sid_msg = getattr(status, "id", None)
        try:
            results = await ctx.run_extraction(lambda: ctx.downloader.search(query, 8), 60)
        except Exception as exc:  # noqa: BLE001
            code = ctx.error_code(exc, "search")
            text = _(texts.SEARCH_FAILED) if code in ("generic", "timeout") else None
            await ctx.send_error(chat_id, code, reply_to=reply_to, edit_msg_id=sid_msg, text=text)
            return
        if not results:
            await ctx.send_error(
                chat_id, "not_found", reply_to=reply_to, edit_msg_id=sid_msg, text=_(texts.SEARCH_EMPTY)
            )
            return
        results = results[:8]
        sid = ctx.sessions.put(Session(user.id, "", None, results))
        text, markup = texts.search_header(query), kb.search_kb(sid, results)
        if not (sid_msg and await ctx.edit(chat_id, sid_msg, text, markup)):
            await ctx.send(chat_id, text, markup, reply_to)

    # ---- callbacks --------------------------------------------------------------------------------
    def get_session(self, sid: str, user_id: int) -> Session | None:
        sess = self.ctx.sessions.get(sid)
        if isinstance(sess, Session) and sess.user_id == user_id:
            return sess
        return None

    async def revive_session(self, sid: str, user: UserCtx, msg_id: int) -> Session | None:
        """Buttons under a delivered file outlive the in-memory session (1 h, lost on restart). Rebuild it from
        the user's own history row for that message, under the same id, so 🎵 Audio / 🎚 Quality keep working."""
        if not sid or len(sid) > 16:
            return None
        row = await self.ctx.db.history_by_msg(user.id, msg_id)
        if row is None or not row.get("url"):
            return None
        current = None
        kind = "audio" if row.get("kind") == "audio" else "video"
        token = (row.get("key") or "").partition("|")[2]
        try:
            choice = Choice.parse(token) if token else None
            if choice is not None and choice.kind == "video":
                current = choice.height
        except ValueError:
            pass
        cached = await self.ctx.db.cache_get(row.get("key") or "")
        music = cached[0].get("lyrics_meta") if cached else None
        sess = Session(user.id, row["url"], None, current=current, kind=kind, music=music)
        self.ctx.sessions.put(sess, sid=sid)
        log.info("revived delivered-buttons session")
        return sess

    async def show_lyrics(self, user: UserCtx, sess: Session, msg: Any) -> None:
        if sess.user_id != user.id or msg.chat.id != user.id:
            return
        async with self.pipe.quota_guard(user):
            if access_lost(self.ctx, user):
                return
            if await self.pipe.quota_blocked(user, cached=False):
                await self.ctx.send_error(msg.chat.id, "quota", reply_to=msg.id)
                return
            await self._show_lyrics(user, sess, msg)

    async def _show_lyrics(self, user: UserCtx, sess: Session, msg: Any) -> None:
        ctx = self.ctx
        if access_lost(ctx, user):
            return
        if ctx.draining:
            await ctx.send_error(msg.chat.id, "restarting", reply_to=msg.id)
            return
        # Telegram's audio metadata is also useful for old history/cache entries.
        meta = sess.music or {}
        audio = getattr(msg, "audio", None)
        if not meta and audio:
            meta = {"title": audio.title, "artist": audio.performer, "duration": audio.duration}
        if not meta.get("title") or not meta.get("artist"):
            await ctx.send(msg.chat.id, _("📝 I couldn't find reliable lyrics for this song."), None, msg.id)
            return
        async with self.pipe.user_job(user, msg.chat.id, msg.id, quota=False, locked=True) as job:
            if job is None:
                return
            try:
                async with ctx.track_activity():
                    found = await self.lyrics.lookup(
                        meta["title"], meta["artist"], meta.get("duration"), meta.get("album")
                    )
                    if access_lost(ctx, user):
                        return
                    if not found:
                        await ctx.send(
                            msg.chat.id, _("📝 I couldn't find reliable lyrics for this song."), None, msg.id
                        )
                        return
                    # Check again after waiting for a queued lookup.
                    if job.cancel.is_set():
                        return
                    if ctx.draining:
                        await ctx.send_error(msg.chat.id, "restarting", reply_to=msg.id)
                        return
                    body = f"{meta['artist']} - {meta['title']}\nLRCLIB\n\n{found}"
                    from .translations import card_kb

                    text_sid, card = self.translations.remember(user, body)
                    markup = card_kb(text_sid)
                    if len(lyrics.split_text(body)) > 1:
                        file = io.BytesIO(body.encode("utf-8"))
                        file.name = "lyrics.txt"
                        sent = await with_flood_retry(
                            lambda: ctx.client.send_document(
                                msg.chat.id,
                                file,
                                reply_markup=markup,
                                reply_parameters=ReplyParameters(message_id=msg.id),
                            )
                        )
                        card.message_id, card.document = sent.id, True
                    else:
                        chunks = lyrics.split_text(body)
                        for i, part in enumerate(chunks):
                            if job.cancel.is_set() or access_lost(ctx, user):
                                return
                            sent = await with_flood_retry(
                                lambda part=part: ctx.client.send_message(
                                    msg.chat.id,
                                    part,
                                    parse_mode=enums.ParseMode.DISABLED,
                                    reply_markup=markup if i == len(chunks) - 1 else None,
                                    reply_parameters=ReplyParameters(message_id=msg.id),
                                )
                            )
                            card.message_id = sent.id
                    await self.pipe.consume(user, cached=False)
            except lyrics.Unavailable:
                await ctx.send(
                    msg.chat.id, _("📝 Lyrics are unavailable right now. Please try again later."), None, msg.id
                )
            except BLOCKED_ERRORS:
                return
            except Exception:
                log.warning("lyrics lookup/delivery failed", exc_info=True)
                await ctx.send(
                    msg.chat.id, _("📝 Lyrics are unavailable right now. Please try again later."), None, msg.id
                )

    async def default_site(self, user: UserCtx, sess: Session) -> str:
        if not user.settings.advanced or not sess.url or sess.extra == CARD_SESSION:
            return ""
        extractor = sess.info.extractor if sess.info is not None else await self.pipe.resolve_base(sess.url)
        return site_key(sess.url, extractor or "") if not access_lost(self.ctx, user) else ""

    async def start_choice(
        self,
        user: UserCtx,
        sess: Session,
        msg: Any,
        *,
        kind: str,
        height: int | None = None,
        audio_fmt: str | None = None,
        mkv: bool = False,
    ) -> None:
        """Start a download from a card / delivered-media button press."""
        ctx = self.ctx
        chat_id = msg.chat.id
        is_card = sess.extra == CARD_SESSION
        reply_to = None if is_card else msg.id
        if is_card:
            await ctx.delete(chat_id, msg.id)
        choice = self.card_choice(user, sess, kind=kind, height=height, audio_fmt=audio_fmt, mkv=mkv)
        tap = (user.id, chat_id, msg.id, choice.token())
        if tap in self._taps:  # the same button again while the first press is still running
            return
        self._taps.add(tap)
        try:
            await self.pipe.request(Req(user, chat_id, sess.url, choice, reply_to, sess.info, tags=sess.tags))
        finally:
            self._taps.discard(tap)

    def card_choice(self, user, sess, *, kind, height=None, audio_fmt=None, mkv=False):
        choice = self.pipe.make_choice(user, kind=kind, height=height, audio_fmt=audio_fmt)
        if sess.alang:  # the audio track chosen in the quality grid
            choice = dataclasses.replace(choice, alang=sess.alang)
        if mkv and choice.kind == "video":
            choice = dataclasses.replace(choice, mkv=True, alang="", as_document=True)  # MKV plays as a file
        return choice

    async def tonight_callback(self, q, user, sid, sess, msg, args):
        if not self.scheduled.available(user, sess.info) or access_lost(self.ctx, user):
            await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
            return
        if not args:
            await q.answer()
            options, _audio_cached = await self.quality_options(user, sess.info)
            if access_lost(self.ctx, user):
                return
            pick = ScheduledPick(msg.chat.id, None if sess.extra == CARD_SESSION else msg.id)
            pick_sid = self.ctx.sessions.put(dataclasses.replace(sess, extra=pick))
            start, end = self.scheduled.hours
            await self.ctx.send(
                msg.chat.id,
                _f(
                    "🌙 Choose what to download between {start} and {end} (server time).",
                    start=f"{start:02}:00",
                    end=f"{end:02}:00",
                ),
                kb.tonight_kb(pick_sid, options, mkv=bool(self.grid_extras(sess.info, sess.alang)["audio_langs"])),
                msg.id,
            )
            return
        pick = sess.extra
        if not isinstance(pick, ScheduledPick) or msg.chat.id != pick.chat_id:
            await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
            return
        self.ctx.sessions.drop(sid)  # one choice per picker: a double tap must not queue (and charge) it twice
        if len(args) == 2 and args[0] == "v" and args[1].isdigit():
            choice = self.card_choice(user, sess, kind="video", height=int(args[1]))
        elif len(args) == 2 and args[0] == "a" and args[1] in kb.AUDIO_FORMATS:
            choice = self.card_choice(user, sess, kind="audio", audio_fmt=args[1])
        elif args == ["mk"]:
            choice = self.card_choice(user, sess, kind="video", height=0, mkv=True)
        else:
            await q.answer()
            return
        req = Req(user, pick.chat_id, sess.url, choice, pick.reply_to, tags=sess.tags)
        if await self.scheduled.enqueue(req, pick=sid):
            await q.answer(_("🌙 Queued for quiet hours. See /status to cancel."), show_alert=True)
            await self.ctx.delete(msg.chat.id, msg.id)
        else:
            await q.answer(_("Your quiet-hours queue is full."), show_alert=True)

    @staticmethod
    def grid_extras(info: Any, alang: str) -> dict:
        """The audio-track row of the quality grid: only when the video has more than one language."""
        from .. import formats

        langs = formats.audio_languages(info.raw) if info is not None and getattr(info, "raw", None) else []
        return {"audio_langs": langs, "alang": alang}

    FORMATS_PAGE = 8

    async def _ensure_info(self, sess: Session) -> None:
        if sess.info is None:
            sess.info = await self.ctx.run_extraction(lambda: self.ctx.downloader.extract(sess.url), EXTRACT_TIMEOUT)

    async def extras_callback(
        self, q: Any, user: UserCtx, sid: str, sess: Session, msg: Any, action: str, args: list[str]
    ) -> None:
        """🔗 Stream link, 📋 All formats (and picking one), 🗣 audio track, 🎞 all tracks in one MKV."""
        from .. import formats

        ctx = self.ctx
        try:
            await self._ensure_info(sess)
        except Exception as exc:  # noqa: BLE001
            await q.answer(texts.error_text(ctx.error_code(exc, "extras")), show_alert=True)
            return
        info = sess.info
        if info is None or info.is_playlist:
            await q.answer(texts.error_text("unsupported"), show_alert=True)
            return
        raw = info.raw or {}
        if action == "ln":
            await q.answer()
            eff = user.settings.effective_quality(user.plan)
            links = [link for link in formats.direct_links(raw, eff) if _streamable(link["url"])]
            if not links:
                await ctx.send(
                    msg.chat.id,
                    _(
                        "🔗 This site locks its links to the bot's own server, so they "
                        "can't be played anywhere else. Download the file instead."
                    ),
                    None,
                    msg.id,
                )
                return
            buttons = [
                [
                    kb.Btn(
                        {
                            "video+audio": _("▶️ Open video"),
                            "video": _("🎬 Open video (no sound)"),
                            "audio": _("🔊 Open audio"),
                        }.get(link["kind"], _("▶️ Open")),
                        url=link["url"],
                    )
                ]
                for link in links
            ]
            text = _(
                "🔗 <b>Stream link</b>\nOpen it in VLC, mpv or your browser: long-press the button and copy "
                "the link. It stops working after a few hours."
            )
            await ctx.send(msg.chat.id, text, kb.Markup(buttons), msg.id)
        elif action == "fl":
            rows = formats.format_table(raw, limit=64)
            if not rows:
                await q.answer(_("No formats to show."), show_alert=True)
                return
            await q.answer()
            page = int(args[0]) if args and args[0].isdigit() else 0
            pages = max(1, -(-len(rows) // self.FORMATS_PAGE))
            page = max(0, min(page, pages - 1))
            chunk = rows[page * self.FORMATS_PAGE : (page + 1) * self.FORMATS_PAGE]
            buttons = []
            for i, r in enumerate(chunk, page * self.FORMATS_PAGE):
                label = " · ".join(
                    x
                    for x in (
                        r["res"] or r["kind"],
                        r["codec"],
                        r["ext"],
                        fmt_size(r["size"]) if r.get("size") else "",
                        r.get("lang") or "",
                    )
                    if x
                )
                if r["kind"] == "audio":
                    label = "🔊 " + label
                buttons.append([kb.Btn(label[:60], callback_data=f"fi:{sid}:{i}")])
            nav = kb.formats_kb(sid, page, pages).inline_keyboard
            await ctx.client.edit_message_reply_markup(msg.chat.id, msg.id, reply_markup=kb.Markup(buttons + list(nav)))
        elif action == "fi":
            rows = formats.format_table(raw, limit=64)
            i = int(args[0]) if args and args[0].isdigit() else -1
            if not 0 <= i < len(rows):
                await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                return
            await q.answer(_("⏳ Getting that format…"))
            fid = rows[i]["id"]
            kind = "audio" if rows[i]["kind"] == "audio" else "video"
            spec = f"-f {fid}+ba/{fid}" if rows[i]["kind"] == "video" else f"-f {fid}"
            from ..downloader import extra_digest, parse_user_args

            try:
                opts, norm = parse_user_args(spec, user.id in ctx.cfg.admin_ids)
            except Exception:  # noqa: BLE001
                await ctx.send_error(msg.chat.id, "bad_args", reply_to=msg.id)
                return
            choice = self.pipe.make_choice(user, kind=kind, extra=extra_digest(norm))
            ctx.spawn(self.pipe.request(Req(user, msg.chat.id, sess.url, choice, msg.id, info, opts)), "format-pick")
        elif action == "al":
            langs = formats.audio_languages(raw)
            if not langs:
                await q.answer(_("This video has only one audio track."), show_alert=True)
                return
            await q.answer()
            await ctx.client.edit_message_reply_markup(
                msg.chat.id, msg.id, reply_markup=kb.audio_lang_kb(sid, langs, sess.alang)
            )
        elif action == "sa":
            langs = formats.audio_languages(raw)
            i = int(args[0]) if args and args[0].isdigit() else -1
            if not 0 <= i < len(langs):
                await q.answer()
                return
            sess.alang = "" if langs[i].get("original") else langs[i]["code"]
            await q.answer(_f("🗣 Audio: {name}", name=langs[i]["name"]))
            await self.show_quality_grid(user, sid, sess, msg)
        elif action == "mk":
            await q.answer(_("⏳ Getting every audio track and subtitle…"))
            ctx.spawn(self.start_choice(user, sess, msg, kind="video", mkv=True), "choice-mkv")

    def is_current(self, sess: Session, height: int) -> bool:
        """True when `height` is the quality of the file the grid hangs on (re-sending it would look like a no-op)."""
        if sess.current is None or sess.info is None:
            return False
        if not quality_buckets(sess.info.heights):
            return height == 0
        return bucket_of(height) == bucket_of(delivered_res(sess.info.heights, sess.current))

    async def show_quality_grid(self, user: UserCtx, sid: str, sess: Session, msg: Any) -> tuple[str | None, str]:
        """Replace the delivered message's buttons with a quality grid. Returns (error code or None, toast note)."""
        ctx = self.ctx
        if sess.info is None:
            try:
                sess.info = await ctx.run_extraction(lambda: ctx.downloader.extract(sess.url), EXTRACT_TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                return ctx.error_code(exc, "quality grid"), ""
        if sess.info.is_playlist:
            return "unsupported", ""
        options, audio_cached = await self.quality_options(user, sess.info, sess.current)
        note = ""
        if len(options) <= 1 and sess.info.has_video:
            only = kb.height_label(options[0].label) if options and options[0].label else ""
            note = (
                _f("This video only comes in {quality}.", quality=only)
                if only
                else _("This video only comes in one quality.")
            )
        log.info("quality grid: %d option(s)", len(options))
        markup = kb.quality_kb(
            sid,
            options,
            audio_cached=audio_cached,
            back=True,
            tonight=self.scheduled.available(user, sess.info),
            **self.pipe.features_for(sess.info),
            **self.grid_extras(sess.info, sess.alang),
        )
        try:
            await ctx.client.edit_message_reply_markup(msg.chat.id, msg.id, reply_markup=markup)
        except tg_errors.MessageNotModified:
            pass
        except BLOCKED_ERRORS:
            raise
        except Exception:  # noqa: BLE001 - the media message can't take new buttons: show the grid separately
            log.warning("quality grid: editing buttons of msg %s failed, sending a new message", msg.id, exc_info=True)
            await ctx.send(
                msg.chat.id,
                _("🎚 Choose a quality:"),
                kb.quality_kb(
                    sid,
                    options,
                    audio_cached=audio_cached,
                    back=False,
                    tonight=self.scheduled.available(user, sess.info),
                    **self.pipe.features_for(sess.info),
                    **self.grid_extras(sess.info, sess.alang),
                ),
                msg.id,
            )
        return None, note


# --------------------------------------------------------------------------- registration


def register_download_handlers(app: Client, ctx: Ctx, flow: DownloadFlow | None = None) -> DownloadFlow:
    flow = flow or DownloadFlow(ctx)

    @app.on_message(filters.private & filters.command("cut"))
    async def cut_cmd(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        try:
            url, section = parse_cut(" ".join(m.command[1:]))
        except ValueError:
            await ctx.send(m.chat.id, _(texts.CUT_USAGE), None, m.id)
            return
        ctx.spawn(flow.process_url(user, m.chat.id, url, m.id, section=section), "cut")

    @app.on_message(filters.private & filters.text & ~filters.regex(r"^\s*/"))
    async def on_text(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None:
            return
        text = m.text or ""
        subs = getattr(ctx, "subs", None)
        if subs and getattr(user.settings, "advanced", False) and await subs.target_reply(user, m):
            return
        if await flow.navigation_text(user, m):
            return
        if await flow.nav.text(user, m):
            return
        cut = ctx.get_cut_wait(user.id)
        replied = m.reply_to_message_id
        if cut is not None and (replied == cut[2] or (not replied and CUT_RANGE_RE.fullmatch(text))):
            ctx.spawn(flow.cut_reply(user, m.chat.id, cut, text, m.id), "cut-reply")
            return
        if extract_urls(text):
            ctx.spawn(flow.handle_text_urls(user, m.chat.id, text, m.id), "urls")
        elif 2 <= len(text.strip()) <= 200:
            ctx.spawn(flow.search(user, m.chat.id, text.strip(), m.id), "search")

    @app.on_callback_query(filters.regex(r"^c:"))
    async def cancel_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None:
            return
        ok = ctx.user_jobs.cancel(q.data[2:], user.id)
        await q.answer(_(texts.CANCELLING) if ok else _(texts.NO_ACTIVE_JOBS))

    @app.on_callback_query(filters.regex(CHOICE_CALLBACK_RE))
    async def choice_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None:
            return
        parts = (q.data or "").split(":")
        action, sid = parts[0], parts[1] if len(parts) > 1 else ""
        sess = flow.get_session(sid, user.id)
        if sess is None and q.message is not None and action in DELIVERED_ACTIONS:
            sess = await flow.revive_session(sid, user, q.message.id)
        if sess is None or q.message is None:
            await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
            return
        msg = q.message
        try:
            if action in ("ch", "ct", "cd", "cs", "tr", "tl", "ts", "tx"):
                await q.answer()
                ctx.spawn(flow.features.callback(user, sid, sess, msg, action, parts[2:]), "features")
            elif action == "lw":
                await q.answer()
                await flow.live.subscribe(user, sess, msg)
            elif action == "id":
                await q.answer()
                ctx.spawn(flow.uploads.identify_delivered(user, sess, msg), "identify-delivered")
            elif action == "sd":
                await q.answer()
                ctx.spawn(flow.uploads.download_song(user, sess, msg), "recognized-song")
            elif action == "ly":
                await q.answer()
                ctx.spawn(flow.show_lyrics(user, sess, msg), "lyrics")
            elif action == "v":
                height = int(parts[2])
                if flow.is_current(sess, height):
                    await q.answer(_("✓ You already have this quality."))
                    return
                await q.answer(_f("⏳ Getting {quality}…", quality=kb.height_label(bucket_of(height) or height)))
                ctx.spawn(flow.start_choice(user, sess, msg, kind="video", height=height), "choice")
            elif action == "m":
                await q.answer()
                ctx.spawn(flow.start_choice(user, sess, msg, kind="audio", audio_fmt=parts[2]), "choice")
            elif action == "a":
                await q.answer()
                ctx.spawn(flow.start_choice(user, sess, msg, kind="audio"), "choice")
            elif action == "q":
                answered = sess.info is None
                if answered:  # extraction can take a few seconds: acknowledge the tap right away
                    await q.answer(_("⏳ Checking available qualities…"))
                try:
                    code, note = await flow.show_quality_grid(user, sid, sess, msg)
                except Exception:
                    if not answered:  # never leave the button spinning with no feedback
                        await q.answer(texts.error_text("generic"), show_alert=True)
                    raise
                if code:
                    if not answered:
                        await q.answer()
                    await ctx.send_error(msg.chat.id, code, reply_to=msg.id)
                elif not answered:
                    await q.answer(note or _("🎚 Pick a quality below."))
                elif note:
                    await ctx.send(msg.chat.id, f"ℹ️ {note}", None, msg.id)
            elif action == "mo":  # ➕ More under a delivered file
                await q.answer()
                feats = flow.pipe.features_for(sess.info)
                await ctx.client.edit_message_reply_markup(
                    msg.chat.id,
                    msg.id,
                    reply_markup=kb.more_kb(
                        sid,
                        chapters=feats.get("chapters", False),
                        transcript=feats.get("transcript", False),
                        video=sess.kind != "audio",
                        site=await flow.default_site(user, sess),
                    ),
                )
            elif action == "tn":
                await flow.tonight_callback(q, user, sid, sess, msg, parts[2:])
            elif action == "ds":
                site = await flow.default_site(user, sess)
                if not site:
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                defaults = user.settings.site_defaults
                if len(parts) == 3 and parts[2] in SITE_CHOICES:
                    if site not in defaults and len(defaults) >= SITE_LIMIT:
                        await q.answer(_("Reset a site default in Settings first."), show_alert=True)
                        return
                    defaults[site] = parts[2]
                    await ctx.save_settings(user)
                    await q.answer(_("Site default saved."))
                else:
                    await q.answer()
                await ctx.client.edit_message_reply_markup(
                    msg.chat.id, msg.id, reply_markup=kb.site_choices_kb(sid, defaults.get(site, ""))
                )
            elif action in ("ln", "fl", "fi", "al", "sa", "mk"):
                await flow.extras_callback(q, user, sid, sess, msg, action, parts[2:])
            elif action == "b":
                await q.answer()
                await ctx.client.edit_message_reply_markup(
                    msg.chat.id,
                    msg.id,
                    reply_markup=kb.delivered_kb(sid, lyrics=bool(sess.music), **flow.pipe.features_for(sess.info)),
                )
            elif action == "k":  # cut a clip out of this file: ask for the time range
                await q.answer()
                pending = ctx.set_cut_wait(user.id, sess.url, sess.kind, 0)
                prompt = None
                try:
                    prompt = await ctx.send(msg.chat.id, _(texts.CUT_ASK), ForceReply(), msg.id)
                finally:
                    ctx.bind_cut_prompt(user.id, pending, getattr(prompt, "id", None))
            elif action == "r":  # "Try again" under an error message
                again = sess.extra
                if not isinstance(again, Req):
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                ctx.sessions.drop(sid)  # consume before yielding so concurrent taps only retry once
                await q.answer()
                await ctx.delete(msg.chat.id, msg.id)
                ctx.spawn(flow.pipe.request(dataclasses.replace(again, user=user, chat_id=msg.chat.id)), "retry")
            elif action == "rf":  # retry the tracks a playlist run skipped
                retry = sess.extra
                if not isinstance(retry, RetryFailed) or sess.info is None:
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                ctx.sessions.drop(sid)
                await q.answer()
                await ctx.delete(msg.chat.id, msg.id)
                req = Req(user, msg.chat.id, sess.url, retry.choice, None, sess.info)
                ctx.spawn(flow.pipe.run_playlist(req, sess.info, retry.indices), "playlist-retry")
            elif action in ("pl", "pg"):  # whole playlist / the picked tracks, as video or audio
                info = sess.info
                if info is None or not info.is_playlist:
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                kind = "audio" if parts[2] == "a" or is_audio_only(info) else "video"
                pick = sess.extra if isinstance(sess.extra, PlaylistPick) else PlaylistPick()
                indices = None
                if action == "pg":
                    if not pick.selected:
                        await q.answer(_("Select at least one track first."), show_alert=True)
                        return
                    indices = sorted(pick.selected)
                await q.answer()
                await ctx.delete(msg.chat.id, msg.id)
                req = Req(user, msg.chat.id, sess.url, flow.pipe.make_choice(user, kind=kind), None, info)
                ctx.spawn(flow.pipe.run_playlist(req, info, indices), "playlist")
            elif action in ("ps", "pt", "pa"):  # track picker
                info = sess.info
                if info is None or not info.is_playlist:
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                if not isinstance(sess.extra, PlaylistPick):
                    sess.extra = PlaylistPick()
                pick: PlaylistPick = sess.extra
                count = len(info.entries)
                if action == "ps":
                    pick.page = int(parts[2])
                elif action == "pt":
                    i = int(parts[2])
                    if not 0 <= i < count:
                        raise IndexError(i)
                    pick.selected ^= {i}
                    pick.page = i // kb.PICK_PAGE
                elif parts[2] == "all":
                    limit = flow.pipe.playlist_limit()
                    pick.selected = set(range(min(count, limit) if limit > 0 else count))
                else:
                    pick.selected = set()
                await q.answer()
                titles = [e.get("title") or "" for e in info.entries]
                await ctx.edit(
                    msg.chat.id,
                    msg.id,
                    texts.playlist_pick_text(info.title, count, len(pick.selected)),
                    kb.playlist_pick_kb(
                        sid,
                        titles,
                        pick.selected,
                        pick.page,
                        audio_only=is_audio_only(info),
                        limit=flow.pipe.playlist_limit(),
                    ),
                )
            elif action == "pf":  # follow this channel / playlist: ask how to deliver new uploads
                info = sess.info
                if info is None or not info.is_playlist:
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                await q.answer()
                await ctx.edit(
                    msg.chat.id, msg.id, texts.follow_ask(info.title), kb.follow_kind_kb(sid, is_audio_only(info))
                )
            elif action == "pk":
                info = sess.info
                if info is None or not info.is_playlist:
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                await q.answer()
                kind = "audio" if parts[2] == "a" or is_audio_only(info) else "video"
                text = await ctx.subs.follow(user, sess.url, info, kind)
                await ctx.edit(msg.chat.id, msg.id, text, kb.Markup([kb.menu_row()]))
            elif action == "s":
                results = sess.results or []
                idx = int(parts[2])
                if not 0 <= idx < len(results):
                    await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)
                    return
                await q.answer()
                await ctx.delete(msg.chat.id, msg.id)
                ctx.spawn(flow.process_url(user, msg.chat.id, results[idx]["url"], None), "search-pick")
        except tg_errors.MessageNotModified:
            pass
        except (ValueError, IndexError):
            await q.answer(_(texts.SESSION_EXPIRED), show_alert=True)

    from .archive_bulk import register_archive_bulk

    register_archive_bulk(app, ctx, flow)  # archives (📦 Unzip) and .txt link lists, before the toolbox
    from .handlers_media import register_media_handlers

    register_media_handlers(app, ctx, flow)
    return flow
