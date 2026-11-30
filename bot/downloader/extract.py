"""Look up media, playlists and direct file URLs."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

from .. import mirrors, provider_stats, youtubemusic
from ..errors import UserFacingError, is_age_gated
from ..netguard import guard_url
from .errors import map_error
from .fallbacks import _X_MIRROR_CODES, _X_MIRRORS, x_info_from_mirror, x_status_id
from .models import INFO_MAX_AGE, Choice, MediaInfo
from .options import _heights_and_sizes, _is_vfmt, _res, direct_candidate
from .sites import _is_youtube_host

log = logging.getLogger("bot.downloader")


def _first_url(e: dict) -> str | None:
    u = e.get("url") or e.get("webpage_url")
    if u and u.startswith(("http://", "https://")):
        return u
    ie = (e.get("ie_key") or "").lower()
    if ie == "youtube" and e.get("id"):
        return f"https://www.youtube.com/watch?v={e['id']}"
    return u


def _flat_entries(info: dict, limit: int) -> list[dict]:
    out: list[dict] = []
    ents = info.get("entries")
    if ents is None:
        return out
    for e in ents:
        if not isinstance(e, dict):
            continue
        u = _first_url(e)
        if not u:
            continue
        out.append(
            {
                "url": u,
                "id": e.get("id"),
                "title": e.get("title") or e.get("id") or "",
                "duration": e.get("duration"),
                "uploader": e.get("uploader") or e.get("channel"),
            }
        )
        if len(out) >= limit:
            break
    return out


class ExtractMixin:
    def _ie_list(self) -> list:
        if self._ies is None:
            with self._ies_lock:
                if self._ies is None:
                    from yt_dlp.extractor import gen_extractor_classes

                    self._ies = [ie for ie in gen_extractor_classes() if ie.ie_key() != "Generic"]
        return self._ies

    def quick_id(self, url: str) -> str | None:
        """NO network: 'extractorkey:videoid' from the first matching non-generic extractor, else None."""
        url = (url or "").strip()
        with self._qlock:
            if url in self._qcache:
                self._qcache.move_to_end(url)
                return self._qcache[url]
        res: str | None = None
        probe = url
        if _is_youtube_host(url):  # watch?v=ID&list=PL.. is handled as the single video (see _extract_sync)
            m = re.search(r"[?&]v=([\w-]{11})(?:[&#]|$)", url)
            if m:
                probe = f"https://www.youtube.com/watch?v={m.group(1)}"
        if probe.startswith(("http://", "https://")):
            for ie in self._ie_list():
                try:
                    if ie.suitable(probe):
                        tid = ie.get_temp_id(probe)
                        if tid:
                            res = f"{ie.ie_key().lower()}:{tid}"
                        break
                except Exception:  # noqa: BLE001
                    continue
        with self._qlock:
            self._qcache[url] = res
            if len(self._qcache) > 4096:
                self._qcache.popitem(last=False)
        return res

    def _is_youtube(self, url: str, info: MediaInfo | None = None) -> bool:
        if info is not None and info.extractor:
            return info.extractor.lower().startswith("youtube")
        return _is_youtube_host(url)

    MIRROR_FIRST_SECONDS = 15 * 60

    def _extract_sync(self, url: str, flat_playlist: bool, live_probe: bool = False) -> MediaInfo:
        from . import guard_url

        youtubemusic.reject_drm(url)
        url = youtubemusic.normalize(url)
        guard_url(url)
        youtube = _is_youtube_host(url)
        site = mirrors.site_for(url)
        if (
            site
            and self._mirror_first.get(site, 0.0) > time.monotonic()
            and not flat_playlist
            and getattr(self.cfg, "use_mirrors", True)
        ):
            # this site was blocking yt-dlp a moment ago: ask the mirrors first and skip a failing round trip
            mirror = mirrors.find_video(url)
            if mirror:
                return self._to_media_info(url, mirror)
        tmp = Path(self.cfg.downloads_dir) / f"x{uuid.uuid4().hex[:10]}"
        proxy = self._proxy_for(youtube)
        tried_fallback = False
        err: UserFacingError
        try:
            while True:
                try:
                    cookiefile = self.cookies.job_cookiefile(tmp)
                    opts = self._common_opts(youtube=youtube, proxy=proxy, cookiefile=cookiefile, url=url)
                    opts["noplaylist"] = youtube and bool(re.search(r"[?&]v=", url))  # watch?v=..&list=.. -> the video
                    opts["playlistend"] = max(1, self.cfg.playlist_max_items * 2)
                    opts["lazy_playlist"] = True
                    opts["ignore_no_formats_error"] = True  # upcoming premieres still need a wait card
                    if live_probe:
                        opts.update(
                            skip_download=True,
                            socket_timeout=15,
                            retries=0,
                            extractor_retries=0,
                            noplaylist=True,
                            playlistend=1,
                        )
                        opts.setdefault("extractor_args", {}).setdefault("youtube", {}).update(skip=["hls", "dash"])
                    if flat_playlist:
                        opts["extract_flat"] = "in_playlist"
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                    if not info:
                        raise UserFacingError("not_found", "extractor returned no info")
                    if (
                        x_status_id(url)
                        and info.get("_type") not in ("playlist", "multi_video")
                        and not info.get("is_live")
                        and info.get("live_status") not in ("is_live", "is_upcoming")
                        and not any(
                            f.get("url") and (f.get("vcodec"), f.get("acodec")) != ("none", "none")
                            for f in info.get("formats", (info,)) or ()
                        )
                    ):
                        raise UserFacingError("not_found", "No video could be found in this tweet")
                    provider_stats.record("yt-dlp", "lookup", True)
                    # A single preview/partial playlist cannot prove an Instagram /p/ carousel is complete.
                    # Only the optional provider is asked; a complete picker uses the normal album job path.
                    parsed = mirrors.instagram_code(url)
                    if getattr(self, "cobalt", None) and parsed and parsed[0] == "p":
                        try:
                            checked = mirrors.cobalt_info(self.cobalt, url)
                        except Exception:
                            checked = None
                        if checked and checked.get("_cobalt_picker"):
                            raise UserFacingError("not_found", "Instagram carousel needs album path")
                    return self._to_media_info(url, info)
                except BaseException as e:  # noqa: BLE001
                    err = map_error(e, youtube=youtube)
                    provider_stats.record("yt-dlp", "lookup", False)
                    if (
                        err.code in ("bot_check", "geo")
                        and not tried_fallback
                        and self.cfg.fallback_proxy
                        and self.cfg.fallback_proxy != proxy
                    ):
                        tried_fallback, proxy = True, self.cfg.fallback_proxy
                        log.info("extract: %s on %s, retrying via fallback proxy", err.code, url)
                        continue
                    # Instagram age wall: no mirror can see it either, skip ~15 s of mirror tries
                    mirror = None if is_age_gated(err) else self._mirror_info(url, err.code)
                    if mirror:
                        if site and err.code in ("bot_check", "login_required", "rate_limited"):
                            self._mirror_first[site] = time.monotonic() + self.MIRROR_FIRST_SECONDS
                        return self._to_media_info(url, mirror)
                    if err.code == "generic":
                        log.warning("extract failed (%s): %s", url, getattr(err, "detail", ""), exc_info=e)
                    else:
                        log.info("extract failed (%s): %s: %s", url, err.code, getattr(err, "detail", ""))
                    if err is e:
                        err = UserFacingError(err.code, getattr(err, "detail", ""))
                    break
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        raise err  # outside the except block: no __context__ -> no traceback keeping file handles alive

    def _mirror_info(self, url: str, code: str) -> dict | None:
        """yt-dlp failed with `code`: the same post from an embed-fixer mirror (X, Instagram, TikTok, Reddit)."""
        if code not in (*mirrors.CODES, "unsupported"):
            return None
        if x_status_id(url):
            found = (
                self._x_mirror_info(url) if code in _X_MIRROR_CODES and getattr(self.cfg, "use_mirrors", True) else None
            )
        else:
            found = mirrors.find_video(url) if getattr(self.cfg, "use_mirrors", True) else None
        if found is not None:
            return found
        if getattr(self, "cobalt", None) is None:
            return None
        try:
            found = mirrors.cobalt_info(self.cobalt, url)
            if found and found.get("_cobalt_picker"):
                raise UserFacingError("not_found", "cobalt picker needs album path")
            return found
        except UserFacingError as exc:
            # Keep the original specific reason; a generic extractor failure may be clarified by cobalt.
            if code in ("generic", "unsupported") or (found and found.get("_cobalt_picker")):
                raise
            log.info("cobalt fallback failed code=%s", exc.code)
            return None
        except Exception as exc:
            log.info("cobalt fallback failed (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _x_mirror_info(url: str) -> dict | None:
        """X post that yt-dlp could not read (sensitive media needs a login) -> info from fxtwitter / vxtwitter."""
        tid = x_status_id(url)
        if not tid:
            return None
        for tpl in _X_MIRRORS:
            started = time.monotonic()
            api = tpl.format(id=tid)
            try:
                status, _headers, body = mirrors.http_get(api)
                data = json.loads(body) if status == 200 else {}
                info = x_info_from_mirror(tid, url, data)
                provider_stats.record(urlparse(api).hostname, "lookup", bool(info), started)
            except Exception as e:  # noqa: BLE001
                provider_stats.record(urlparse(api).hostname, "lookup", False, started)
                log.info("x mirror %s failed: %s", urlparse(api).hostname, type(e).__name__)
                continue
            if info:
                info["_mirror"] = urlparse(api).hostname
                log.info("x post read via %s", urlparse(api).hostname)
                return info
        return None

    def _to_media_info(self, url: str, info: dict) -> MediaInfo:
        typ = info.get("_type", "video")
        thumb = info.get("thumbnail")
        if not thumb:
            th = info.get("thumbnails") or []
            if th and isinstance(th[-1], dict):
                thumb = th[-1].get("url")
        is_playlist = typ in ("playlist", "multi_video")
        entries: list[dict] = []
        heights: list[int] = []
        est: dict[int, int] = {}
        has_video = True
        if is_playlist:
            entries = _flat_entries(info, max(1, self.cfg.playlist_max_items * 2))
            if not thumb:
                for e in info.get("entries") or []:
                    if isinstance(e, dict):
                        th = e.get("thumbnails") or []
                        thumb = e.get("thumbnail") or (th[-1].get("url") if th and isinstance(th[-1], dict) else None)
                        if thumb:
                            break
                        break
        else:
            heights, has_video, est = _heights_and_sizes(info)
        live = bool(info.get("is_live")) or info.get("live_status") in ("is_live", "is_upcoming")
        extractor = info.get("extractor_key") or info.get("extractor") or "generic"
        webpage_url = info.get("webpage_url") or info.get("original_url") or url
        # The Generic extractor derives its id from the URL's last path segment, so unrelated hosts
        # collide ("…/video.mp4" -> id "video"). Key those by a hash of the page URL instead, so one
        # user cannot poison another user's cache entry (and cache hits stay correct per URL).
        if extractor.lower() == "generic":
            media_id = "u" + hashlib.sha1(webpage_url.encode()).hexdigest()[:16]
        else:
            media_id = str(info.get("id") or hashlib.sha1(url.encode()).hexdigest()[:12])
        return MediaInfo(
            url=url,
            webpage_url=webpage_url,
            extractor=extractor,
            id=media_id,
            title=info.get("title") or str(info.get("id") or url),
            uploader=info.get("uploader") or info.get("channel") or info.get("creator"),
            duration=info.get("duration"),
            thumbnail=thumb,
            is_live=live,
            is_playlist=is_playlist,
            entries=entries,
            heights=heights,
            has_video=has_video,
            size_estimates=est,
            raw=info,
        )

    async def extract(self, url: str, *, flat_playlist: bool = True) -> MediaInfo:
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            self._extract_pool, functools.partial(self._extract_sync, url, flat_playlist)
        )
        if youtubemusic.is_music_url(url):
            result.url = url
        return result

    async def probe_live(self, url: str) -> MediaInfo:
        return await asyncio.get_running_loop().run_in_executor(
            self._extract_pool, functools.partial(self._extract_sync, url, False, True)
        )

    def _search_sync(self, query: str, n: int) -> list[dict]:
        n = max(1, min(int(n), 50))
        proxy = self._proxy_for(True)
        opts = self._common_opts(youtube=True, proxy=proxy, cookiefile=None)
        opts.update(extract_flat=True, noplaylist=False, skip_download=True)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
        except BaseException as e:  # noqa: BLE001
            err = map_error(e, youtube=True)
            log.info("search failed: %s: %s", err.code, getattr(err, "detail", ""))
            raise err from None
        out = []
        for e in (info or {}).get("entries") or []:
            if not isinstance(e, dict):
                continue
            u = _first_url(e)
            if u:
                out.append(
                    {
                        "url": u,
                        "title": e.get("title") or "",
                        "duration": e.get("duration"),
                        "uploader": e.get("uploader") or e.get("channel"),
                    }
                )
        return out

    async def search(self, query: str, n: int = 8) -> list[dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._extract_pool, functools.partial(self._search_sync, query, n))

    async def direct_url(
        self,
        url: str,
        choice: Choice,
        info: MediaInfo | None,
        *,
        max_bytes: int,
        max_height: int,
        limit: int,
        extra_opts: dict | None = None,
    ) -> tuple[str | None, dict | None, str]:
        """(direct media URL, its format, reason). The URL is set only when the file this choice would download is
        ONE ready-made mp4 (no merge/convert), small enough for Telegram to fetch itself, with no cookies/auth
        headers. Offline: just runs yt-dlp's format selection on the already-extracted info."""
        if choice.kind != "video" or choice.as_document or choice.section or choice.subs or extra_opts:
            return None, None, "choice"
        if (
            info is None
            or info.is_playlist
            or info.is_live
            or not info.raw
            or time.time() - info.fetched_at > INFO_MAX_AGE
        ):
            return None, None, "no fresh info"
        if info.raw.get("_mirror") == "cobalt":
            return None, None, "cobalt requires guarded local download"
        if self._is_youtube(url, info):
            return None, None, "youtube"  # googlevideo links are locked to this server's IP
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._extract_pool,
            functools.partial(self._direct_url_sync, url, choice, info, max_bytes, max_height, limit),
        )

    def _direct_url_sync(self, url, choice, info, max_bytes, max_height, limit):
        if max_bytes:
            limit = min(limit, max_bytes) if limit else max_bytes  # never above the owner's MAX_FILESIZE_MB
        opts = self._common_opts(youtube=False, proxy=None, cookiefile=None, url=url)
        opts.update(self._build_format_opts(choice, info, max_bytes, max_height, False))
        opts.update(simulate=True, skip_download=True, noplaylist=True)
        opts.pop("postprocessors", None)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                if max_bytes:
                    self._install_size_selector(
                        ydl, min(choice.height or 99999, max_height or 99999), max_bytes, info.duration, {}, None
                    )
                res = ydl.process_ie_result(yt_dlp.YoutubeDL.sanitize_info(info.raw, True), download=False)
        except Exception as e:  # noqa: BLE001
            return None, None, f"select failed: {type(e).__name__}"
        if not res.get("requested_formats"):
            return direct_candidate(self._with_real_size(res), limit)
        # The normal pick is video + audio merged here. Many sites ALSO offer the same resolution as one mp4 with
        # sound (X, TikTok...): use that if, and only if, it is not lower quality than what we'd download.
        target = max((_res(f) for f in res["requested_formats"] if _is_vfmt(f)), default=0)
        opts["format"] = "b[protocol^=http][ext=mp4]"
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                single = ydl.process_ie_result(yt_dlp.YoutubeDL.sanitize_info(info.raw, True), download=False)
        except Exception:  # noqa: BLE001
            return None, None, "needs merge"
        if not single or _res(single) < target:
            return None, None, f"needs merge (single file {_res(single or {})}p < {target}p)"
        return direct_candidate(self._with_real_size(single), limit)

    def _with_real_size(self, f: dict) -> dict:
        """yt-dlp's size is often a guess (bitrate x duration, sometimes 10x off): ask the server (HEAD).
        Skipped when a proxy is set: the probe would otherwise show the media host this server's own address."""
        cfg = getattr(self, "cfg", None)
        if (
            f.get("filesize")
            or f.get("requested_formats")
            or any(getattr(cfg, k, None) for k in ("proxy", "youtube_proxy", "fallback_proxy", "proxy_pool"))
        ):
            return f
        u = f.get("url") or ""
        try:
            guard_url(u)
            import urllib.request

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):  # a redirect could point inside the network: don't follow
                    return None

            req = urllib.request.Request(u, method="HEAD", headers=dict(f.get("http_headers") or {}))
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=5) as r:  # noqa: S310 (checked above)
                n = int(r.headers.get("Content-Length") or 0)
        except Exception:  # noqa: BLE001
            return f
        return {**f, "filesize": n} if n > 0 else f
