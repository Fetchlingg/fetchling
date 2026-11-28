"""The download pipeline: cache fast-path, quota, job lifecycle, inflight dedupe, upload, cache write, playlists.

Handlers build a `Req` and call `Pipeline.request()` / `Pipeline.run_playlist()`; everything the user sees
(status message, errors, delivered media) is produced here.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Any

from pyrogram import enums
from pyrogram import errors as tg_errors
from pyrogram.types import InputMediaPhoto, InputMediaVideo, ReplyParameters

from .. import photos, provider_stats, spotify
from ..downloader import Choice, MediaInfo, ProgressState
from ..errors import UserFacingError, is_age_gated
from ..tags import strip_tag_line
from . import keyboards as kb
from . import texts
from .ctx import UNLIMITED_HEIGHT, Ctx, UserCtx
from .ctx import access_lost as access_lost
from .follow_targets import TARGET_ERRORS, DestinationUnavailable
from .i18n import _, _f
from .jobs import PRIORITY_NONE, Job, ProgressReporter
from .pipeline_types import EXTRACT_TIMEOUT as EXTRACT_TIMEOUT
from .pipeline_types import Req as Req
from .pipeline_types import Run
from .pipeline_types import Session as Session
from .pipeline_types import spotify_meta as spotify_meta
from .playlists import SPOTIFY_EXTRACTOR, PlaylistMixin
from .playlists import PlaylistPick as PlaylistPick
from .playlists import RetryFailed as RetryFailed
from .playlists import is_audio_only as is_audio_only
from .quota import DailyQuota, quota_serialized
from .uploader import media_of, send_result
from .util import BLOCKED_ERRORS, chat_action, with_flood_retry

log = logging.getLogger(__name__)
BUSY_RETRY = 120  # seconds a Tonight download waits when all of the person's job slots are busy

DOWNLOAD_TIMEOUT = 2 * 3600.0
DIRECT_LIMIT = 20 * 1024 * 1024  # Telegram fetches links to non-photo files up to 20 MB
DIRECT_TIMEOUT = 25.0  # normally a few seconds; past this, upload it ourselves
DIRECT_SKIP_SECONDS = 45 * 60.0  # a site whose links Telegram keeps failing to fetch is not tried for a while
DIRECT_FAIL_WINDOW = 10 * 60.0  # ...but only after two failures within this many seconds
PHOTO_LIMIT = 10 * 1024 * 1024  # Telegram photos: bigger images go as files
ALBUM_SIZE = 10  # items per Telegram album

# Executable / script / installer file types granted users may NOT receive. The owner bypasses this
# (plan.allow_any_filetype). The bot only ever *delivers* files, never runs them.
UNSAFE_EXTS = frozenset(
    {
        ".exe",
        ".msi",
        ".bat",
        ".cmd",
        ".com",
        ".scr",
        ".pif",
        ".cpl",
        ".msc",
        ".hta",
        ".reg",
        ".lnk",
        ".ps1",
        ".psm1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".jar",
        ".apk",
        ".app",
        ".dmg",
        ".pkg",
        ".deb",
        ".rpm",
        ".appimage",
        ".run",
        ".bin",
        ".elf",
        ".dll",
        ".sys",
        ".so",
        ".o",
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".csh",
    }
)


def _blocked_media(media: list[dict]) -> bool:
    """A cached entry carries the delivered file's extension; True if any is a restricted type."""
    return any((m.get("ext") or "").lower() in UNSAFE_EXTS for m in media)


def _site(key: str | None) -> str:
    """Logs keep only the extractor ("youtube"), never the media id: logs reach /logs and must not say who got what."""
    return (key or "").split(":", 1)[0] or "?"


def _sub_langs_token(value: str) -> str:
    """Settings value -> Choice.slangs ("orig" becomes yt-dlp's original-language marker later)."""
    return value if value else ""


def _msg_id(message: Any) -> int:
    return int(getattr(message, "id", 0) or 0)


def action_for(choice: Choice) -> Any:
    """The chat action shown under the bot's name while a job runs ("sending a video…")."""
    if choice.as_document:
        return enums.ChatAction.UPLOAD_DOCUMENT
    return enums.ChatAction.UPLOAD_AUDIO if choice.kind == "audio" else enums.ChatAction.UPLOAD_VIDEO


