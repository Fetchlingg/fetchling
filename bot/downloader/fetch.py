"""Download media with yt-dlp."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.utils import DownloadCancelled

from .. import provider_stats, youtubemusic
from ..errors import UserFacingError
from ..netguard import guard_url
from .errors import map_error
from .models import (
    _NO_WINDOW,
    INFO_MAX_AGE,
    Choice,
    DownloadResult,
    MediaInfo,
    ProgressState,
    section_bounds,
)
from .options import _fsize
from .postprocess import _ThumbFetcher, pp_hardening_args
from .user_args import _FORBIDDEN_KEYS

log = logging.getLogger("bot.downloader")


class FetchMixin:
    async def download(
        self,
        url: str,
        choice: Choice,
        *,
        info: MediaInfo | None,
        max_bytes: int,
        max_height: int,
        extra_opts: dict | None,
        progress: ProgressState,
        cancel: threading.Event,
        job_dir: Path,
    ) -> DownloadResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._dl_pool,
            functools.partial(
                self._download_sync,
                url,
                choice,
                info,
                max_bytes,
                max_height,
                extra_opts,
                progress,
                cancel,
                Path(job_dir),
            ),
        )

    def _download_sync(self, url, choice, info, max_bytes, max_height, extra_opts, progress, cancel, job_dir):
        youtubemusic.reject_drm(url)
        url = youtubemusic.normalize(url)
        guard_url(url)
        job_dir.mkdir(parents=True, exist_ok=True)
        youtube = self._is_youtube(url, info)
        proxy = self._proxy_for(youtube)
        use_aria = bool(self.cfg.use_aria2c and self._aria2c and not youtube and not choice.section)
        tried_fallback = tried_noaria = False
        t0 = time.monotonic()
        err: UserFacingError
        while True:
            try:
                res = self._attempt(
                    url,
                    choice,
                    info,
                    max_bytes,
                    max_height,
                    extra_opts,
                    progress,
                    cancel,
                    job_dir,
                    youtube=youtube,
                    proxy=proxy,
                    use_aria=use_aria,
                )
                log.info(
                    "download ok %s [%s] in %.1fs, %d file(s), %d bytes",
                    url,
                    choice.token(),
                    time.monotonic() - t0,
                    len(res.files),
                    res.total_size,
                )
                return res
            except BaseException as e:  # noqa: BLE001
                err = (
                    UserFacingError("cancelled", "cancelled by user")
                    if cancel.is_set()
                    else map_error(e, youtube=youtube)
                )
                detail = getattr(err, "detail", "")
                if (
                    err.code in ("bot_check", "geo")
                    and not tried_fallback
                    and self.cfg.fallback_proxy
                    and self.cfg.fallback_proxy != proxy
                ):
                    tried_fallback, proxy = True, self.cfg.fallback_proxy
                    log.info("download: %s on %s, retrying via fallback proxy", err.code, url)
                    self._clear_dir(job_dir)
                    continue
                if err.code == "generic" and use_aria and not tried_noaria:
                    tried_noaria, use_aria = True, False
                    log.warning("download failed with aria2c, retrying with native downloader: %s", detail)
                    self._clear_dir(job_dir)
                    continue
                if err.code == "generic":
                    log.error("download failed (%s) [%s]: %s", url, choice.token(), detail, exc_info=e)
                else:
                    log.info("download failed (%s) [%s]: %s: %s", url, choice.token(), err.code, detail)
                if err is e:
                    err = UserFacingError(err.code, detail)
                break
        # raised outside the except block on purpose: no implicit __context__, so the traceback (and the open
        # file handles of aborted downloads that its frames reference) is freed immediately -> job_dir can be deleted
        raise err

    @staticmethod
    def _clear_dir(job_dir: Path):
        for p in job_dir.iterdir():
            if p.name == "cookies.txt":
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    p.unlink()

    def _attempt(
        self,
        url,
        choice,
        info,
        max_bytes,
        max_height,
        extra_opts,
        progress,
        cancel,
        job_dir,
        *,
        youtube,
        proxy,
        use_aria,
    ) -> DownloadResult:
        cookiefile = self.cookies.job_cookiefile(job_dir)
        opts = self._common_opts(youtube=youtube, proxy=proxy, cookiefile=cookiefile, url=url)
        opts.update(self._build_format_opts(choice, info, max_bytes, max_height, youtube))
        opts["noplaylist"] = True
        # aria2c can't use SOCKS proxies (it would fail, or worse, connect directly): yt-dlp's own downloader then
        if use_aria and self._aria2c and not (proxy or "").lower().startswith("socks"):
            opts["external_downloader"] = {"http": self._aria2c}
            opts["external_downloader_args"] = {
                "aria2c": ["-x16", "-s16", "-k1M", "--file-allocation=none", "--summary-interval=0", "--quiet=true"]
            }
        # user extra args (already validated by parse_user_args)
        extra = copy.copy(extra_opts) if extra_opts else {}
        user_pps = extra.pop("postprocessors", None)
        user_filter = extra.pop("match_filter", None)
        for k in _FORBIDDEN_KEYS:
            extra.pop(k, None)
        if user_pps:
            keys = {p.get("key") for p in user_pps}
            opts["postprocessors"] = [p for p in opts.get("postprocessors", []) if p.get("key") not in keys] + list(
                user_pps
            )
        opts.update(extra)

        live_rejected = threading.Event()
        size_exceeded = threading.Event()
        hard_cap = self._hard_cap

        job_state: dict[str, Any] = {}

        def match_filter(info_dict, *, incomplete=False):
            if info_dict.get("duration"):
                job_state["duration"] = info_dict["duration"]  # runs before format selection
            if info_dict.get("is_live") or info_dict.get("live_status") == "is_live":
                live_rejected.set()
                return "livestream"
            if user_filter:
                return user_filter(info_dict, incomplete=incomplete)
            return None

        thumb = _ThumbFetcher(job_dir / "_thumb_src.bin")
        files_state: dict[str, list] = {}

        def p_hook(d):
            if cancel.is_set():
                raise DownloadCancelled()
            ij = d.get("info_dict") or {}
            thumb.kick(ij)
            st = d.get("status")
            fn = d.get("filename") or d.get("tmpfilename") or ""
            if st == "downloading":
                progress.phase = "downloading"
                tb = d.get("total_bytes") or d.get("total_bytes_estimate")
                files_state[fn] = [d.get("downloaded_bytes") or 0, tb]
            elif st == "finished":
                dl = d.get("downloaded_bytes") or d.get("total_bytes") or 0
                files_state[fn] = [dl, d.get("total_bytes") or dl or None]
            else:
                return
            done = sum(v[0] for v in files_state.values())
            req = ij.get("requested_formats") or [ij]
            expected = [_fsize(f, ij.get("duration")) for f in req if isinstance(f, dict)]
            total = None
            if expected and all(expected):
                total = sum(expected)
            elif files_state and all(v[1] for v in files_state.values()) and len(files_state) >= len(req):
                total = sum(v[1] for v in files_state.values())
            if total is not None and total < done:
                total = None
            if hard_cap and done > hard_cap:  # runaway / endless stream: abort before it fills the disk
                size_exceeded.set()
                raise DownloadCancelled()
            progress.downloaded = done
            progress.total = total
            speed = d.get("speed")
            progress.speed = speed
            progress.eta = int((total - done) / speed) if (total and speed and st == "downloading") else d.get("eta")

        def pp_hook(d):
            if cancel.is_set():
                raise DownloadCancelled()
            progress.phase = "processing"
            progress.speed = None
            progress.eta = None

        opts["progress_hooks"] = [p_hook]
        opts["postprocessor_hooks"] = [pp_hook]
        opts["match_filter"] = match_filter
        opts["outtmpl"] = {"default": "%(id).60s.%(ext)s"}
        opts["paths"] = {"home": str(job_dir), "temp": str(job_dir)}
        opts["postprocessor_args"] = pp_hardening_args()  # merges, audio extraction, embeds: local media only

        poller_stop = threading.Event()
        poller = None
        if use_aria and self._aria2c:  # aria2c reports no progress to yt-dlp: watch the .part files
            poller = threading.Thread(
                target=self._poll_parts,
                args=(job_dir, progress, poller_stop, info, cancel, hard_cap, size_exceeded),
                daemon=True,
            )
            poller.start()

        fresh = info is not None and not info.is_playlist and info.raw and time.time() - info.fetched_at < INFO_MAX_AGE
        if info is not None and info.is_live:
            raise UserFacingError("live", "livestream")
        progress.phase = "starting"
        result = None
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                thumb.ydl = ydl
                if choice.kind == "video" and max_bytes and "format" not in extra:
                    self._install_size_selector(
                        ydl,
                        min(choice.height or 99999, max_height or 99999),
                        max_bytes,
                        info.duration if info is not None else None,
                        job_state,
                        section_bounds(choice.section),
                    )
                if fresh:
                    try:
                        raw = yt_dlp.YoutubeDL.sanitize_info(info.raw, True)  # deep copy w/o per-download state
                        result = (
                            self._cobalt_download(
                                ydl,
                                url,
                                choice,
                                max_bytes,
                                max_height,
                                progress,
                                cancel,
                                job_dir,
                                extra_opts=extra_opts,
                            )
                            if raw.get("_mirror") == "cobalt"
                            else ydl.process_ie_result(raw, download=True)
                        )
                    except DownloadCancelled:
                        raise
                    except Exception as e:  # noqa: BLE001
                        if cancel.is_set() or live_rejected.is_set():
                            raise
                        mapped = map_error(e, youtube=youtube)
                        if info.raw.get("_mirror") != "cobalt":
                            provider_stats.record(info.raw.get("_mirror") or "yt-dlp", "file", False)
                        if info.raw.get("_mirror") and info.raw.get("_mirror") != "cobalt" and self.cobalt:
                            self._clear_dir(job_dir)
                            result = self._cobalt_download(
                                ydl,
                                url,
                                choice,
                                max_bytes,
                                max_height,
                                progress,
                                cancel,
                                job_dir,
                                extra_opts=extra_opts,
                            )
                        elif mapped.code in (
                            "unsupported",
                            "private",
                            "drm",
                            "login_required",
                            "bot_check",
                            "geo",
                            "live",
                        ):
                            raise
                        if result is None:
                            log.info("info reuse failed (%s), re-extracting: %s", type(e).__name__, str(e)[:200])
                            self._clear_dir(job_dir)
                            files_state.clear()
                            if cookiefile is not None and not cookiefile.exists():
                                self.cookies.job_cookiefile(job_dir)
                if result is None:
                    try:
                        result = ydl.extract_info(url, download=True)
                    except DownloadCancelled:
                        raise
                    except Exception as e:  # noqa: BLE001
                        if cancel.is_set():
                            raise
                        provider_stats.record("yt-dlp", "file", False)
                        # e.g. an X sensitive post or a login-walled reel: logged-out yt-dlp sees no video
                        mirror = self._mirror_info(url, map_error(e, youtube=youtube).code)
                        if not mirror:
                            raise
                        self._clear_dir(job_dir)
                        files_state.clear()
                        try:
                            result = (
                                self._cobalt_download(
                                    ydl,
                                    url,
                                    choice,
                                    max_bytes,
                                    max_height,
                                    progress,
                                    cancel,
                                    job_dir,
                                    extra_opts=extra_opts,
                                )
                                if mirror.get("_mirror") == "cobalt"
                                else ydl.process_ie_result(mirror, download=True)
                            )
                        except Exception:
                            # A fixer may extract successfully but fail when the actual file is fetched.
                            if mirror.get("_mirror") == "cobalt" or not self.cobalt or cancel.is_set():
                                raise
                            provider_stats.record(mirror.get("_mirror") or "mirror", "file", False)
                            self._clear_dir(job_dir)
                            result = self._cobalt_download(
                                ydl,
                                url,
                                choice,
                                max_bytes,
                                max_height,
                                progress,
                                cancel,
                                job_dir,
                                extra_opts=extra_opts,
                            )
                if (
                    result and not cancel.is_set()
                ):  # thumbnail needs the live ydl (proxy/cookies); normally already done
                    first = self._walk_results(result)
                    thumb.kick(first[0] if first else result)
                    thumb.result()
        except BaseException:
            # a download aborted because it blew past the absolute disk ceiling surfaces as "too large",
            # not as the DownloadCancelled / downloader error the abort actually raised
            if size_exceeded.is_set():
                raise UserFacingError("too_large", f"exceeded hard cap of {hard_cap} bytes") from None
            raise
        finally:
            poller_stop.set()
        if cancel.is_set():
            raise DownloadCancelled()
        if live_rejected.is_set():
            raise UserFacingError("live", "livestream rejected by match filter")
        if not result:
            raise UserFacingError("generic", "yt-dlp returned no result")
        if cookiefile is not None:
            with contextlib.suppress(OSError):
                cookiefile.unlink()
        provider = result.get("_mirror") or "yt-dlp"
        try:
            final = self._finalize(result, choice, info, max_bytes, progress, cancel, job_dir, thumb)
        except Exception:
            provider_stats.record(provider, "file", False)
            raise
        provider_stats.record(provider, "file", True)
        log.info("download: provider=%s file(s)=%d bytes=%d", provider, len(final.files), final.total_size)
        return final

    @staticmethod
    def _kill_aria2c(job_dir: Path) -> None:
        """aria2c is a blocking child process of yt-dlp that never calls our hooks: kill the one working in job_dir."""
        needle = str(job_dir)
        try:
            if os.name == "nt":
                ps = (
                    "Get-CimInstance Win32_Process -Filter \"Name='aria2c.exe'\" | "
                    f"Where-Object {{ $_.CommandLine -and $_.CommandLine.Contains('{needle.replace(chr(39), chr(39) * 2)}') }} | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                    capture_output=True,
                    timeout=20,
                    creationflags=_NO_WINDOW,
                )
            else:
                # match the folder literally (pkill would read it as a pattern: brackets in a path break it)
                import signal

                for pid in os.listdir("/proc"):
                    if not pid.isdigit():
                        continue
                    try:
                        with open(f"/proc/{pid}/cmdline", "rb") as fh:
                            argv = fh.read().split(b"\0")
                    except OSError:
                        continue
                    if (
                        argv
                        and os.path.basename(argv[0]).startswith(b"aria2c")
                        and any(needle.encode() in a for a in argv[1:])
                    ):
                        try:
                            os.kill(int(pid), signal.SIGKILL)
                        except OSError:
                            pass
        except Exception as e:  # noqa: BLE001
            log.debug("could not kill aria2c: %s", e)

    @classmethod
    def _poll_parts(
        cls,
        job_dir: Path,
        progress: ProgressState,
        stop: threading.Event,
        info: MediaInfo | None,
        cancel: threading.Event,
        hard_cap: int = 0,
        size_exceeded: threading.Event | None = None,
    ):
        """aria2c reports no progress to yt-dlp: derive it from the growing .part files; honour cancellation
        and the absolute disk ceiling (aria2c never calls our progress hook, so the cap is enforced here)."""
        last, last_t = 0, time.monotonic()
        if info is not None and progress.total is None:
            ests = list(info.size_estimates.values())
            progress.total = max(ests) if ests else None
        stopping = False  # once cancelled or over the cap, keep killing: aria2c may start only later
        tick = 0
        while not stop.wait(0.5):
            tick += 1
            if stopping:
                if tick % 4 == 0:
                    cls._kill_aria2c(job_dir)
                continue
            try:
                size = sum(p.stat().st_size for p in job_dir.iterdir() if ".part" in p.name or p.suffix == ".ytdl")
            except OSError:
                size = 0
            if hard_cap and size > hard_cap:
                if size_exceeded is not None:
                    size_exceeded.set()
                stopping = True
                cls._kill_aria2c(job_dir)
                continue
            if cancel.is_set():
                stopping = True
                cls._kill_aria2c(job_dir)
                continue
            now = time.monotonic()
            if progress.phase in ("starting", "downloading") and size >= last:
                progress.phase = "downloading"
                progress.downloaded = size
                if now > last_t:
                    progress.speed = (size - last) / (now - last_t)
                if progress.total and progress.speed:
                    progress.eta = int(max(progress.total - size, 0) / progress.speed)
                last, last_t = size, now
