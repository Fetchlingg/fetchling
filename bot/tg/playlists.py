"""Show playlist choices and deliver selected tracks in order."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import random
from dataclasses import dataclass, field

from .. import youtubemusic
from ..downloader import Choice, MediaInfo, ProgressState
from ..errors import UserFacingError
from . import keyboards as kb
from . import texts
from .ctx import access_lost
from .i18n import _, _f
from .pipeline_types import EXTRACT_TIMEOUT, Req, Run, Session, spotify_meta
from .quota import quota_serialized
from .util import BLOCKED_ERRORS

log = logging.getLogger("bot.tg.pipeline")

SPOTIFY_EXTRACTOR = "Spotify"
SPOTIFY_PREFETCH = 3


@dataclass
class RetryFailed:
    """The tracks a playlist run skipped, kept behind the "Retry" button of its summary."""

    choice: Choice
    indices: list[int]


@dataclass
class PlaylistPick:
    """Track-picker state of one playlist card."""

    selected: set[int] = field(default_factory=set)
    page: int = 0


def is_audio_only(info: MediaInfo) -> bool:
    """Spotify (and similar music-only sources) can only be delivered as audio."""
    return info.extractor == SPOTIFY_EXTRACTOR or youtubemusic.is_music_url(info.url)


RATE_LIMIT_CODES = frozenset({"bot_check", "rate_limited"})
BACKOFF_STEPS = (45.0, 120.0, 300.0)  # seconds to wait after the 1st / 2nd / 3rd "slow down" from a site
PACED_YTDLP_OPTS = {"sleep_interval_requests": 0.75}


class PlaylistMixin:
    # ------------------------------------------------------------------ playlists
    def playlist_limit(self) -> int:
        return self.ctx.cfg.playlist_max_items

    async def show_playlist_card(self, req: Req, info: MediaInfo) -> None:
        """ "Playlist detected" card: all as video / all as audio / pick tracks (+ follow for new uploads)."""
        plan = req.user.plan
        if not plan.playlists:
            await self.ctx.send(req.chat_id, texts.no_access(), None, req.reply_to)
            return
        limit = self.playlist_limit()
        count = len(info.entries)
        sid = self.ctx.sessions.put(Session(req.user.id, req.url, info, extra=PlaylistPick()))
        note = _f("Up to {limit} items per playlist.", limit=limit) if count > limit > 0 else ""
        audio_only = is_audio_only(info)
        await self.ctx.send(
            req.chat_id,
            texts.playlist_card(info.title, count, note, audio_only),
            kb.playlist_kb(sid, count, limit, audio_only=audio_only, can_follow=self.ctx.cfg.subs_enabled),
            req.reply_to,
        )

    @quota_serialized
    async def run_playlist(self, req: Req, info: MediaInfo, indices: list[int] | None = None) -> None:
        """Process playlist entries sequentially under ONE job and status message.

        `indices` = the tracks the user picked (0-based), None = the whole playlist (up to the limit).
        Video playlists are paced (a short pause between fresh downloads, polite request spacing inside yt-dlp,
        and an increasing back-off when the site starts rate-limiting) so long runs don't get the server blocked.
        Audio runs go at full speed."""
        ctx = self.ctx
        if access_lost(ctx, req.user):
            await ctx.send(req.chat_id, texts.no_access(), None, req.reply_to)
            return
        if not req.user.plan.playlists:
            await ctx.send(req.chat_id, texts.no_access(), None, req.reply_to)
            return
        limit = self.playlist_limit()
        entries = list(info.entries)
        if indices is not None:
            items = [entries[i] for i in sorted(set(indices)) if 0 <= i < len(entries)]
        else:
            items = entries
        if limit > 0:
            items = items[:limit]
        positions = {id(e): i for i, e in enumerate(entries)}
        failed_at: list[int] = []
        failed_titles: list[str] = []
        if not items:
            await ctx.send(req.chat_id, _("Nothing selected."), None, req.reply_to)
            return
        async with self.user_job(req.user, req.chat_id, req.reply_to, req=req, quota=False, locked=True) as job:
            if job is None:
                return
            paced = req.choice.kind == "video"
            if paced:  # space out yt-dlp's own requests a little (does not change the cache key)
                req = dataclasses.replace(req, extra_opts={**(req.extra_opts or {}), **PACED_YTDLP_OPTS})
            run: Run | None = None
            sent = failed = 0
            quota_hit = rate_stop = interrupted = False
            prefetch: dict[int, asyncio.Task] = {}
            try:
                first_title = (items[0].get("title") or info.title) if items else info.title
                run = await self._open_run(
                    req, job, buttons=False, text=texts.playlist_header(1, len(items), first_title)
                )
                run.reporter.start()
                for idx, entry in enumerate(items, 1):
                    if job.cancel.is_set() or ctx.draining:  # a restart is pending: stop after the current item
                        interrupted = ctx.draining
                        break
                    if access_lost(ctx, req.user):  # /revoke or the grant ran out mid-playlist
                        break
                    if await self.quota_blocked(req.user, cached=False):
                        quota_hit = True
                        break
                    run.reporter.header = texts.playlist_header(idx, len(items), entry.get("title") or info.title)
                    for j in range(idx - 1, min(len(items), idx - 1 + SPOTIFY_PREFETCH)):
                        if j not in prefetch and items[j].get("spotify") is not None:
                            t = prefetch[j] = asyncio.create_task(self.spotify_match(items[j]["spotify"]))
                            t.add_done_callback(lambda t: t.cancelled() or t.exception())  # never "unretrieved"
                    match = prefetch.pop(idx - 1, None)
                    strikes = 0
                    while True:
                        run.state = ProgressState()
                        run.reporter.state = run.state
                        outcome, fresh = await self._playlist_item(run, entry, match)
                        match = None
                        if outcome != "rate_limited":
                            break
                        strikes += 1
                        if strikes > len(BACKOFF_STEPS) or not paced:
                            outcome = "failed"
                            rate_stop = paced
                            break
                        # the site is pushing back: wait longer each time, then retry the same item
                        if not await self._pause(run, BACKOFF_STEPS[strikes - 1], "backoff"):
                            outcome = "cancelled"
                            break
                    if outcome == "cancelled":
                        interrupted = ctx.draining
                        break
                    if outcome == "failed":
                        failed += 1
                        if id(entry) in positions:
                            failed_at.append(positions[id(entry)])
                        failed_titles.append(entry.get("title") or "")
                    else:
                        sent += 1
                    if rate_stop:
                        break
                    if paced and fresh and idx < len(items):
                        delay = ctx.cfg.playlist_video_delay
                        if delay > 0 and not await self._pause(run, delay + random.uniform(0, delay / 2), "pausing"):
                            interrupted = ctx.draining
                            break
                await self._finish_status(run, delete=True)
                if interrupted or not job.cancel.is_set() or sent or failed:
                    summary = texts.playlist_summary(
                        sent,
                        failed,
                        quota_hit,
                        info.title,
                        rate_stop,
                        interrupted=interrupted,
                        failed_titles=failed_titles,
                    )
                    again = None
                    if failed_at and not (interrupted or rate_stop or quota_hit):
                        sid = ctx.sessions.put(
                            Session(req.user.id, req.url, info, extra=RetryFailed(req.choice, failed_at))
                        )
                        again = kb.retry_failed_kb(sid, len(failed_at))
                    await ctx.send(req.chat_id, summary, again, req.reply_to)
            except asyncio.CancelledError:
                job.cancel.set()
                raise
            except BLOCKED_ERRORS:
                log.info("a user is unreachable during a playlist")
            except Exception as exc:  # noqa: BLE001
                code = ctx.error_code(exc, f"playlist {req.url}")
                if run is not None:
                    await self._fail_status(run, code)
                else:
                    await ctx.send_error(req.chat_id, code, reply_to=req.reply_to)
            finally:
                for t in prefetch.values():
                    t.cancel()
                if run is not None:
                    await run.reporter.stop()

    async def _pause(self, run: Run, seconds: float, phase: str) -> bool:
        """Show `phase` while waiting, stopping on cancellation or drain."""
        run.state = ProgressState(phase=phase)
        run.reporter.state = run.state
        end = asyncio.get_running_loop().time() + seconds
        while (left := end - asyncio.get_running_loop().time()) > 0:
            if run.job.cancel.is_set() or self.ctx.draining:
                return False
            await asyncio.sleep(min(0.5, left))
        return not (run.job.cancel.is_set() or self.ctx.draining)

    async def _playlist_item(self, run: Run, entry: dict, match: "asyncio.Task | None" = None) -> tuple[str, bool]:
        """-> (outcome, fresh). outcome: 'sent' | 'failed' | 'cancelled' | 'rate_limited'; fresh = a real download
        happened (not a cache hit). Never raises except for unreachable users."""
        ctx, req = self.ctx, run.req
        url = entry.get("url") or entry.get("webpage_url") or ""
        choice, meta = req.choice, None
        track = entry.get("spotify")
        if track is not None:
            try:
                url = (await match) if match is not None else (await self.spotify_match(track))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, UserFacingError) and exc.code == "restarting":
                    return "cancelled", False
                log.info("spotify match failed: %s", type(exc).__name__)
                url = None
            if not url:
                await self._log(
                    Req(req.user, req.chat_id, track.url or track.label, req.choice),
                    "",
                    cached=False,
                    ok=False,
                    error="no_match",
                )
                return "failed", False
            choice = self.spotify_choice(req.user, track) if req.choice.kind == "audio" else req.choice
            meta = spotify_meta(track)
        if not url:
            return "failed", False
        sub = Req(req.user, req.chat_id, url, choice, req.reply_to, None, req.extra_opts, meta)
        key = ""
        run.restart_clock()
        try:
            base = await self.resolve_base(url)
            if base:
                key, choice = self.key_for(base, choice)
                cached = await self._serve_cached(sub, key, buttons=False)
                if cached is not None:
                    return ("sent" if cached == "sent" else "failed"), False
            info = await ctx.run_extraction(lambda: ctx.downloader.extract(url, flat_playlist=False), EXTRACT_TIMEOUT)
            run.mark("extract")
            self._check_cancel(run.job)
            if info.is_live or info.is_playlist:
                raise UserFacingError("live" if info.is_live else "unsupported")
            if base is None:
                await ctx.db.alias_put(url, info.base_key)
            key, choice = self.key_for(info.base_key, choice)
            if base is None:
                cached = await self._serve_cached(sub, key, buttons=False)
                if cached is not None:
                    return ("sent" if cached == "sent" else "failed"), False
            item_run = dataclasses.replace(run, req=sub, delivered=[])
            how = await self._obtain_and_deliver(item_run, url, info, key, choice)
            self._log_timing(item_run, key, how)
            await self.consume(req.user, cached=(how == "shared"))
            await self._log(sub, key, cached=(how == "shared"), ok=True)
            await self.remember(sub, key, item_run.delivered, (meta or {}).get("caption") or info.title, choice.kind)
            return "sent", how == "sent"
        except BLOCKED_ERRORS:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            code = ctx.error_code(exc, f"playlist item {url}")
            await self._log(sub, key, cached=False, ok=False, error=code)
            if code in ("cancelled", "restarting"):
                return "cancelled", False
            if code in RATE_LIMIT_CODES:
                return "rate_limited", True
            return "failed", True