class Pipeline(PlaylistMixin):
    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.quota = DailyQuota(ctx)
        self._direct_skip: dict[str, float] = {}  # extractor -> monotonic time until which direct send is off
        self._direct_fails: dict[str, list[float]] = {}

    @staticmethod
    def _log_timing(run: "Run", key: str, how: str) -> None:
        via = run.via if how == "sent" else how
        steps = " ".join(f"{k}={v:.1f}s" for k, v in run.steps.items())
        log.info("timing %s via=%s total=%.1fs %s", _site(key), via, time.monotonic() - run.t0, steps)

    async def offer_live(self, req, info):
        from .live import LiveWaits

        await LiveWaits(self).offer(req, info)

    def features_for(self, info, cached=None):
        flags = dict(getattr(info, "feature_flags", cached or {}))
        from ..speech import enabled

        if enabled(self.ctx.cfg):
            flags["transcript"] = True
        return flags

    # ------------------------------------------------------------------ choices / keys
    def make_choice(
        self,
        user: UserCtx,
        *,
        kind: str = "video",
        height: int | None = None,
        audio_fmt: str | None = None,
        section: str = "",
        extra: str = "",
    ) -> Choice:
        s, plan = user.settings, user.plan
        adv = bool(getattr(s, "advanced", False))  # the extra preferences only count in Advanced mode
        alang = (getattr(s, "audio_lang", "") or "") if adv else ""
        alang = "" if alang == "orig" else alang
        slangs = _sub_langs_token(getattr(s, "sub_langs", "") if adv else "")
        if kind == "audio":
            return Choice(
                kind="audio",
                audio_fmt=audio_fmt or s.audio,
                as_document=s.doc,
                sponsorblock=s.sb,
                section=section,
                extra=extra,
                alang=alang,
            )
        q = s.quality if height is None else height
        eff = q if plan.max_height >= UNLIMITED_HEIGHT else min(q or plan.max_height, plan.max_height)
        return Choice(
            kind="video",
            height=eff,
            as_document=s.doc,
            sponsorblock=s.sb,
            subs=s.subs,
            section=section,
            extra=extra,
            alang=alang,
            codec=(getattr(s, "codec", "") or "") if adv else "",
            slangs=slangs if s.subs else "",
        )

    @staticmethod
    def adapt_choice(choice: Choice, base: str) -> Choice:
        """SponsorBlock only exists for YouTube: don't fork the cache for other sites."""
        if choice.sponsorblock and not base.startswith("youtube"):
            return dataclasses.replace(choice, sponsorblock=False)
        return choice

    async def resolve_base(self, url: str) -> str | None:
        base = self.ctx.downloader.quick_id(url)
        return base or await self.ctx.db.alias_get(url)

    def key_for(self, base: str, choice: Choice) -> tuple[str, Choice]:
        choice = self.adapt_choice(choice, base)
        return self.ctx.downloader.make_key(base, choice), choice

    def new_session(
        self, user_id: int, url: str, info: MediaInfo | None, choice: Choice | None = None, music: dict | None = None
    ) -> str:
        current = choice.height if choice is not None and choice.kind == "video" else None
        kind = "audio" if choice is not None and choice.kind == "audio" else "video"
        return self.ctx.sessions.put(Session(user_id, url, info, current=current, kind=kind, music=music))

    def _retry_markup(self, req: "Req", code: str) -> Any:
        """A "Try again" button for failures that usually pass (rate limits, timeouts)."""
        if req.quiet or code not in texts.RETRY_CODES:
            return None
        # "Try again" means now: a Tonight download's quiet-hours window may be over by the time it's tapped
        again = dataclasses.replace(
            req, info=None, quiet_deadline=0, defer_until=0, quota_deferred=False, scheduled_id=0
        )
        return kb.retry_kb(self.ctx.sessions.put(Session(req.user.id, req.url, None, extra=again)))

    async def _refuse_if_restarting(self, req: "Req", resume: bool = True) -> bool:
        """True (and the user is told) when a restart is pending: nothing new starts, so nothing gets cut off.
        A single download is saved and started again by itself once the bot is back."""
        if not self.ctx.draining:
            return False
        if not req.quiet:
            saved = resume and await self.ctx.save_pending(req)
            await self.ctx.send_error(
                req.chat_id, "restarting_resume" if saved else "restarting", reply_to=req.reply_to
            )
        return True

    def quota_guard(self, user: UserCtx):
        return self.quota.guard(user)

    @asynccontextmanager
    async def user_job(
        self,
        user,
        chat_id,
        reply_to=None,
        *,
        check=None,
        req=None,
        quota=True,
        locked=False,
        cancel_task=False,
        show_access=False,
    ):
        """Register work after access and quota checks. Charge quota once delivery succeeds."""
        ctx = self.ctx
        quiet = req is not None and req.quiet
        async with nullcontext() if locked else self.quota_guard(user):
            if access_lost(ctx, user):
                if show_access and not quiet:
                    await ctx.send(chat_id, texts.no_access(), None, reply_to)
                yield None
                return
            if check is not None and not await check():
                yield None
                return
            if quota and await self.quota_blocked(user, cached=False):
                if req is not None:
                    await self._quota_error(req)
                else:
                    await ctx.send_error(chat_id, "quota", reply_to=reply_to)
                yield None
                return
            if req is not None and await self._refuse_if_restarting(req, resume=quota):
                yield None
                return
            job = ctx.user_jobs.start(user.id, chat_id, 0 if quiet else user.plan.max_jobs)
            if job is None:
                if req is not None and req.quiet_deadline:  # a Tonight download: try again in a moment
                    req.defer_until = int(time.time()) + BUSY_RETRY
                    yield None
                    return
                await ctx.send_error(chat_id, "busy", reply_to=reply_to)
                yield None
                return
            job.lang, job.quiet = getattr(user, "lang", job.lang), quiet
            if req is not None and quota:
                job.resume = req
            if cancel_task:
                job.on_cancel = asyncio.current_task().cancel
            try:
                yield job
            finally:
                ctx.user_jobs.finish(job)

    @asynccontextmanager
    async def job_slot(self, user, job, ticket=None, *, cancel_task=False):
        """Check access and cancellation again at the front of the queue."""
        async with ticket if ticket is not None else self.ctx.scheduler.slot(user.plan.priority):
            if access_lost(self.ctx, user) or job.cancel.is_set():
                if cancel_task:
                    raise asyncio.CancelledError
                raise UserFacingError("cancelled", "access ended or job cancelled while queued")
            yield

    # ------------------------------------------------------------------ quota
    async def quota_blocked(self, user: UserCtx, cached: bool) -> bool:
        return await self.quota.blocked(user)

    async def consume(self, user: UserCtx, cached: bool, req: Req | None = None) -> None:
        if req is not None and req.scheduled_id:
            await self.ctx.db.scheduled_complete(req.scheduled_id, user.id, max(0, user.plan.daily_limit))
            return
        await self.quota.consume(user)

    async def _quota_error(self, req: Req) -> None:
        if req.quiet_deadline:
            from .scheduled import next_quota_day

            req.defer_until = next_quota_day()
            req.quota_deferred = True
            return
        if req.quiet:
            return
        await self.ctx.send_error(
            req.chat_id, "quota", reply_to=req.reply_to, text=texts.quota_text(req.user.plan.daily_limit)
        )

    async def _log(self, req: Req, key: str, cached: bool, ok: bool, error: str | None = None) -> None:
        try:
            await self.ctx.db.log_download(req.user.id, req.url, key, cached, ok, error)
        except Exception:  # noqa: BLE001
            log.warning("log_download failed", exc_info=True)

    # ------------------------------------------------------------------ cached delivery
    async def send_cached(
        self,
        chat_id: int,
        media: list[dict],
        markup: Any = None,
        reply_to: int | None = None,
        user: Any = None,
        check_destination=None,
    ) -> list[int] | None:
        """Send cached media entries to a chat. Returns the new message ids, or None if Telegram rejects them
        (stale file_id). With `user`, stops as soon as their access ends (a /revoke mid-send)."""
        client = self.ctx.client

        async def still_ok() -> None:
            if check_destination is not None:
                await check_destination()
            if user is not None and access_lost(self.ctx, user):
                raise UserFacingError("cancelled", "access ended")

        reply = ReplyParameters(message_id=reply_to) if reply_to else None
        if any(m.get("album") for m in media):
            try:
                ids, _entries = await self._send_album(
                    chat_id,
                    [(m["file_id"], m.get("type") or "photo") for m in media],
                    media[0].get("cap", ""),
                    reply_to,
                    check=still_ok,
                )
            except BLOCKED_ERRORS:
                raise
            except tg_errors.RPCError as exc:
                if check_destination and isinstance(exc, TARGET_ERRORS):
                    raise DestinationUnavailable() from exc
                log.warning("cached album rejected", exc_info=True)
                return None
            return ids if len(ids) == len(media) else None
        ids: list[int] = []
        for i, m in enumerate(media, 1):
            mk = markup if i == len(media) else None
            cap = m.get("cap", "")
            try:
                sent = await with_flood_retry(
                    lambda m=m, mk=mk, cap=cap: client.send_cached_media(
                        chat_id, m["file_id"], caption=cap, reply_markup=mk, reply_parameters=reply
                    ),
                    before=still_ok,
                )
                ids.append(_msg_id(sent))
            except BLOCKED_ERRORS:
                raise
            except tg_errors.RPCError as exc:
                if check_destination and isinstance(exc, TARGET_ERRORS):
                    raise DestinationUnavailable() from exc
                log.warning("cached file_id rejected", exc_info=True)
                return None
        return [i for i in ids if i]

    def _tagged(self, req: Req, caption: str) -> str:
        """#tags the person wrote next to the link go under the caption (and into their history)."""
        tags_for = getattr(self.ctx, "tags_for", None)
        tags = getattr(req, "tags", None)
        if tags is None:
            tags = tags_for(req.user.id, req.url) if tags_for else []
        if not tags:
            return caption
        from ..tags import format_tags

        return (caption + "\n" + texts.esc(format_tags(tags))).strip()[:1024]

    async def remember(self, req: Req, key: str, msg_ids: list[int] | None, title: str | None, kind: str) -> None:
        """Write a private history entry for what was just delivered to the user (never fails the delivery)."""
        if not msg_ids or req.chat_id != req.user.id:  # history is for the user's own private chat only
            return
        try:
            tags_for = getattr(self.ctx, "tags_for", None)
            tags = getattr(req, "tags", None)
            if tags is None:
                tags = tags_for(req.user.id, req.url) if tags_for else []
            if tags:
                from ..tags import format_tags

                title = f"{title or ''} {format_tags(tags)}".strip()
            await self.ctx.db.history_add(req.user.id, req.chat_id, msg_ids, req.url, key, title, kind)
            req.remembered = True
        except Exception:  # noqa: BLE001
            log.warning("history_add failed", exc_info=True)

    async def _serve_cached(
        self, req: Req, key: str, info: MediaInfo | None = None, buttons: bool = True
    ) -> str | None:
        """Return sent, blocked, or None when a fresh download is needed."""
        media = await self.ctx.db.cache_get(key)
        if not media:
            return None
        if not req.user.plan.allow_any_filetype and _blocked_media(media):
            await self.ctx.send_error(req.chat_id, "filetype", reply_to=req.reply_to)
            return "blocked"
        if await self.quota_blocked(req.user, cached=True):
            await self._quota_error(req)
            return "blocked"
        if self.ctx.drain_finished:
            await self._refuse_if_restarting(req)
            return "blocked"
        album = key.startswith("photos:")
        music = media[0].get("lyrics_meta")
        has_lyrics = bool(music) or media[0].get("type") == "audio"
        markup = (
            kb.delivered_kb(
                self.new_session(req.user.id, req.url, info, req.choice, music),
                lyrics=has_lyrics,
                share_url=req.url,
                **self.features_for(info, media[0].get("features")),
            )
            if (buttons or has_lyrics) and not album and req.check_destination is None
            else None
        )
        async with self.ctx.track_activity():
            t = time.monotonic()
            if access_lost(self.ctx, req.user) or not self._within_quiet_hours(req):
                return "blocked"
            send_media = [
                {**m, "cap": self._tagged(req, strip_tag_line(m["cap"]))} if m.get("cap") else m for m in media
            ]
            try:
                send_options = {"check_destination": req.check_destination} if req.check_destination else {}
                ids = await self.send_cached(
                    req.chat_id, send_media, markup, req.reply_to, user=req.user, **send_options
                )
            except DestinationUnavailable:
                raise
            except UserFacingError as exc:
                if exc.code == "cancelled":
                    return "blocked"
                raise
            if not ids:
                await self.ctx.db.cache_delete_exact(key)  # only this stale entry, never its variants
                return None
            log.info("timing %s via=cache send=%.1fs", _site(key), time.monotonic() - t)
            await self.consume(req.user, cached=True, req=req)
            await self._log(req, key, cached=True, ok=True)
            await self.remember(
                req,
                key,
                ids,
                (req.meta or {}).get("caption") or media[0].get("title"),
                "photo" if album else req.choice.kind,
            )
            return "sent"

    @staticmethod
    def _album_transform(req: Req) -> bool:
        return bool(req.choice.kind != "video" or req.choice.section or req.choice.extra or req.extra_opts)

    @staticmethod
    def _album_key(base: str, choice: Choice) -> str:
        return base + ":doc" if choice.as_document else base

    @quota_serialized
    async def serve_cached_album(self, req: Req) -> str | None:
        """Check for a known album before the ask-mode extractor starts."""
        return None if access_lost(self.ctx, req.user) else await self._serve_cached_album(req)

    async def _serve_cached_album(self, req: Req) -> str | None:
        if self._album_transform(req) or not photos.worth_trying("generic", req.url):
            return None
        canonical = photos.key_for(req.url)
        alias = await self.ctx.db.alias_get(req.url)
        bases = (alias, canonical) if alias and alias.startswith("photos:") and alias != canonical else (canonical,)
        for base in bases:
            result = await self._serve_cached(req, self._album_key(base, req.choice), buttons=False)
            if result is not None:
                return result
        return None

    # ------------------------------------------------------------------ single item entry point
    @quota_serialized
    async def request(self, req: Req) -> bool:
        """Deliver one media URL: cache fast path, else status message + download + upload."""
        ctx = self.ctx
        # private bot: check again after waiting for the quota lock (a /revoke or the grant's end may have landed)
        if access_lost(ctx, req.user):
            if not req.quiet:
                await ctx.send(req.chat_id, texts.no_access(), None, req.reply_to)
            return False
        if not self._within_quiet_hours(req):
            return False
        if req.meta is None and spotify.is_spotify_url(req.url):
            # /cut, extra args, buttons...: yt-dlp would only say "DRM". Match the song on YouTube like a plain link.
            if await self._refuse_if_restarting(req):
                return False
            async with ctx.track_activity():
                req = await self._spotify_to_youtube(req)
            if req is None:
                return False
        base = req.info.base_key if req.info else await self.resolve_base(req.url)
        choice = req.choice
        key = ""
        if base and not base.startswith("photos:"):
            key, choice = self.key_for(base, choice)
            cached = await self._serve_cached(req, key, req.info)
            if cached is not None:
                return cached == "sent"
        if req.info is None:
            cached = await self._serve_cached_album(req)
            if cached is not None:
                return cached == "sent"
        if not self._within_quiet_hours(req):
            return False
        async with self.user_job(req.user, req.chat_id, req.reply_to, req=req, locked=True) as job:
            if job is None:
                return False
            run: Run | None = None
            sticker: asyncio.Task | None = None
            t_start = time.monotonic()
            try:
                run = await self._open_run(req, job)
                ws = getattr(ctx, "wait_sticker", None)
                if ws is not None and not req.quiet:
                    sticker = asyncio.create_task(ws.send(req.chat_id))
                run.t0 = t_start
                run.mark("status")
                info = req.info
                if info is None:
                    try:
                        info = await ctx.run_extraction(lambda: ctx.downloader.extract(req.url), EXTRACT_TIMEOUT)
                    except UserFacingError as exc:
                        if not photos.worth_trying(exc.code, req.url) or is_age_gated(
                            exc
                        ):  # age wall: only your own cookies help
                            raise
                        run.mark("extract")
                        ctx.check_extraction_allowed()
                        key = await self._photo_request(run, exc)  # photo post / album, else re-raises exc
                        await self._finish_status(run, delete=True)
                        return True
                    run.mark("extract")
                self._check_cancel(job)
                if info.is_playlist:
                    await self._finish_status(run, delete=True)
                    if req.check_destination is None:
                        await self.show_playlist_card(req, info)
                    return False
                if info.is_live:
                    if req.check_destination is None:
                        await self.offer_live(req, info)
                    await self._finish_status(run, delete=True)
                    return False
                if base is None or base.startswith("photos:"):
                    await ctx.db.alias_put(req.url, info.base_key)
                key, choice = self.key_for(info.base_key, choice)
                if not base or base.startswith("photos:"):
                    cached = await self._serve_cached(req, key, info)
                    if cached:
                        await self._finish_status(run, delete=True)
                        return cached == "sent"
                how = await self._obtain_and_deliver(run, req.url, info, key, choice)
                self._log_timing(run, key, how)
                await self.consume(req.user, cached=(how == "shared"), req=req)
                await self._log(req, key, cached=(how == "shared"), ok=True)
                await self.remember(req, key, run.delivered, (req.meta or {}).get("caption") or info.title, choice.kind)
                await self._finish_status(run, delete=True)
                return True
            except DestinationUnavailable:
                raise
            except asyncio.CancelledError:
                job.cancel.set()
                if run is not None and req.check_destination is None:
                    await self._fail_status(run, "cancelled")
                raise
            except BLOCKED_ERRORS:
                log.info("a user is unreachable, dropping job")
            except Exception as exc:  # noqa: BLE001
                code = ctx.error_code(exc, f"request {req.url}")
                await self._log(req, key, cached=False, ok=False, error=code)
                if req.quiet or req.defer_until:
                    log.info("background delivery failed: %s", code)
                    if run is not None:
                        await self._finish_status(run, delete=True)
                elif run is not None:
                    await self._fail_status(run, code, self._retry_markup(req, code))
                else:
                    await ctx.send_error(req.chat_id, code, reply_to=req.reply_to, markup=self._retry_markup(req, code))
            finally:
                if run is not None:
                    await run.reporter.stop()
                if sticker is not None:
                    try:
                        await ctx.delete(req.chat_id, await asyncio.wait_for(sticker, 10))
                    except Exception:  # noqa: BLE001
                        log.debug("wait sticker cleanup failed", exc_info=True)
            return False

        # ------------------------------------------------------------------ run / status helpers

    @staticmethod
    def _check_cancel(job: Job) -> None:
        if job.cancel.is_set():
            raise UserFacingError("cancelled")

    @staticmethod
    def _within_quiet_hours(req: Req) -> bool:
        if not req.quiet_deadline or time.time() < req.quiet_deadline:
            return True
        req.defer_until = int(time.time()) + 1
        return False

    def _check_start(self, req: Req) -> None:
        self._check_access(req)
        if not self._within_quiet_hours(req):
            raise UserFacingError("cancelled")

    def _check_access(self, req: Req) -> None:
        if access_lost(self.ctx, req.user):  # /revoke or the grant ran out while this job waited
            raise UserFacingError("cancelled", "access ended")

    async def _check_delivery(self, req: Req) -> None:
        self._check_access(req)
        if req.check_destination is not None:
            await req.check_destination()
            self._check_access(req)

    async def _open_run(self, req: Req, job: Job, buttons: bool = True, text: str = "") -> Run:
        ctx = self.ctx
        state = ProgressState()
        first = text or texts.render_status(state)
        msg = None
        if req.check_destination is None:
            msg = await ctx.send(req.chat_id, first, kb.cancel_kb(job.id), req.reply_to)
        status_id = getattr(msg, "id", None)
        client = ctx.client

        async def edit(t: str) -> Any:
            if status_id is None:
                return None
            return await client.edit_message_text(req.chat_id, status_id, t, reply_markup=kb.cancel_kb(job.id))

        reporter = ProgressReporter(edit, state)
        reporter.mark_sent(first)
        return Run(req, job, state, reporter, status_id, buttons and req.check_destination is None)

    async def _finish_status(self, run: Run, *, delete: bool) -> None:
        await run.reporter.stop()
        if delete and run.status_id:
            await self.ctx.delete(run.req.chat_id, run.status_id)

    async def _fail_status(self, run: Run, code: str, markup: Any = None) -> None:
        await run.reporter.stop()
        await self.ctx.send_error(
            run.req.chat_id,
            code,
            reply_to=run.req.reply_to,
            edit_msg_id=run.status_id,
            text=texts.quota_text(run.req.user.plan.daily_limit) if code == "quota" else None,
            markup=markup,
        )

    # ------------------------------------------------------------------ shared download
    async def _obtain_and_deliver(self, run: Run, url: str, info: MediaInfo, key: str, choice: Choice) -> str:
        """Run (or join) the download for `key`, delivering to run.req.chat_id. Returns 'sent' or 'shared'.

        While it runs, the chat header shows "<bot> is sending a video…" (or audio / file)."""
        action = action_for(choice) if run.req.check_destination is None else None
        async with chat_action(self.ctx.client, run.req.chat_id, action):
            return await self._obtain_and_deliver_inner(run, url, info, key, choice)

    async def _obtain_and_deliver_inner(self, run: Run, url: str, info: MediaInfo, key: str, choice: Choice) -> str:
        ctx, req = self.ctx, run.req
        for attempt in (0, 1):
            leader = False

            def factory() -> Any:
                nonlocal leader
                if attempt:
                    ctx.check_extraction_allowed()
                leader = True
                return self._download_and_send(run, url, info, key, choice)

            try:
                media = await ctx.inflight.run(key, factory, on_join=lambda: self._show_waiting(run))
            except UserFacingError as exc:
                if not leader and exc.code == "cancelled" and not run.job.cancel.is_set() and attempt == 0:
                    continue  # the other user cancelled their job: do it ourselves
                raise
            finally:
                run.job.on_cancel = None
            if leader:
                return "sent"
            self._check_cancel(run.job)
            self._check_access(req)
            if not req.user.plan.allow_any_filetype and _blocked_media(media or []):
                raise UserFacingError("filetype", "blocked file type in shared result")
            music = media[0].get("lyrics_meta") if media else None
            markup = (
                kb.delivered_kb(
                    self.new_session(req.user.id, url, info, choice, music),
                    lyrics=bool(music),
                    share_url=url,
                    **self.features_for(info),
                )
                if (run.buttons or music) and req.check_destination is None
                else None
            )
            send_options = {"check_destination": req.check_destination} if req.check_destination else {}
            ids = await self.send_cached(req.chat_id, media, markup, req.reply_to, user=req.user, **send_options)
            if ids is None:
                raise UserFacingError("generic", "shared media could not be sent")
            run.delivered = ids
            return "shared"
        raise UserFacingError("generic", "retry exhausted")  # pragma: no cover

    async def _show_waiting(self, run: Run) -> None:
        """Follower: the same file is being fetched for someone else; wait for it (cancellable)."""
        await run.reporter.stop()
        task = asyncio.current_task()
        if task is not None:
            run.job.on_cancel = task.cancel
        if run.status_id:
            await self.ctx.edit(run.req.chat_id, run.status_id, texts.status_waiting_shared(), kb.cancel_kb(run.job.id))

    async def _download_and_send(self, run: Run, url: str, info: MediaInfo, key: str, choice: Choice) -> list[dict]:
        ctx, req = self.ctx, run.req
        plan = req.user.plan
        job_dir = ctx.cfg.downloads_dir / f"{run.job.id}-{abs(hash(key)) % 10000}"
        job_dir.mkdir(parents=True, exist_ok=True)
        ctx.working_dirs.add(job_dir)

        def cleanup() -> None:
            try:
                ctx.downloader.cleanup(job_dir)
            finally:
                ctx.working_dirs.discard(job_dir)

        cleanup_here = True
        try:
            ticket = ctx.scheduler.slot(PRIORITY_NONE if req.quiet_deadline else plan.priority)
            run.reporter.ticket = ticket
            if run.buttons:
                run.reporter.header = texts.title_header(info.title)
            run.reporter.start()
            run.state.phase = "starting"
            self._check_cancel(run.job)
            direct = None
            if req.check_destination is None:
                direct = await self._try_direct(run, url, info, key, choice)
            if direct is not None:
                return direct

            async def download():
                async with self.job_slot(req.user, run.job, ticket):
                    run.reporter.ticket = None
                    run.mark("queue")
                    self._check_cancel(run.job)
                    # Chapters and /cut may re-encode: share WP2's existing CPU gate with the toolbox/STT.
                    from ..media_tools import FFMPEG_SLOT

                    async with FFMPEG_SLOT if choice.section else nullcontext():
                        self._check_start(req)
                        if req.check_destination:
                            await self._check_delivery(req)
                        self._check_cancel(run.job)
                        return await ctx.downloader.download(
                            url,
                            choice,
                            info=info,
                            max_bytes=plan.max_bytes,
                            max_height=plan.max_height,
                            extra_opts=req.extra_opts,
                            progress=run.state,
                            cancel=run.job.cancel,
                            job_dir=job_dir,
                        )

            try:
                result = await ctx.wait_for_worker(
                    download(), DOWNLOAD_TIMEOUT, abandon=run.job.cancel.set, cleanup=cleanup
                )
            except (asyncio.CancelledError, asyncio.TimeoutError):
                cleanup_here = False
                raise
            run.mark("download")
            self._check_cancel(run.job)
            self._check_access(req)
            run.state.phase, run.state.downloaded, run.state.total = "uploading", 0, result.total_size
            run.state.speed = run.state.eta = None
            return await self._deliver(run, url, info, key, choice, result)
        finally:
            if cleanup_here:
                cleanup()

    def _direct_failed(self, site: str) -> None:
        """One failed direct send is a blip; two within ten minutes pause direct send for this site."""
        now = time.monotonic()
        recent = [t for t in self._direct_fails.get(site, []) if now - t < DIRECT_FAIL_WINDOW] + [now]
        self._direct_fails[site] = recent
        if len(recent) >= 2:
            self._direct_skip[site] = now + DIRECT_SKIP_SECONDS

    async def _try_direct(self, run: Run, url: str, info: MediaInfo, key: str, choice: Choice) -> list[dict] | None:
        """Small ready-made mp4: give Telegram the link so ITS servers fetch the file (nothing is downloaded or
        uploaded here). Returns the cache entries, or None to do the normal download + upload instead."""
        ctx, req = self.ctx, run.req
        if not ctx.cfg.direct_send or req.meta:
            return None
        site = (info.extractor or "").lower()
        if self._direct_skip.get(site, 0.0) > time.monotonic():
            return None
        plan = req.user.plan
        u, fmt, why = await ctx.downloader.direct_url(
            url,
            choice,
            info,
            max_bytes=plan.max_bytes,
            max_height=plan.max_height,
            limit=DIRECT_LIMIT,
            extra_opts=req.extra_opts,
        )
        run.mark("select")
        self._check_cancel(run.job)
        self._check_start(req)
        if u is None or fmt is None:
            log.info("direct: not used for %s (%s)", _site(key), why)
            return None
        title = info.title
        height = int(fmt.get("height") or 0) or None
        duration = fmt.get("duration") or info.duration
        caption = texts.caption(title, texts.meta_line("video", height, duration))
        markup = (
            kb.delivered_kb(self.new_session(req.user.id, url, info, choice), share_url=url, **self.features_for(info))
            if run.buttons
            else None
        )
        reply = ReplyParameters(message_id=req.reply_to) if req.reply_to else None
        run.state.phase = "uploading"
        try:
            msg = await asyncio.wait_for(
                ctx.client.send_video(
                    req.chat_id, u, caption=self._tagged(req, caption), reply_markup=markup, reply_parameters=reply
                ),
                DIRECT_TIMEOUT,
            )
        except BLOCKED_ERRORS:
            raise
        except (tg_errors.RPCError, OSError, TimeoutError, asyncio.TimeoutError, ValueError) as exc:
            self._direct_failed(site)
            log.info(
                "direct: Telegram could not fetch a %s file (%s), uploading it ourselves; direct send paused",
                site,
                type(exc).__name__,
            )
            run.mark("direct_failed")
            return None
        ref = media_of(msg) if msg is not None else None
        if ref is None or ref[1] != "video":
            # Telegram took it, but not as a playable video: remove it and send it the normal way
            self._direct_failed(site)
            log.info(
                "direct: %s arrived as %s, not a video; uploading it ourselves", _site(key), ref[1] if ref else None
            )
            if msg is not None:
                await ctx.delete(req.chat_id, _msg_id(msg))
            run.mark("direct_failed")
            return None
        provider = info.raw.get("_mirror") or "yt-dlp"
        provider_stats.record(provider, "file", True)
        log.info("direct: provider=%s delivered %s", provider, _site(key))
        run.mark("direct")
        run.via = "direct"
        run.delivered = [_msg_id(msg)] if _msg_id(msg) else []
        media = [
            {
                "file_id": ref[0],
                "type": "video",
                "chat_id": None,
                "msg_id": None,
                "title": title,
                "cap": caption,
                "ext": ".mp4",
                "features": getattr(info, "feature_flags", {}),
            }
        ]
        size = int(fmt.get("filesize") or fmt.get("filesize_approx") or 0) or None
        await ctx.db.cache_put(key, media, title, size)
        return media

    async def _deliver(self, run: Run, url: str, info: MediaInfo, key: str, choice: Choice, result: Any) -> list[dict]:
        ctx, req = self.ctx, run.req
        if not req.user.plan.allow_any_filetype:  # file-type whitelist (lifted for the owner)
            bad = next((f for f in result.files if f.suffix.lower() in UNSAFE_EXTS), None)
            if bad is not None:
                raise UserFacingError("filetype", f"blocked file type {bad.suffix.lower()}")
        client, chat = ctx.client, req.chat_id
        if req.meta:  # Spotify: the file carries the Spotify title/artist, not the YouTube upload's
            result = dataclasses.replace(
                result,
                title=req.meta.get("title") or result.title,
                performer=req.meta.get("performer") or result.performer,
            )
        title = (req.meta or {}).get("caption") or result.title or info.title
        meta = texts.meta_line(result.kind, result.height, result.duration, choice.audio_fmt)
        total = len(result.files)

        def cap(i: int, n: int) -> str:
            return self._tagged(req, texts.caption(title, meta, (i, n)))

        music = None
        if result.kind == "audio" and result.title and result.performer:
            music = {
                "title": result.title,
                "artist": result.performer,
                "duration": (req.meta or {}).get("duration") or result.duration,
                "album": (req.meta or {}).get("album") or info.raw.get("album"),
            }
        markup = (
            kb.delivered_kb(
                self.new_session(req.user.id, url, info, choice, music),
                lyrics=bool(music),
                share_url=url,
                **self.features_for(info),
            )
            if (run.buttons or music) and req.check_destination is None
            else None
        )
        try:
            sent = await send_result(
                client,
                chat,
                result,
                caption_for=cap,
                as_document=choice.as_document,
                state=run.state,
                cancel=run.job.cancel,
                markup=markup,
                reply_to=req.reply_to,
                check=lambda: self._check_delivery(req),
            )
        except TARGET_ERRORS as exc:
            if req.check_destination:
                raise DestinationUnavailable() from exc
            raise
        run.delivered = [d for d in (_msg_id(s.message) for s in sent) if d]
        run.mark("upload")
        media = []
        for i, s in enumerate(sent, 1):
            entry = dict(s.media)
            entry["features"] = getattr(info, "feature_flags", {})
            # the shared cache keeps the caption without this person's #tags; they're added per delivery
            entry["title"], entry["cap"] = title, texts.caption(title, meta, (i, total))
            entry["ext"] = result.files[i - 1].suffix.lower() if i - 1 < len(result.files) else ""
            if music:
                entry["lyrics_meta"] = music
            media.append(entry)
        await ctx.db.cache_put(key, media, title, result.total_size)
        return media

    # ------------------------------------------------------------------ photos / albums
    async def _photo_request(self, run: Run, exc: UserFacingError) -> str:
        """yt-dlp found no video: try the link as a photo post / album. Returns the cache key; raises `exc` when
        there are no photos either (so the user still gets yt-dlp's error)."""
        ctx, req = self.ctx, run.req
        plan = req.user.plan
        job_dir = ctx.cfg.downloads_dir / f"{run.job.id}-p"
        ctx.working_dirs.add(job_dir)

        def cleanup() -> None:
            try:
                photos.cleanup(job_dir)
            finally:
                ctx.working_dirs.discard(job_dir)

        cleanup_here = True
        try:
            run.state.phase = "downloading"
            run.reporter.start()
            ticket = ctx.scheduler.slot(PRIORITY_NONE if req.quiet_deadline else plan.priority)

            async def fetch():
                async with self.job_slot(req.user, run.job, ticket):
                    run.mark("queue")
                    self._check_cancel(run.job)
                    self._check_start(req)
                    if req.check_destination:
                        await self._check_delivery(req)
                    ctx.check_extraction_allowed()
                    return await self.photo_fetcher.fetch(
                        req.url, job_dir, max_bytes=plan.max_bytes, cancel=run.job.cancel
                    )

            try:
                album = await ctx.wait_for_worker(
                    fetch(), DOWNLOAD_TIMEOUT, abandon=run.job.cancel.set, cleanup=cleanup
                )
            except (asyncio.CancelledError, asyncio.TimeoutError):
                cleanup_here = False
                raise
            run.mark("download")
            self._check_cancel(run.job)
            self._check_access(req)
            if album is None or not album.items:
                raise exc
            if self._album_transform(req):
                raise UserFacingError("bad_args" if req.extra_opts or req.choice.extra else "unsupported")
            if not plan.allow_any_filetype and any(p.suffix.lower() in UNSAFE_EXTS for p, _k in album.items):
                raise UserFacingError("filetype", "blocked file type in album")
            run.state.phase = "uploading"
            n = len(album.items)
            label = _f("🖼 {n} items", n=n) if n > 1 else (_("🖼 Photo") if album.items[0][1] == "photo" else "")
            base_cap = texts.caption(album.title, label)
            cap = self._tagged(req, base_cap)
            items: list[tuple[Any, str]] = [
                (p, "document" if req.choice.as_document or (k == "photo" and p.stat().st_size > PHOTO_LIMIT) else k)
                for p, k in album.items
            ]
            action = enums.ChatAction.UPLOAD_DOCUMENT if req.choice.as_document else enums.ChatAction.UPLOAD_PHOTO
            try:
                async with chat_action(ctx.client, req.chat_id, action if req.check_destination is None else None):
                    ids, entries = await self._send_album(
                        req.chat_id, items, cap, req.reply_to, check=lambda: self._check_delivery(req)
                    )
            except TARGET_ERRORS as exc:
                if req.check_destination:
                    raise DestinationUnavailable() from exc
                raise
            run.mark("upload")
            if len(ids) != n or len(entries) != n:
                raise UserFacingError("generic", "album not sent in full")
            run.delivered = ids
            for e in entries:
                e["title"] = album.title
                if e.get("cap"):
                    e["cap"] = base_cap  # cached without this person's #tags
            key = self._album_key(album.key, req.choice)
            if album.complete:
                await ctx.db.cache_put(key, entries, album.title, album.total_size)
                await ctx.db.alias_put(req.url, album.key)
            self._log_timing(run, key, "sent")
            await self.consume(req.user, cached=False, req=req)
            await self._log(req, key, cached=False, ok=True)
            await self.remember(req, key, ids, album.title, "photo")
            return key
        finally:
            if cleanup_here:
                cleanup()

    @property
    def photo_fetcher(self) -> photos.PhotoFetcher:
        f = getattr(self, "_photo_fetcher", None)
        if f is None:
            dl = self.ctx.downloader
            f = self._photo_fetcher = photos.PhotoFetcher(
                getattr(dl, "cookies", None),
                getattr(dl, "_ffmpeg", "ffmpeg"),
                use_mirrors=getattr(self.ctx.cfg, "use_mirrors", True),
                cobalt=getattr(dl, "cobalt", None),
                job_cap_bytes=int(getattr(self.ctx.cfg, "download_hard_cap_mb", 0) or 0) * 1024 * 1024,
            )
        return f

    async def _send_album(
        self, chat_id: int, items: list[tuple[Any, str]], caption: str, reply_to: int | None, check: Any = None
    ) -> tuple[list[int], list[dict]]:
        """Send photos/videos as Telegram albums of up to 10 (caption on the first item), anything else on its
        own. `items` are (local path or file_id, kind). Returns (message ids, cache entries) in order."""
        client = self.ctx.client
        reply = ReplyParameters(message_id=reply_to) if reply_to else None
        ids: list[int] = []
        entries: list[dict] = []
        cap = caption

        def entry(msg: Any, src: Any) -> None:
            ref = media_of(msg)
            if ref is None:
                return
            ids.append(_msg_id(msg))
            entries.append(
                {
                    "file_id": ref[0],
                    "type": ref[1],
                    "chat_id": None,
                    "msg_id": None,
                    "album": True,
                    "cap": caption if not entries else "",
                    "ext": src.suffix.lower() if isinstance(src, Path) else "",
                }
            )

        async def single(src: Any, kind: str) -> None:
            nonlocal cap  # `check` runs before every send attempt: access may end during a long album
            c, cap = cap, ""
            send = {"photo": client.send_photo, "video": client.send_video, "animation": client.send_animation}.get(
                kind, client.send_document
            )
            arg = str(src) if isinstance(src, Path) else src
            try:
                msg = await with_flood_retry(
                    lambda: send(chat_id, arg, caption=c, reply_parameters=reply), before=check
                )
            except BLOCKED_ERRORS:
                raise
            except tg_errors.RPCError:
                if kind == "document" or not isinstance(src, Path):
                    raise
                log.info("photos: an item was rejected as %s, sending it as a file", kind)
                msg = await with_flood_retry(
                    lambda: client.send_document(chat_id, arg, caption=c, reply_parameters=reply), before=check
                )
            entry(msg, src)

        async def flush(chunk: list[tuple[Any, str]]) -> None:
            nonlocal cap
            if not chunk:
                return
            if len(chunk) == 1:
                await single(*chunk[0])
                return
            c, cap = cap, ""
            media = [
                (InputMediaPhoto if k == "photo" else InputMediaVideo)(
                    str(s) if isinstance(s, Path) else s, caption=c if j == 0 else ""
                )
                for j, (s, k) in enumerate(chunk)
            ]
            try:
                msgs = await with_flood_retry(
                    lambda media=media: client.send_media_group(chat_id, media, reply_parameters=reply), before=check
                )
            except BLOCKED_ERRORS:
                raise
            except tg_errors.RPCError:
                if not all(isinstance(s, Path) for s, _k in chunk):
                    raise
                log.info("photos: album rejected, sending the %d items one by one", len(chunk), exc_info=True)
                cap = c
                for s, k in chunk:
                    await single(s, k)
                return
            for m, (s, _k) in zip(msgs or [], chunk):
                entry(m, s)

        # keep the post's order: photos/videos next to each other go out as albums, anything else on its own
        batch: list[tuple[Any, str]] = []
        for s, k in items:
            if k in ("photo", "video"):
                batch.append((s, k))
                if len(batch) == ALBUM_SIZE:
                    await flush(batch)
                    batch = []
                continue
            await flush(batch)
            batch = []
            await single(s, k)
        await flush(batch)
        return [i for i in ids if i], entries

    async def _spotify_to_youtube(self, req: Req) -> Req | None:
        """A Spotify link that reached the pipeline directly (not through the Spotify handler): match the track on
        YouTube and keep the request's section / extra args. Albums & playlists show the usual card."""
        ctx = self.ctx
        try:
            coll = await ctx.run_extraction(lambda: asyncio.to_thread(spotify.fetch, req.url), 40)
            if coll.kind != "track":
                info = self.spotify_info(req.url, coll)
                await self.show_playlist_card(
                    dataclasses.replace(req, choice=self.make_choice(req.user, kind="audio"), info=info), info
                )
                return None
            track = coll.tracks[0]
            yt = await self.spotify_match(track)
        except asyncio.CancelledError:
            raise
        except BLOCKED_ERRORS:
            return None
        except Exception as exc:  # noqa: BLE001
            code = ctx.error_code(exc, f"spotify {req.url}")
            if not req.quiet:
                await ctx.send_error(req.chat_id, code, reply_to=req.reply_to)
            return None
        if not yt:
            if not req.quiet:
                await ctx.send_error(
                    req.chat_id,
                    "not_found",
                    reply_to=req.reply_to,
                    text=_f("🔍 I couldn't find a reliable match for <b>{track}</b>.", track=texts.esc(track.label)),
                )
            return None
        choice = dataclasses.replace(
            self.spotify_choice(req.user, track), section=req.choice.section, extra=req.choice.extra
        )
        return dataclasses.replace(req, url=yt, choice=choice, info=None, meta=spotify_meta(track))

    # ------------------------------------------------------------------ spotify
    def spotify_choice(self, user: UserCtx, track: spotify.Track) -> Choice:
        """Audio in the user's format; its own cache key per Spotify song (the file carries Spotify's tags)."""
        return self.make_choice(user, kind="audio", extra=track.digest())

    async def spotify_match(self, track: spotify.Track) -> str | None:
        """YouTube URL for a Spotify track (remembered in the DB, so repeat requests skip the search)."""
        key = (
            (f"spmatch:{track.id}" if track.src == "spotify" else f"musicmatch:{track.src}:{track.id}")
            if track.id
            else ""
        )
        if key:
            hit = await self.ctx.db.alias_get(key)
            if not hit and track.src == "apple":  # pre-provider cache namespace (Apple ids carry apple:)
                hit = await self.ctx.db.alias_get(f"spmatch:{track.id}")
            if hit:
                return hit
        url = await self.ctx.run_extraction(lambda: spotify.find_match(self.ctx.downloader, track), 60)
        if url and key:
            await self.ctx.db.alias_put(key, url)
        return url

    @staticmethod
    def spotify_info(url: str, coll: spotify.Collection) -> MediaInfo:
        """A playlist-shaped MediaInfo for a Spotify album/playlist (entries carry the Track, matched lazily)."""
        entries = [{"title": t.label, "spotify": t} for t in coll.tracks]
        return MediaInfo(
            url=url,
            webpage_url=url,
            extractor=SPOTIFY_EXTRACTOR,
            id=f"{coll.kind}-{coll.id}",
            title=coll.title,
            uploader=None,
            duration=None,
            thumbnail=coll.cover,
            is_live=False,
            is_playlist=True,
            entries=entries,
            heights=[],
            has_video=False,
            size_estimates={},
            raw={},
        )
