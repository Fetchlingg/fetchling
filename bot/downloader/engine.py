"""The downloader and its shared worker state."""

from __future__ import annotations

import gc
import logging
import os
import shutil
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import yt_dlp

from .errors import _LOGGER
from .extract import ExtractMixin
from .fallbacks import FallbacksMixin
from .fetch import FetchMixin
from .models import Choice
from .options import OptionsMixin
from .postprocess import PostprocessMixin, guard_ytdlp_postprocessing
from .user_args import _base_opts, _get_parser

if TYPE_CHECKING:
    from ..config import Settings
    from ..cookies import CookieManager

log = logging.getLogger("bot.downloader")


class Downloader(ExtractMixin, FetchMixin, OptionsMixin, PostprocessMixin, FallbacksMixin):
    def __init__(self, cfg: "Settings", cookies: "CookieManager"):
        guard_ytdlp_postprocessing()  # yt-dlp's own ffmpeg/ffprobe calls: local media inputs only
        self.cfg = cfg
        self.cookies = cookies
        self.cobalt = None
        if getattr(cfg, "cobalt_api_url", ""):
            from ..cobalt import Client

            try:
                self.cobalt = Client(cfg.cobalt_api_url, getattr(cfg, "cobalt_api_key", ""))
            except ValueError:
                log.warning("COBALT_API_URL invalid; optional provider disabled")
        # Separate pools so a burst of slow extractions (ask-mode / search) cannot starve the
        # worker threads that running downloads depend on.
        self._mirror_first: dict[str, float] = {}  # site -> monotonic time until which mirrors are asked first
        self._dl_pool = ThreadPoolExecutor(max_workers=cfg.max_concurrent_jobs + 2, thread_name_prefix="ytdl-dl")
        self._extract_pool = ThreadPoolExecutor(
            max_workers=max(2, cfg.max_concurrent_jobs), thread_name_prefix="ytdl-ex"
        )
        self._hard_cap = max(0, cfg.download_hard_cap_mb) * 1024 * 1024
        self._ies: list | None = None
        self._ies_lock = threading.Lock()
        self._qcache: OrderedDict[str, str | None] = OrderedDict()
        self._qlock = threading.Lock()
        self._json_cache: tuple[float, dict] = (-1.0, {})
        self._json_lock = threading.Lock()
        bin_dir = Path(cfg.bin_dir)
        # FFmpegFD.available() (used for --download-sections) ignores ffmpeg_location and only looks at PATH
        if bin_dir.is_dir() and str(bin_dir).lower() not in os.environ.get("PATH", "").lower().split(os.pathsep):
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
        # The bundled bin/*.exe are Windows binaries; only trust them on Windows (a cross-platform
        # checkout may carry them). On Linux fall through to the system ffmpeg/ffprobe/aria2c on PATH.
        _win = sys.platform == "win32"
        self._ffmpeg = (
            str(bin_dir / "ffmpeg.exe")
            if _win and (bin_dir / "ffmpeg.exe").exists()
            else (shutil.which("ffmpeg") or "ffmpeg")
        )
        self._ffprobe = (
            str(bin_dir / "ffprobe.exe")
            if _win and (bin_dir / "ffprobe.exe").exists()
            else (shutil.which("ffprobe") or "ffprobe")
        )
        # Point yt-dlp's internal merge/remux at the ffmpeg we resolved, on every platform. (The old
        # code only set this when a bundled bin/ffmpeg.exe existed, so on Linux yt-dlp fell back to PATH
        # and failed to merge under a restricted PATH / systemd sandbox.)
        _fm = Path(self._ffmpeg)
        self._ffmpeg_loc = str(_fm.parent) if _fm.is_absolute() and _fm.exists() else None
        self._aria2c = (
            str(bin_dir / "aria2c.exe") if _win and (bin_dir / "aria2c.exe").exists() else shutil.which("aria2c")
        )
        threading.Thread(target=self._warm, daemon=True, name="ytdl-warm").start()

    @property
    def version(self) -> str:
        return yt_dlp.version.__version__

    def make_key(self, base_key: str, choice: Choice) -> str:
        return f"{base_key}|{choice.token()}"

    def cleanup(self, job_dir: Path) -> None:
        """rmtree; on Windows files may still be locked for a moment -> retry once now, then in the background."""
        job_dir = Path(job_dir)
        shutil.rmtree(job_dir, ignore_errors=True)
        if not job_dir.exists():
            return
        gc.collect()
        shutil.rmtree(job_dir, ignore_errors=True)
        if job_dir.exists():
            for delay in (3.0, 20.0, 120.0):
                t = threading.Timer(delay, shutil.rmtree, args=(job_dir,), kwargs={"ignore_errors": True})
                t.daemon = True
                t.start()

    def close(self) -> None:
        self._dl_pool.shutdown(wait=False, cancel_futures=True)
        self._extract_pool.shutdown(wait=False, cancel_futures=True)

    def _warm(self):
        try:
            self.quick_id("https://www.youtube.com/watch?v=jNQXAC9IVRw")
            self.quick_id("https://example.invalid/none")  # full scan -> compiles every extractor regex
            _get_parser()
            _base_opts()
            with yt_dlp.YoutubeDL({"logger": _LOGGER, "quiet": True}) as ydl:
                ydl.get_info_extractor("Youtube")
        except Exception:  # noqa: BLE001
            log.debug("warmup failed", exc_info=True)
