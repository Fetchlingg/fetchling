"""Speed-critical download engine built on yt-dlp used as a library.

Design notes (all verified against the installed yt-dlp, see report):
  * quick mode = ONE ``extract_info(url, download=True)`` call (no separate extraction);
  * "ask" mode = ``extract()`` first, then ``download(info=...)`` re-uses the extracted info via
    ``process_ie_result(sanitize_info(raw, True), download=True)`` (what ``--load-info-json`` does);
  * video is never re-encoded: H.264/AAC MP4 is preferred through ``format_sort`` and the
    merger/remux steps are stream copy (yt-dlp already adds ``-movflags +faststart`` to every ffmpeg output);
  * every failure is turned into ``UserFacingError`` (detail = raw text, for logs only).
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import gc
import hashlib
import io
import json
import logging
import optparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import warnings
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

warnings.filterwarnings("ignore", message=".*character detection dependency.*")

import yt_dlp  # noqa: E402
from yt_dlp.utils import DownloadCancelled, DownloadError, download_range_func  # noqa: E402

from .errors import UserFacingError, is_age_gated  # noqa: E402
from . import mirrors, youtubemusic, provider_stats  # noqa: E402
from .netguard import _ip_is_public, guard_url  # noqa: E402,F401  (re-exported: photos, tests)

if TYPE_CHECKING:  # pragma: no cover
    from .config import Settings
    from .cookies import CookieManager

log = logging.getLogger(__name__)

INFO_MAX_AGE = 600  # seconds an extracted info dict may be re-used by download()
THUMB_MAX_PX = 320
THUMB_DEMUXERS = ("image2,jpeg_pipe,png_pipe,webp_pipe,gif,gif_pipe,bmp_pipe,tiff_pipe,"
                  "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,mpegts")
THUMB_MAX_BYTES = 200 * 1024
AUDIO_FORMATS = ("m4a", "mp3", "opus", "flac")
AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".flac", ".ogg", ".aac", ".wav", ".mka", ".weba", ".wma", ".oga"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".ts", ".3gp", ".wmv", ".mpg", ".mpeg"}
MP4_OK_EXTS = {".mp4", ".m4v", ".mov"}
SB_CATEGORIES = {"sponsor", "selfpromo", "interaction"}
_YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "youtubekids.com")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# =============================================================================== Choice
def _b36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return "".join(reversed(out))


def parse_time(s: str) -> float:
    """'90', '1:30', '1:02:03.5', '1m30s', '90.5' -> seconds."""
    s = s.strip().lower()
    if not s:
        raise ValueError("empty time")
    if ":" in s:
        parts = s.split(":")
        if len(parts) > 3:
            raise ValueError("bad time")
        total = 0.0
        for p in parts:
            total = total * 60 + float(p)
        return total
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s?)?", s)
    if m and any(m.groups()):
        h, mi, se = (float(x) if x else 0.0 for x in m.groups())
        return h * 3600 + mi * 60 + se
    return float(s)


def _canon_time(x: float) -> str:
    return f"{round(x * 10) / 10:.1f}".rstrip("0").rstrip(".") if x else "0"


def normalize_section(text: str) -> str:
    """'1:30-2:45' / '90-165' / '60-' -> canonical 'START-END' seconds string (0.1 s precision). '' stays ''."""
    text = (text or "").strip().lstrip("*")
    if not text:
        return ""
    m = re.fullmatch(r"([^-\s]+)\s*-\s*([^-\s]*)", text)
    if not m:
        raise ValueError(f"bad section: {text!r}")
    start = parse_time(m.group(1))
    end = parse_time(m.group(2)) if m.group(2) else None
    if start < 0 or (end is not None and end <= start):
        raise ValueError(f"bad section: {text!r}")
    if end is not None and end > 400 * 3600 or start > 400 * 3600:
        raise ValueError("section too long")
    return f"{_canon_time(start)}-{_canon_time(end) if end is not None else ''}"


def section_bounds(section: str) -> tuple[float, float] | None:
    """canonical section -> (start, end) with end=inf if open ended."""
    if not section:
        return None
    a, _, b = section.partition("-")
    return float(a), (float(b) if b else float("inf"))


_TOKEN_RE = re.compile(
    r"^(?:v(?P<h>\d{1,5})|a\.(?P<af>[a-z0-9]{3,5}))"
    r"(?P<flags>(?:\.(?:d|sb|s|k))*)"
    r"(?:\.al=(?P<al>[A-Za-z0-9-]{1,12}))?"
    r"(?:\.c=(?P<c>avc|av1|vp9))?"
    r"(?:\.sl=(?P<sl>[a-z0-9+-]{1,24}))?"
    r"(?:\.(?:t=(?P<t>[0-9]+(?:\.[0-9])?-(?:[0-9]+(?:\.[0-9])?)?)|T=(?P<T>[0-9a-z]+-[0-9a-z]*)))?"
    r"(?:\.x=(?P<x>[0-9a-f]{1,10}))?$"
)


@dataclass(frozen=True)
class Choice:
    kind: str                    # "video" | "audio"
    height: int = 0              # video only; 0 = best available (subject to caps)
    audio_fmt: str = "m4a"       # audio only: m4a | mp3 | opus | flac
    as_document: bool = False
    sponsorblock: bool = False   # YouTube only, ignored elsewhere
    subs: bool = False           # embed subtitles (en + original) into mp4
    section: str = ""            # "" or "START-END" seconds (0.1 s precision)
    extra: str = ""              # sha1[:10] of normalized extra user args
    alang: str = ""              # audio language (dubbed track), "" = the original
    codec: str = ""              # video only: "" | avc | av1 | vp9 (a preference, falls back)
    mkv: bool = False            # video only: every audio language + subtitles in one MKV
    slangs: str = ""             # subtitle languages, "en+nl" ("" = English + the original)

    def __post_init__(self):
        if self.kind not in ("video", "audio"):
            raise ValueError(f"bad kind {self.kind!r}")
        if not isinstance(self.height, int) or not 0 <= self.height <= 99999:
            raise ValueError("bad height")
        if self.audio_fmt not in AUDIO_FORMATS:
            raise ValueError(f"bad audio format {self.audio_fmt!r}")
        if self.extra and not re.fullmatch(r"[0-9a-f]{1,10}", self.extra):
            raise ValueError("bad extra digest")
        if self.alang and not re.fullmatch(r"[A-Za-z0-9-]{1,12}", self.alang):
            raise ValueError("bad audio language")
        if self.codec not in ("", "avc", "av1", "vp9"):
            raise ValueError("bad codec")
        if self.slangs and not re.fullmatch(r"[a-z0-9-]{1,10}(?:\+[a-z0-9-]{1,10}){0,3}", self.slangs):
            raise ValueError("bad subtitle languages")
        object.__setattr__(self, "section", normalize_section(self.section))
        if self.kind == "video":  # keep equality stable: audio_fmt is meaningless for video
            object.__setattr__(self, "audio_fmt", "m4a")
        else:
            object.__setattr__(self, "height", 0)
            object.__setattr__(self, "codec", "")
            object.__setattr__(self, "mkv", False)
        if not self.subs and not self.mkv:
            object.__setattr__(self, "slangs", "")

    def token(self) -> str:
        parts = [f"v{self.height}"] if self.kind == "video" else ["a", self.audio_fmt]
        if self.as_document:
            parts.append("d")
        if self.sponsorblock:
            parts.append("sb")
        if self.subs:
            parts.append("s")
        if self.mkv:
            parts.append("k")
        opt = ""
        if self.alang:
            opt += f".al={self.alang}"
        if self.codec:
            opt += f".c={self.codec}"
        if self.slangs:
            opt += f".sl={self.slangs}"
        parts[-1] += opt
        tail = ""
        if self.section:
            tail += f".t={self.section}"
        if self.extra:
            tail += f".x={self.extra}"
        tok = ".".join(parts) + tail
        if len(tok) > 40 and self.section:  # compact base36 deciseconds form, always <= 40
            a, b = section_bounds(self.section)  # type: ignore[misc]
            comp = f"{_b36(round(a * 10))}-{_b36(round(b * 10)) if b != float('inf') else ''}"
            tok = ".".join(parts) + f".T={comp}" + (f".x={self.extra}" if self.extra else "")
        if len(tok) > 64:
            raise ValueError("choice too long")
        return tok

    @staticmethod
    def parse(token: str) -> "Choice":
        if not isinstance(token, str) or len(token) > 80:
            raise ValueError("bad token")
        m = _TOKEN_RE.match(token)
        if not m:
            raise ValueError(f"bad token {token!r}")
        flags = [f for f in m.group("flags").split(".") if f]
        section = ""
        if m.group("t"):
            section = m.group("t")
        elif m.group("T"):
            a, _, b = m.group("T").partition("-")
            section = f"{int(a, 36) / 10}-{int(b, 36) / 10 if b else ''}"
        kw: dict[str, Any] = dict(
            as_document="d" in flags, sponsorblock="sb" in flags, subs="s" in flags, mkv="k" in flags,
            section=section, extra=m.group("x") or "", alang=m.group("al") or "", codec=m.group("c") or "",
            slangs=m.group("sl") or "",
        )
        if m.group("h") is not None:
            return Choice("video", height=int(m.group("h")), **kw)
        return Choice("audio", audio_fmt=m.group("af"), **kw)


def extra_digest(normalized: str) -> str:
    """Choice.extra value for a normalized extra-args string returned by parse_user_args()."""
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:10] if normalized else ""


# =============================================================================== data classes
@dataclass
class MediaInfo:
    url: str
    webpage_url: str
    extractor: str
    id: str
    title: str
    uploader: str | None
    duration: float | None
    thumbnail: str | None
    is_live: bool
    is_playlist: bool
    entries: list[dict]
    heights: list[int]
    has_video: bool
    size_estimates: dict[int, int]
    raw: dict
    fetched_at: float = field(default_factory=time.time)

    @property
    def base_key(self) -> str:
        return f"{self.extractor.lower()}:{self.id}"

    @property
    def feature_flags(self) -> dict:
        from .chapters import chapters
        from .transcripts import languages
        return {'chapters': bool(chapters(self.raw, self.duration)),
                'transcript': bool(languages(self.raw))}


@dataclass
class ProgressState:
    phase: str = "starting"
    downloaded: int = 0
    total: int | None = None
    speed: float | None = None
    eta: int | None = None
    item_index: int = 0
    item_count: int = 0


@dataclass
class DownloadResult:
    files: list[Path]
    kind: str
    title: str
    duration: int | None
    width: int | None
    height: int | None
    performer: str | None
    thumb: Path | None
    total_size: int


# =============================================================================== error mapping
def _msg_of(exc: BaseException) -> str:
    msg = str(exc)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    cause = getattr(exc, "exc_info", None)
    if cause and cause[1] is not None and str(cause[1]) not in msg:
        msg += " | " + str(cause[1])
    return msg.strip()


def map_error(exc: BaseException, *, youtube: bool = False) -> UserFacingError:
    """yt-dlp / OS exception -> UserFacingError (heuristics on the message, case-insensitive)."""
    if isinstance(exc, UserFacingError):
        return exc
    if isinstance(exc, DownloadCancelled):
        return UserFacingError("cancelled", "download cancelled")
    msg = _msg_of(exc)
    low = msg.lower()
    unwrapped = exc.exc_info[1] if isinstance(exc, DownloadError) and exc.exc_info else exc
    detail = msg

    def has(*needles: str) -> bool:
        return any(n in low for n in needles)

    if isinstance(unwrapped, yt_dlp.utils.UnsupportedError) or has("unsupported url", "no suitable extractor"):
        code = "unsupported"
    elif has("drm"):
        code = "drm"
    elif has("not a bot", "confirm you", "confirm that you"):
        code = "bot_check" if "age" not in low.split("confirm")[-1][:30] else "login_required"
    elif has("private video", "this video is private", "is a private", "video is private"):
        code = "private"
    elif isinstance(unwrapped, yt_dlp.utils.GeoRestrictedError) or has(
        "geo restrict", "geo-restrict", "not available in your country", "in your country",
        "from your location", "not available in your region", "geographic",
    ):
        code = "geo"
    elif has("larger than max-filesize", "file is larger than"):
        code = "too_large"
    elif has("sign in", "log in", "login", "cookies", "members-only", "members only", "age-restricted",
             "age restricted", "authentication", "requires payment", "join this channel",
             "isn't available to everyone", "can't be seen by certain audiences", "inappropriate for some users"):
        code = "login_required"
    elif has("empty media response", "ip address is blocked", "challenge_required"):
        code = "bot_check"
    elif has("http error 429", "too many requests", "429"):
        code = "bot_check" if youtube else "rate_limited"
    elif has("is live", "live event will begin", "live stream", "premiere", "livestream", "will begin in"):
        code = "live"
    elif has("timed out", "timeout"):
        code = "timeout"
    elif has("404", "not found", "unavailable", "removed", "deleted", "does not exist", "no longer available",
             "terminated", "no video formats", "no video could be found", "no media found",
             "no video in this post"):
        code = "not_found"
    else:
        code = "generic"
    return UserFacingError(code, detail)


class _YtdlpLogger:
    """Adapter: yt-dlp logger protocol -> stdlib logging (never prints)."""

    _progress_re = re.compile(r"^\r?\[download\]\s+[\d.]+%")

    def debug(self, msg):
        if self._progress_re.match(msg):
            return
        log.debug("%s", msg)

    def info(self, msg):
        log.debug("%s", msg)

    # "[youtube] dQw4w9WgXcQ: Sign in..." -> "[youtube] Sign in...": the item id says what was downloaded
    _id_re = re.compile(r"^((?:ERROR: |WARNING: )?\[[^\]]+\])\s*[^\s:]+:\s*")
    _path_re = re.compile(r"(?<![:\w/.])(?:[A-Za-z]:)?[\\/](?:[^\\/\n\"']*[\\/])+[^\\/\n\"']*")   # a path, to the line end

    def _clean(self, msg) -> str:
        return self._path_re.sub("<file>", self._id_re.sub(r"\1 ", str(msg)))[:500]

    def warning(self, msg):
        log.warning("%s", self._clean(msg))

    def error(self, msg):
        log.error("%s", self._clean(msg))


_LOGGER = _YtdlpLogger()


# =============================================================================== user args
_ALLOWED_DESTS = frozenset({
    "format", "format_sort", "format_sort_force", "extractaudio", "audioformat", "audioquality",
    "remuxvideo", "merge_output_format", "download_ranges", "sponsorblock_remove", "sponsorblock_mark",
    "no_sponsorblock", "embedsubtitles", "writesubtitles", "writeautomaticsub", "subtitleslangs",
    "subtitlesformat", "addchapters", "embedthumbnail", "addmetadata", "playlist_items", "playliststart",
    "playlistend", "noplaylist", "writethumbnail", "convertthumbnails", "prefer_free_formats",
})
# Never accepted, not even from admins: they are stripped (admin) / rejected (others)
_NEVER_DESTS = frozenset({
    "outtmpl", "paths", "exec_cmd", "exec_before_dl_cmd", "config_locations", "ignoreconfig", "batchfile",
    "cookiefile", "cookiesfrombrowser", "plugin_dirs", "load_info_filename", "print_to_file", "cachedir",
    "rm_cachedir", "update_self", "print_help", "ffmpeg_location", "download_archive", "add_postprocessors",
    "external_downloader", "external_downloader_args", "netrc_cmd", "usenetrc", "netrc_location",
    "enable_file_urls", "load_pages", "write_pages", "dump_intermediate_pages", "dump_single_json", "dumpjson",
    "print_json", "forceprint", "simulate", "skip_download", "extract_flat", "test", "listformats",
    "listformats_table", "list_thumbnails", "listsubtitles", "list_extractors", "list_extractor_descriptions",
    "list_impersonate_targets", "ap_list_mso", "getdescription", "getduration", "getfilename", "getformat",
    "getid", "getthumbnail", "gettitle", "geturl", "consoletitle", "bidi_workaround", "quiet", "verbose",
    "progress_template", "progress_with_newline", "noprogress", "client_certificate", "client_certificate_key",
    "client_certificate_password", "username", "password", "twofactor", "videopassword", "ap_username",
    "ap_password", "ap_mso", "remote_components", "js_runtimes", "max_downloads", "break_on_existing",
    "break_per_url", "writeinfojson", "writedesktoplink", "writelink", "writeurllink", "writewebloclink",
    "xattrs", "debug_printtraffic", "color",
})
_FORBIDDEN_KEYS = frozenset({
    "outtmpl", "paths", "cookiefile", "cookiesfrombrowser", "ffmpeg_location", "plugin_dirs", "logger",
    "progress_hooks", "postprocessor_hooks", "load_info_filename", "batchfile", "download_archive", "cachedir",
    "external_downloader", "external_downloader_args", "netrc_cmd", "usenetrc", "netrc_location",
    "enable_file_urls", "forceprint", "print_to_file", "simulate", "skip_download", "listformats",
    "list_thumbnails", "listsubtitles", "dump_single_json", "dumpjson", "print_json", "js_runtimes",
    "remote_components", "exec_cmd", "exec_before_dl_cmd", "extract_flat", "quiet", "verbose", "noprogress",
    "writeinfojson", "color", "max_downloads", "break_on_existing",
})
_FORBIDDEN_PP_KEYS = frozenset({"Exec", "ExecAfterDownload"})

_parser_lock = threading.Lock()
_parser_cache: dict[str, Any] = {}


def _get_parser():
    with _parser_lock:
        if "parser" not in _parser_cache:
            from yt_dlp.options import create_parser
            _parser_cache["parser"] = create_parser()
        return _parser_cache["parser"]


def _base_opts() -> dict:
    with _parser_lock:
        if "base" not in _parser_cache:
            _parser_cache["base"] = yt_dlp.parse_options([]).ydl_opts
        return _parser_cache["base"]


def _bad(detail: str) -> UserFacingError:
    return UserFacingError("bad_args", detail)


_SAFE_SECTION_RE = re.compile(r"\*?\d[\d:.]*-\d[\d:.]*")


def _reject_regex_dos(toks: list[str]) -> None:
    """Non-admin guard: block regex-match format filters (``~=``) and chapter-name regexes in
    ``--download-sections``. Both feed user text straight into ``re`` inside yt-dlp, where a crafted
    pattern causes catastrophic backtracking that pins a CPU core (Python's ``re`` holds the GIL).
    Time ranges (what /cut and normal clipping use) stay allowed."""
    i = 0
    while i < len(toks):
        t = toks[i]
        if "~=" in t:
            raise _bad("regex filters (~=) are not allowed")
        name, eq, val = t.partition("=")
        if name == "--download-sections":
            value = (val if eq else (toks[i + 1] if i + 1 < len(toks) else "")).strip()
            if not _SAFE_SECTION_RE.fullmatch(value):
                raise _bad("only time ranges like *1:30-2:45 are allowed for --download-sections")
        i += 1


def _filter_argv(toks: list[str], admin: bool) -> list[str]:
    """Walk the tokens with the real optparse parser: classify each option by its dest, enforce allowlist."""
    parser = _get_parser()
    kept: list[str] = []
    i, n = 0, len(toks)

    def check(opt, flag: str) -> bool:
        """True -> keep, False -> strip. Raises on rejected."""
        dest = opt.dest
        if admin:
            return dest not in _NEVER_DESTS
        if dest in _ALLOWED_DESTS:
            return True
        raise _bad(f"option not allowed: {flag}")

    def nvals(opt) -> int:
        return (opt.nargs if opt.nargs is not None else 1) if opt.takes_value() else 0

    while i < n:
        tok = toks[i]
        if tok == "--" or not tok.startswith("-") or tok == "-":
            raise _bad(f"unexpected argument: {tok}")
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            opt = parser.get_option(name)
            if opt is None:
                raise _bad(f"unknown option: {name}")
            k = nvals(opt)
            if eq:
                if k != 1:
                    raise _bad(f"option {name} does not take a single value")
                vals, j = [val], i + 1
            else:
                vals, j = toks[i + 1:i + 1 + k], i + 1 + k
                if len(vals) < k:
                    raise _bad(f"option {name} needs {k} value(s)")
            if check(opt, name):
                kept.append(tok if eq else name)
                kept.extend([] if eq else vals)
            i = j
            continue
        # short option cluster, e.g. -x or -xf bestaudio or -fbestaudio
        pos, cluster, j = 1, tok, i + 1
        while pos < len(cluster):
            flag = "-" + cluster[pos]
            opt = parser.get_option(flag)
            if opt is None:
                raise _bad(f"unknown option: {flag}")
            k = nvals(opt)
            if k == 0:
                if check(opt, flag):
                    kept.append(flag)
                pos += 1
                continue
            rest = cluster[pos + 1:]
            if k == 1 and rest:
                vals = [rest]
            else:
                vals = ([rest] if rest else []) + toks[j:j + k - (1 if rest else 0)]
                j += k - (1 if rest else 0)
                if len(vals) < k:
                    raise _bad(f"option {flag} needs {k} value(s)")
            if check(opt, flag):
                kept.append(flag)
                kept.extend(vals)
            break
        i = j
    return kept


def parse_user_args(argstr: str, admin: bool) -> tuple[dict, str]:
    """Parse yt-dlp CLI-style flags into a ydl_opts delta (only what the user specified).

    Non-admins: allowlist (see _ALLOWED_DESTS). Admins: everything except path/exec/config/batch/cookie/plugin
    and other dangerous or informational options, which are silently stripped.
    Returns (ydl_opts_delta, normalized_string). Raises UserFacingError('bad_args').
    """
    argstr = (argstr or "").strip()
    if not argstr:
        return {}, ""
    try:
        toks = shlex.split(argstr, posix=True)
    except ValueError as e:
        raise _bad(f"cannot parse arguments: {e}") from None
    if len(toks) > 60:
        raise _bad("too many arguments")
    if not admin:
        _reject_regex_dos(toks)
    kept = _filter_argv(toks, admin)
    if not kept:
        return {}, ""
    errbuf = io.StringIO()
    try:
        with contextlib.redirect_stderr(errbuf), contextlib.redirect_stdout(io.StringIO()):
            parsed = yt_dlp.parse_options(kept)
    except (SystemExit, optparse.OptParseError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise _bad(f"{type(e).__name__}: {errbuf.getvalue().strip() or e}") from None
    except Exception as e:  # noqa: BLE001
        raise _bad(f"{type(e).__name__}: {e}") from None
    base = _base_opts()
    delta: dict[str, Any] = {}
    for k, v in parsed.ydl_opts.items():
        if k in _FORBIDDEN_KEYS:
            continue
        if k not in base or base[k] != v:
            if k == "postprocessors":
                pps = [p for p in v if p not in base.get("postprocessors", []) and p.get("key") not in _FORBIDDEN_PP_KEYS]
                if pps:
                    delta[k] = pps
            else:
                delta[k] = v
    if parsed.urls:
        raise _bad("unexpected URL in arguments")
    return delta, shlex.join(kept)


# =============================================================================== helpers
def _is_reddit_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "redd.it" or host == "reddit.com" or host.endswith((".reddit.com", ".redd.it"))


def _chrome_impersonate_target():
    """yt-dlp ImpersonateTarget for Chrome, or None when curl_cffi (or this yt-dlp's API) is unavailable."""
    try:
        import curl_cffi  # noqa: F401
        from yt_dlp.networking.impersonate import ImpersonateTarget
        return ImpersonateTarget.from_str("chrome")
    except Exception:  # noqa: BLE001
        return None


def _is_youtube_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in _YT_HOSTS)


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


LOCAL_DEMUXERS = ("mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,ogg,wav,flac,aac,avi,mpeg,mpegvideo,mpegts,gif,"
                  "aiff,asf,flv,amr,image2,jpeg_pipe,png_pipe,webp_pipe,gif_pipe,bmp_pipe,tiff_pipe")


# yt-dlp's own steps also read subtitle files (embedding) next to the media
PP_DEMUXERS = LOCAL_DEMUXERS + ",srt,webvtt,ass,lrc,ffmetadata"
# steps that feed ffmpeg a concat list yt-dlp wrote itself; the files in that list are still checked
_PP_CONCAT = frozenset({"concat", "modifychapters"})


def pp_hardening_args() -> dict[str, list[str]]:
    """postprocessor_args for every yt-dlp ffmpeg step: inputs must be local media files. yt-dlp only reads
    "<step>+ffmpeg_i" keys (a bare "ffmpeg_i" never reaches the merger), so name every step."""
    from yt_dlp import postprocessor as ppmod
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    out: dict[str, list[str]] = {}
    for name in dir(ppmod):
        cls = getattr(ppmod, name)
        if not (isinstance(cls, type) and issubclass(cls, FFmpegPostProcessor)) or cls is FFmpegPostProcessor:
            continue
        key = cls.pp_key().lower()
        if key in _PP_CONCAT:
            prot = ["-protocol_whitelist", "file"]
            out[f"{key}+ffmpeg_i"] = prot
        else:
            out[f"{key}+ffmpeg_i"] = ["-protocol_whitelist", "file", "-format_whitelist", PP_DEMUXERS]
        out[f"{key}+ffprobe_i"] = ["-protocol_whitelist", "file", "-format_whitelist", PP_DEMUXERS]
    return out


def harden_ytdlp_command(cmd: list) -> list:
    """Every ffmpeg / ffprobe command yt-dlp's post-processing runs (merges, audio extraction, its own codec
    and metadata probes): inputs may only be local media files. Concat lists yt-dlp wrote itself keep the
    concat demuxer but still read local files only."""
    if not cmd:
        return cmd
    exe = os.path.basename(str(cmd[0])).lower()
    if exe.startswith("ffprobe"):
        if "-protocol_whitelist" in cmd:
            return cmd
        return [cmd[0], "-protocol_whitelist", "file", "-format_whitelist", PP_DEMUXERS, *cmd[1:]]
    if not exe.startswith("ffmpeg"):
        return cmd
    out: list = []
    for i, arg in enumerate(cmd):
        if arg == "-i" and i > 0 and "-protocol_whitelist" not in cmd[max(0, i - 6):i]:
            concat = "concat" in cmd[max(0, i - 6):i]   # "-f concat" before this input
            out += ["-protocol_whitelist", "file"] + ([] if concat else ["-format_whitelist", PP_DEMUXERS])
        out.append(arg)
    return out


_YTDLP_GUARDED = False


def guard_ytdlp_postprocessing() -> None:
    """Route yt-dlp's ffmpeg/ffprobe calls through harden_ytdlp_command (they build some commands themselves
    and ignore postprocessor_args, e.g. the audio codec probe)."""
    global _YTDLP_GUARDED
    if _YTDLP_GUARDED:
        return
    import yt_dlp.postprocessor.ffmpeg as ffm
    base = ffm.Popen

    class GuardedPopen(base):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **k):
            if isinstance(args, (list, tuple)):
                args = harden_ytdlp_command(list(args))
            super().__init__(args, *a, **k)

    ffm.Popen = GuardedPopen
    _YTDLP_GUARDED = True


def harden_inputs(cmd: list[str], demuxers: str = LOCAL_DEMUXERS) -> list[str]:
    """Downloaded files are untrusted: every ffmpeg input may only be a local media file, never a playlist,
    concat list or network address that would make ffmpeg open other files or hosts."""
    out: list[str] = []
    for i, arg in enumerate(cmd):
        if arg == "-i" and i > 0 and "-protocol_whitelist" not in cmd[max(0, i - 4):i]:
            out += ["-protocol_whitelist", "file", "-format_whitelist", demuxers]
        out.append(arg)
    return out


def _run_ffmpeg(cmd: list[str], cancel: threading.Event | None, timeout: float = 3600) -> tuple[int, str]:
    """Run a subprocess polling for cancellation. Returns (returncode, stderr tail)."""
    cmd = harden_inputs(cmd)
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                             creationflags=_NO_WINDOW)
        t0 = time.monotonic()
        try:
            while True:
                try:
                    p.wait(timeout=0.15)
                    break
                except subprocess.TimeoutExpired:
                    if cancel is not None and cancel.is_set():
                        p.kill()
                        p.wait()
                        raise DownloadCancelled() from None
                    if time.monotonic() - t0 > timeout:
                        p.kill()
                        p.wait()
                        raise UserFacingError("timeout", f"{cmd[0]} timed out") from None
        except BaseException:
            if p.poll() is None:
                p.kill()
            raise
        err.seek(0)
        tail = err.read()[-2000:].decode("utf-8", "replace")
        return p.returncode, tail


def _fsize(f: dict, duration: float | None) -> int | None:
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return int(s)
    tbr = f.get("tbr") or ((f.get("vbr") or 0) + (f.get("abr") or 0))
    if tbr and duration:
        return int(tbr * 125 * duration)  # kbit/s -> bytes
    return None


_DIRECT_BAD_HEADERS = ("cookie", "authorization")


def direct_candidate(res: dict | None, limit: int) -> tuple[str | None, dict | None, str]:
    """Given yt-dlp's selected result, (url, format, reason) if Telegram could fetch the file as-is."""
    if not res:
        return None, None, "no result"
    if res.get("requested_formats"):
        return None, None, "needs merge"
    f = res
    u = f.get("url") or ""
    if f.get("protocol") not in ("http", "https") or not u.startswith("https://"):
        return None, None, f"protocol {f.get('protocol')}"
    if (f.get("ext") or "").lower() != "mp4":
        return None, None, f"ext {f.get('ext')}"
    if f.get("vcodec") == "none" or f.get("acodec") == "none":
        return None, None, "no audio or no video"
    vc = (f.get("vcodec") or "").lower()
    if vc and not vc.startswith(("avc", "h264", "hvc", "hev", "h265")):
        return None, None, f"codec {vc}"  # Telegram plays H.264 everywhere; others may not stream
    headers = {k.lower() for k in (f.get("http_headers") or {})}
    if any(h in headers for h in _DIRECT_BAD_HEADERS) or f.get("cookies"):
        return None, None, "needs cookies"
    size = int(f.get("filesize") or 0)   # an estimate (bitrate x duration) can be far off: exact sizes only
    if not size:
        return None, None, "size not exact"
    if size > limit:
        return None, None, f"too big ({size})"
    try:
        guard_url(u)
    except UserFacingError:
        return None, None, "non-public host"
    return u, f, "ok"


def _is_vfmt(f: dict) -> bool:
    if f.get("vcodec") == "none":
        return False
    return bool(f.get("height") or f.get("width") or f.get("vcodec") or f".{f.get('ext') or ''}".lower() in VIDEO_EXTS)


def _is_afmt_only(f: dict) -> bool:
    return f.get("vcodec") == "none" and f.get("acodec") != "none"


def _res(f: dict) -> int:
    """A format's resolution class: the SHORT side (what "1080p" means for a vertical 1080x1920 reel too).

    This matches yt-dlp's ``res`` sort field (min of width/height), which is what ``format_sort res:N`` caps.
    Using the raw height here made vertical videos offer "1440p"/"1080p" buttons that all resolved to the
    same file, so picking a quality appeared to do nothing."""
    h, w = f.get("height"), f.get("width")
    try:
        if h and w:
            return int(min(int(h), int(w)))
        return int(h or 0)
    except (TypeError, ValueError):
        return 0


def _heights_and_sizes(info: dict) -> tuple[list[int], bool, dict[int, int]]:
    """(resolutions, has_video, size estimates per resolution). Resolutions are short-side values (see _res)."""
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    duration = info.get("duration")
    vf = [f for f in formats if _is_vfmt(f) and _res(f)]
    heights = sorted({_res(f) for f in vf}, reverse=True)
    has_video = bool(vf) or any(_is_vfmt(f) for f in formats) or (
        not formats and (info.get("vcodec") not in (None, "none") or bool(info.get("height"))
                         or f".{info.get('ext', '')}" in VIDEO_EXTS))
    if not heights and _res(info):
        heights = [_res(info)]
    audio = [f for f in formats if _is_afmt_only(f)]
    best_a = None
    if audio:
        best_a = max(audio, key=lambda f: (str(f.get("acodec", "")).startswith("mp4a"), f.get("abr") or f.get("tbr") or 0))
    a_size = (_fsize(best_a, duration) or 0) if best_a else 0
    est: dict[int, int] = {}
    for h in heights:
        cands = [f for f in vf if _res(f) == h]
        best = max(cands, key=lambda f: (
            str(f.get("vcodec", "")).startswith(("avc1", "h264")), f.get("ext") == "mp4",
            bool(f.get("filesize") or f.get("filesize_approx")), f.get("tbr") or 0))
        v = _fsize(best, duration)
        if v is None:
            continue
        est[h] = v + (0 if best.get("acodec") not in (None, "none") else a_size)
    return heights, has_video, est


def _pick_height(heights: list[int], est: dict[int, int], cap: int, max_bytes: int) -> int | None:
    """Largest height <= cap whose estimated size fits max_bytes (unknown size counts as fitting); the lowest
    available one when nothing fits. None = no opinion (no limit / no heights / everything is above the cap)."""
    if not max_bytes or not heights:
        return None
    cands = [h for h in sorted(heights, reverse=True) if h <= cap]
    if not cands:
        return None
    for h in cands:
        e = est.get(h)
        if e is None or e <= max_bytes * 0.95:
            return h
    return cands[-1]


def _moov_first(path: Path) -> bool:
    """True if the mp4/mov 'moov' atom precedes 'mdat' (streamable); cheap: walks only the top-level boxes."""
    try:
        with open(path, "rb") as f:
            pos = 0
            for _ in range(64):
                hdr = f.read(8)
                if len(hdr) < 8:
                    return True
                size, typ = int.from_bytes(hdr[:4], "big"), hdr[4:8]
                if typ == b"moov":
                    return True
                if typ == b"mdat":
                    return False
                if size == 1:
                    size = int.from_bytes(f.read(8), "big")
                elif size == 0:
                    return True
                if size < 8:
                    return True
                pos += size
                f.seek(pos)
    except OSError:
        pass
    return True


def _first_url(e: dict) -> str | None:
    u = e.get("url") or e.get("webpage_url")
    if u and u.startswith(("http://", "https://")):
        return u
    ie = (e.get("ie_key") or "").lower()
    if ie == "youtube" and e.get("id"):
        return f"https://www.youtube.com/watch?v={e['id']}"
    return u


# ----------------------------------------------------------------------------- X/Twitter without a login
# X hides sensitive (NSFW) posts from logged-out visitors, so yt-dlp says "No video could be found". The public
# fxtwitter / vxtwitter APIs (the embed fixers) still return the post's video files; they only ever see the post id.
_X_HOSTS = ("x.com", "twitter.com")
_X_STATUS = re.compile(r"/status(?:es)?/(\d{5,25})")
_X_MIRROR_CODES = ("not_found", "login_required", "rate_limited", "generic")
_X_MIRRORS = ("https://api.fxtwitter.com/status/{id}", "https://api.vxtwitter.com/Twitter/status/{id}")


def x_status_id(url: str) -> str | None:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in _X_HOSTS):
        return None
    m = _X_STATUS.search(p.path or "")
    return m.group(1) if m else None


def _twimg(u: Any) -> bool:
    if not isinstance(u, str) or not u.startswith("https://"):
        return False
    host = (urlparse(u).hostname or "").lower()
    return host == "twimg.com" or host.endswith(".twimg.com")


def x_info_from_mirror(tid: str, url: str, data: dict) -> dict | None:
    """fxtwitter / vxtwitter JSON -> a yt-dlp style info dict (single video or a list of videos)."""
    if not isinstance(data, dict):
        return None
    vids: list[dict] = []
    if isinstance(data.get("tweet"), dict):  # fxtwitter
        t = data["tweet"]
        author = t.get("author") or {}
        name, handle, text = author.get("name"), author.get("screen_name"), t.get("text") or ""
        # A video-only preview would silently drop the photos of a mixed post.
        if any(isinstance(m, dict) and m.get("type") == "photo" for m in (t.get("media") or {}).get("all") or []):
            return None  # use the complete album path
        for v in ((t.get("media") or {}).get("videos") or []):
            if not isinstance(v, dict) or v.get("type") not in ("video", "gif"):
                continue
            variants = [(f.get("url"), f.get("bitrate")) for f in (v.get("formats") or [])
                        if isinstance(f, dict) and f.get("container") == "mp4"]
            vids.append({"url": v.get("url"), "variants": variants or [(v.get("url"), None)],
                         "w": v.get("width"), "h": v.get("height"), "duration": v.get("duration"),
                         "thumb": v.get("thumbnail_url"), "gif": v.get("type") == "gif"})
    else:  # vxtwitter
        name, handle, text = data.get("user_name"), data.get("user_screen_name"), data.get("text") or ""
        if any(isinstance(m, dict) and m.get("type") == "image" for m in data.get("media_extended") or []):
            return None
        for v in (data.get("media_extended") or []):
            if not isinstance(v, dict) or v.get("type") not in ("video", "gif"):
                continue
            size = v.get("size") or {}
            dur = v.get("duration_millis")
            vids.append({"url": v.get("url"), "variants": [(v.get("url"), None)], "w": size.get("width"),
                         "h": size.get("height"), "duration": dur / 1000 if dur else None,
                         "thumb": v.get("thumbnail_url"), "gif": v.get("type") == "gif"})
    text = re.sub(r"\s*https://t\.co/\S+", "", text).strip()
    title = " - ".join(x for x in (name, text[:100]) if x) or f"X post {tid}"
    page = f"https://x.com/{handle}/status/{tid}" if handle else url
    common = {"uploader": name, "uploader_id": handle, "webpage_url": page, "original_url": url,
              "extractor": "twitter", "extractor_key": "Twitter", "webpage_url_domain": "x.com",
              "webpage_url_basename": tid}
    entries = []
    for n, v in enumerate(vids, 1):
        formats = []
        for u, br in v["variants"]:
            if not _twimg(u) or ".m3u8" in u:
                continue
            m = re.search(r"/(\d{2,5})x(\d{2,5})/", u)
            w, h = (int(m.group(1)), int(m.group(2))) if m else (v["w"], v["h"])
            formats.append({"format_id": f"http-{(br or 0) // 1000 or len(formats)}", "url": u, "ext": "mp4",
                            "protocol": "https", "width": w, "height": h, "tbr": (br or 0) / 1000 or None,
                            "vcodec": "avc1", "acodec": "none" if v["gif"] else "mp4a"})
        if not formats:
            continue
        formats.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        entries.append({**common, "_type": "video", "id": tid if len(vids) == 1 else f"{tid}_{n}",
                        "title": title if len(vids) == 1 else f"{title} #{n}", "duration": v["duration"],
                        "thumbnail": v["thumb"] if _twimg(v["thumb"]) else None, "formats": formats,
                        "url": formats[-1]["url"]})
    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    return {**common, "_type": "playlist", "id": tid, "title": title, "entries": entries}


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
        out.append({"url": u, "id": e.get("id"), "title": e.get("title") or e.get("id") or "",
                    "duration": e.get("duration"), "uploader": e.get("uploader") or e.get("channel")})
        if len(out) >= limit:
            break
    return out


# =============================================================================== thumbnail fetcher
class _ThumbFetcher:
    """Fetches the thumbnail in a side thread as soon as the first progress hook shows its URL."""

    def __init__(self, dest: Path):
        self.dest = dest
        self._started = False
        self._thread: threading.Thread | None = None
        self.ydl = None

    def kick(self, info: dict | None):
        if self._started or not info or self.ydl is None:
            return
        url = info.get("thumbnail")
        if not url:
            th = info.get("thumbnails") or []
            url = th[-1].get("url") if th and isinstance(th[-1], dict) else None
        if not url:
            return
        self._started = True
        self._thread = threading.Thread(target=self._run, args=(url,), daemon=True, name="thumb-fetch")
        self._thread.start()

    def _run(self, url: str):
        try:
            guard_url(url)  # SSRF: the thumbnail URL comes from the (untrusted) page
            resp = self.ydl.urlopen(url)
            data = resp.read(3 * 1024 * 1024)
            if data:
                self.dest.write_bytes(data)
        except Exception as e:  # noqa: BLE001
            log.debug("thumbnail fetch failed: %s", e)

    def result(self, timeout: float = 8.0) -> Path | None:
        if self._thread is not None:
            self._thread.join(timeout)
        return self.dest if self.dest.exists() and self.dest.stat().st_size > 0 else None


# =============================================================================== Downloader
class Downloader:
    def __init__(self, cfg: "Settings", cookies: "CookieManager"):
        guard_ytdlp_postprocessing()   # yt-dlp's own ffmpeg/ffprobe calls: local media inputs only
        self.cfg = cfg
        self.cookies = cookies
        self.cobalt = None
        if getattr(cfg, "cobalt_api_url", ""):
            from .cobalt import Client
            try:
                self.cobalt = Client(cfg.cobalt_api_url, getattr(cfg, "cobalt_api_key", ""))
            except ValueError:
                log.warning("COBALT_API_URL invalid; optional provider disabled")
        # Separate pools so a burst of slow extractions (ask-mode / search) cannot starve the
        # worker threads that running downloads depend on.
        self._mirror_first: dict[str, float] = {}   # site -> monotonic time until which mirrors are asked first
        self._dl_pool = ThreadPoolExecutor(max_workers=cfg.max_concurrent_jobs + 2, thread_name_prefix="ytdl-dl")
        self._extract_pool = ThreadPoolExecutor(max_workers=max(2, cfg.max_concurrent_jobs), thread_name_prefix="ytdl-ex")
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
        self._ffmpeg = str(bin_dir / "ffmpeg.exe") if _win and (bin_dir / "ffmpeg.exe").exists() else (shutil.which("ffmpeg") or "ffmpeg")
        self._ffprobe = str(bin_dir / "ffprobe.exe") if _win and (bin_dir / "ffprobe.exe").exists() else (shutil.which("ffprobe") or "ffprobe")
        # Point yt-dlp's internal merge/remux at the ffmpeg we resolved, on every platform. (The old
        # code only set this when a bundled bin/ffmpeg.exe existed, so on Linux yt-dlp fell back to PATH
        # and failed to merge under a restricted PATH / systemd sandbox.)
        _fm = Path(self._ffmpeg)
        self._ffmpeg_loc = str(_fm.parent) if _fm.is_absolute() and _fm.exists() else None
        self._aria2c = str(bin_dir / "aria2c.exe") if _win and (bin_dir / "aria2c.exe").exists() else shutil.which("aria2c")
        threading.Thread(target=self._warm, daemon=True, name="ytdl-warm").start()

    # ------------------------------------------------------------------ misc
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

    # ------------------------------------------------------------------ quick id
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

    # ------------------------------------------------------------------ option building
    def _user_json(self) -> dict:
        p = Path(self.cfg.base_dir) / "ytdlp.json"
        try:
            mt = p.stat().st_mtime
        except OSError:
            return {}
        with self._json_lock:
            if mt != self._json_cache[0]:
                try:
                    data = json.loads(p.read_text(encoding="utf-8-sig"))
                    if not isinstance(data, dict):
                        raise ValueError("top level must be an object")
                except Exception as e:  # noqa: BLE001
                    log.warning("ytdlp.json ignored: %s", e)
                    data = {}
                self._json_cache = (mt, data)
                log.info("ytdlp.json (re)loaded: %d key(s)", len(data))
            return copy.deepcopy(self._json_cache[1])

    def _js_runtimes(self) -> dict:
        deno = Path(self.cfg.bin_dir) / ("deno.exe" if os.name == "nt" else "deno")
        if deno.exists():
            return {"deno": {"path": str(deno)}}
        deno_path = shutil.which("deno") or str(Path.home() / ".deno" / "bin" / "deno")
        if Path(deno_path).exists():
            return {"deno": {"path": deno_path}}
        node = shutil.which("node")
        if node:
            return {"node": {"path": node}}
        return {"deno": {}}

    def _proxy_for(self, youtube: bool) -> str | None:
        if youtube and self.cfg.youtube_proxy:
            return self.cfg.youtube_proxy
        pool = tuple(getattr(self.cfg, "proxy_pool", ()) or ())
        if pool:   # each download takes the next proxy (a different address)
            self._pool_i = (getattr(self, "_pool_i", -1) + 1) % len(pool)
            return pool[self._pool_i]
        return self.cfg.proxy

    def _common_opts(self, *, youtube: bool, proxy: str | None, cookiefile: Path | None, url: str | None = None) -> dict:
        cfg = self.cfg
        opts: dict[str, Any] = {
            "concurrent_fragment_downloads": cfg.concurrent_fragments,
            "retries": 5, "fragment_retries": 10, "file_access_retries": 3, "socket_timeout": 20,
            "noprogress": True, "quiet": True, "no_warnings": True, "overwrites": True,
            "windowsfilenames": True, "restrictfilenames": True, "updatetime": False,
            "color": {"stdout": "never", "stderr": "never"},
            "cachedir": str(Path(cfg.data_dir) / "yt-dlp-cache"),
        }
        if youtube:
            opts["http_chunk_size"] = 10485760
        opts = _deep_merge(opts, self._user_json())
        # forced
        opts["logger"] = _LOGGER
        opts["js_runtimes"] = opts.get("js_runtimes") or self._js_runtimes()
        if self._ffmpeg_loc:
            opts["ffmpeg_location"] = self._ffmpeg_loc
        if proxy:
            opts["proxy"] = proxy
        else:
            opts.pop("proxy", None)
        if cookiefile:
            opts["cookiefile"] = str(cookiefile)
        else:
            opts.pop("cookiefile", None)
        opts.pop("cookiesfrombrowser", None)
        opts.pop("plugin_dirs", None)
        if url and _is_reddit_host(url) and "impersonate" not in opts:
            target = _chrome_impersonate_target()
            if target is not None:  # reddit answers 403 to datacenter IPs unless the TLS fingerprint looks like a browser
                opts["impersonate"] = target
        if youtube:
            ea = dict(opts.get("extractor_args") or {})
            if cfg.pot_provider_url:
                ea["youtubepot-bgutilhttp"] = {**ea.get("youtubepot-bgutilhttp", {}), "base_url": [cfg.pot_provider_url]}
            else:
                # no PO-token provider configured: the installed bgutil plugin would still ping 127.0.0.1:4416 and a
                # refused localhost connect costs ~2 s on Windows. Tell the extractor not to ask for PO tokens at all.
                yt = dict(ea.get("youtube") or {})
                yt.setdefault("fetch_pot", ["never"])
                ea["youtube"] = yt
            opts["extractor_args"] = ea
        return opts

    # ------------------------------------------------------------------ extract
    def _is_youtube(self, url: str, info: MediaInfo | None = None) -> bool:
        if info is not None and info.extractor:
            return info.extractor.lower().startswith("youtube")
        return _is_youtube_host(url)

    MIRROR_FIRST_SECONDS = 15 * 60

    def _extract_sync(self, url: str, flat_playlist: bool, live_probe: bool = False) -> MediaInfo:
        youtubemusic.reject_drm(url)
        url = youtubemusic.normalize(url)
        guard_url(url)
        youtube = _is_youtube_host(url)
        site = mirrors.site_for(url)
        if (site and self._mirror_first.get(site, 0.0) > time.monotonic() and not flat_playlist
                and getattr(self.cfg, "use_mirrors", True)):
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
                    opts['ignore_no_formats_error'] = True  # upcoming premieres still need a wait card
                    if live_probe:
                        opts.update(skip_download=True, socket_timeout=15, retries=0, extractor_retries=0,
                                    noplaylist=True, playlistend=1)
                        opts.setdefault('extractor_args', {}).setdefault('youtube', {}).update(skip=['hls', 'dash'])
                    if flat_playlist:
                        opts["extract_flat"] = "in_playlist"
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                    if not info:
                        raise UserFacingError("not_found", "extractor returned no info")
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
                    if (err.code in ("bot_check", "geo") and not tried_fallback and self.cfg.fallback_proxy
                            and self.cfg.fallback_proxy != proxy):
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
            found = (self._x_mirror_info(url) if code in _X_MIRROR_CODES
                     and getattr(self.cfg, "use_mirrors", True) else None)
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
        result = await loop.run_in_executor(self._extract_pool, functools.partial(self._extract_sync, url, flat_playlist))
        if youtubemusic.is_music_url(url):
            result.url = url
        return result

    async def probe_live(self, url: str) -> MediaInfo:
        return await asyncio.get_running_loop().run_in_executor(
            self._extract_pool, functools.partial(self._extract_sync, url, False, True))

    # ------------------------------------------------------------------ search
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
                out.append({"url": u, "title": e.get("title") or "", "duration": e.get("duration"),
                            "uploader": e.get("uploader") or e.get("channel")})
        return out

    async def search(self, query: str, n: int = 8) -> list[dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._extract_pool, functools.partial(self._search_sync, query, n))

    # ------------------------------------------------------------------ direct link (Telegram fetches it)
    async def direct_url(self, url: str, choice: Choice, info: MediaInfo | None, *, max_bytes: int, max_height: int,
                         limit: int, extra_opts: dict | None = None) -> tuple[str | None, dict | None, str]:
        """(direct media URL, its format, reason). The URL is set only when the file this choice would download is
        ONE ready-made mp4 (no merge/convert), small enough for Telegram to fetch itself, with no cookies/auth
        headers. Offline: just runs yt-dlp's format selection on the already-extracted info."""
        if choice.kind != "video" or choice.as_document or choice.section or choice.subs or extra_opts:
            return None, None, "choice"
        if info is None or info.is_playlist or info.is_live or not info.raw or time.time() - info.fetched_at > INFO_MAX_AGE:
            return None, None, "no fresh info"
        if info.raw.get("_mirror") == "cobalt":
            return None, None, "cobalt requires guarded local download"
        if self._is_youtube(url, info):
            return None, None, "youtube"  # googlevideo links are locked to this server's IP
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._extract_pool, functools.partial(
            self._direct_url_sync, url, choice, info, max_bytes, max_height, limit))

    def _direct_url_sync(self, url, choice, info, max_bytes, max_height, limit):
        if max_bytes:
            limit = min(limit, max_bytes) if limit else max_bytes   # never above the owner's MAX_FILESIZE_MB
        opts = self._common_opts(youtube=False, proxy=None, cookiefile=None, url=url)
        opts.update(self._build_format_opts(choice, info, max_bytes, max_height, False))
        opts.update(simulate=True, skip_download=True, noplaylist=True)
        opts.pop("postprocessors", None)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                if max_bytes:
                    self._install_size_selector(ydl, min(choice.height or 99999, max_height or 99999), max_bytes,
                                                info.duration, {}, None)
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
        if f.get("filesize") or f.get("requested_formats") or any(
                getattr(cfg, k, None) for k in ("proxy", "youtube_proxy", "fallback_proxy", "proxy_pool")):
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

    # ------------------------------------------------------------------ download (public)
    async def download(self, url: str, choice: Choice, *, info: MediaInfo | None, max_bytes: int, max_height: int,
                       extra_opts: dict | None, progress: ProgressState, cancel: threading.Event,
                       job_dir: Path) -> DownloadResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._dl_pool, functools.partial(
            self._download_sync, url, choice, info, max_bytes, max_height, extra_opts, progress, cancel, Path(job_dir)))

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
                res = self._attempt(url, choice, info, max_bytes, max_height, extra_opts, progress, cancel,
                                    job_dir, youtube=youtube, proxy=proxy, use_aria=use_aria)
                log.info("download ok %s [%s] in %.1fs, %d file(s), %d bytes", url, choice.token(),
                         time.monotonic() - t0, len(res.files), res.total_size)
                return res
            except BaseException as e:  # noqa: BLE001
                err = UserFacingError("cancelled", "cancelled by user") if cancel.is_set() else map_error(e, youtube=youtube)
                detail = getattr(err, "detail", "")
                if (err.code in ("bot_check", "geo") and not tried_fallback and self.cfg.fallback_proxy
                        and self.cfg.fallback_proxy != proxy):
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

    # ------------------------------------------------------------------ download (one attempt)
    def _install_size_selector(self, ydl, cap: int, max_bytes: int, duration_hint: float | None,
                               job: dict, section: tuple[float, float] | None) -> None:
        """Replace yt-dlp's format selector by a wrapper that first drops every video format taller than the
        height that fits ``max_bytes`` (estimated from filesize / filesize_approx / tbr*duration - m3u8 formats
        have no size, which defeats ``[filesize<?N]`` filters), then lets the stock "bv*+ba/b" selector (with our
        format_sort) pick among the rest."""
        inner = ydl.build_format_selector("bv*+ba/b")

        def selector(ctx):
            formats = ctx["formats"]
            dur = job.get("duration") or duration_hint
            scale = 1.0
            eff_dur = dur
            if section and dur:
                eff_dur = max(1.0, min(section[1], dur) - section[0])
                scale = eff_dur / dur
            heights, _, est = _heights_and_sizes({"formats": formats, "duration": eff_dur})
            if scale != 1.0:  # known file sizes are for the whole video
                whole = _heights_and_sizes({"formats": formats, "duration": dur})[2]
                est = {h: int(whole[h] * scale) for h in whole}
            chosen = _pick_height(heights, est, cap, max_bytes)
            if chosen is not None and heights and chosen != min(cap, heights[0]):
                log.info("size cap: height %s -> %s (limit %d bytes, est %s)", min(cap, heights[0]), chosen,
                         max_bytes, est.get(chosen))
            if chosen is not None:
                formats = [f for f in formats if not (_is_vfmt(f) and _res(f) > chosen)]
            return inner({**ctx, "formats": formats})

        ydl.format_selector = selector

    def _sub_langs(self, info: MediaInfo | None) -> list[str]:
        langs = ["en"]
        lang = (info.raw.get("language") if info is not None else None) or None
        if lang and lang != "en":
            langs += [lang, f"{lang}-orig"]
        elif info is None:
            langs.append(".*-orig")
        return langs

    def _build_format_opts(self, choice: Choice, info: MediaInfo | None, max_bytes: int, max_height: int,
                           youtube: bool) -> dict:
        o: dict[str, Any] = {}
        pps: list[dict] = []
        sb = choice.sponsorblock and youtube and not choice.section
        if choice.kind == "audio":
            codec = choice.audio_fmt
            # m4a source for everything but opus: AAC copies straight into m4a, decodes fast for mp3/flac, and
            # (unlike webm/opus) ffmpeg section cuts of DASH m4a keep correct durations.
            o["format"] = ("bestaudio[acodec=opus]/bestaudio/best" if codec == "opus"
                           else "bestaudio[ext=m4a]/bestaudio/best")
            if choice.alang:   # a dubbed track: that language first, the usual pick otherwise
                o["format"] = f"ba[language={choice.alang}]/" + o["format"]
            o["fixup"] = "never"
            ep = {"key": "FFmpegExtractAudio", "preferredcodec": codec, "nopostoverwrites": False}
            if codec == "mp3":
                ep["preferredquality"] = "192"
            pps.append(ep)
        else:
            cap = min(choice.height or 99999, max_height or 99999)
            vsort = {"av1": "vcodec:av01", "vp9": "vcodec:vp9"}.get(choice.codec, "vcodec:h264")
            sort = [f"res:{cap}" if cap < 99999 else "res", vsort, "acodec:aac", "ext:mp4:m4a"]
            from . import formats
            if choice.mkv:   # every audio language (up to 4) and the chosen subtitles in one MKV
                langs = [a["code"] for a in formats.audio_languages(info.raw if info else {})][:4]
                o["format"] = formats.multi_audio_selector(cap if cap < 99999 else 0, langs, choice.codec)
                o["allow_multiple_audio_streams"] = True
                o["merge_output_format"] = "mkv"
            elif choice.alang or choice.codec:
                o["format"] = formats.video_selector(cap if cap < 99999 else 0, choice.codec, choice.alang)
                o["merge_output_format"] = "mkv" if choice.codec in ("av1", "vp9") else "mp4"
            else:
                o["format"] = "bv*+ba/b"
                o["merge_output_format"] = "mp4"
            o["format_sort"] = sort
            if choice.subs or choice.mkv:
                langs = choice.slangs.split("+") if choice.slangs else self._sub_langs(info)
                o.update(writesubtitles=True, writeautomaticsub=True, subtitleslangs=langs,
                         subtitlesformat="srt/vtt/best")
                pps.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
            if choice.mkv:   # name every audio track's language, so players show "Deutsch" instead of "Track 3"
                pps.append({"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": False,
                            "add_infojson": False})
        if sb:
            pps.insert(0, {"key": "SponsorBlock", "categories": set(SB_CATEGORIES),
                           "api": "https://sponsor.ajay.app", "when": "after_filter"})
            pps.append({"key": "ModifyChapters", "remove_chapters_patterns": [],
                        "remove_sponsor_segments": set(SB_CATEGORIES), "remove_ranges": [],
                        "sponsorblock_chapter_title": "[SponsorBlock]: %(category_names)l", "force_keyframes": False})
        if choice.section:
            a, b = section_bounds(choice.section)  # type: ignore[misc]
            o["download_ranges"] = download_range_func([], [(a, b)])
            o["force_keyframes_at_cuts"] = False
        if pps:
            o["postprocessors"] = pps
        return o

    def _attempt(self, url, choice, info, max_bytes, max_height, extra_opts, progress, cancel, job_dir, *,
                 youtube, proxy, use_aria) -> DownloadResult:
        cookiefile = self.cookies.job_cookiefile(job_dir)
        opts = self._common_opts(youtube=youtube, proxy=proxy, cookiefile=cookiefile, url=url)
        opts.update(self._build_format_opts(choice, info, max_bytes, max_height, youtube))
        opts["noplaylist"] = True
        # aria2c can't use SOCKS proxies (it would fail, or worse, connect directly): yt-dlp's own downloader then
        if use_aria and self._aria2c and not (proxy or "").lower().startswith("socks"):
            opts["external_downloader"] = {"http": self._aria2c}
            opts["external_downloader_args"] = {"aria2c": ["-x16", "-s16", "-k1M", "--file-allocation=none", "--summary-interval=0", "--quiet=true"]}
        # user extra args (already validated by parse_user_args)
        extra = copy.copy(extra_opts) if extra_opts else {}
        user_pps = extra.pop("postprocessors", None)
        user_filter = extra.pop("match_filter", None)
        for k in _FORBIDDEN_KEYS:
            extra.pop(k, None)
        if user_pps:
            keys = {p.get("key") for p in user_pps}
            opts["postprocessors"] = [p for p in opts.get("postprocessors", []) if p.get("key") not in keys] + list(user_pps)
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
        opts["postprocessor_args"] = pp_hardening_args()   # merges, audio extraction, embeds: local media only

        poller_stop = threading.Event()
        poller = None
        if use_aria and self._aria2c:  # aria2c reports no progress to yt-dlp: watch the .part files
            poller = threading.Thread(target=self._poll_parts,
                                      args=(job_dir, progress, poller_stop, info, cancel, hard_cap, size_exceeded),
                                      daemon=True)
            poller.start()

        fresh = (info is not None and not info.is_playlist and info.raw
                 and time.time() - info.fetched_at < INFO_MAX_AGE)
        if info is not None and info.is_live:
            raise UserFacingError("live", "livestream")
        progress.phase = "starting"
        result = None
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                thumb.ydl = ydl
                if choice.kind == "video" and max_bytes and "format" not in extra:
                    self._install_size_selector(
                        ydl, min(choice.height or 99999, max_height or 99999), max_bytes,
                        info.duration if info is not None else None, job_state, section_bounds(choice.section))
                if fresh:
                    try:
                        raw = yt_dlp.YoutubeDL.sanitize_info(info.raw, True)  # deep copy w/o per-download state
                        result = (self._cobalt_download(ydl, url, choice, max_bytes, max_height, progress, cancel, job_dir, extra_opts=extra_opts)
                                  if raw.get("_mirror") == "cobalt" else ydl.process_ie_result(raw, download=True))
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
                            result = self._cobalt_download(ydl, url, choice, max_bytes, max_height, progress,
                                                           cancel, job_dir, extra_opts=extra_opts)
                        elif mapped.code in ("unsupported", "private", "drm", "login_required", "bot_check", "geo", "live"):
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
                            result = (self._cobalt_download(ydl, url, choice, max_bytes, max_height, progress, cancel, job_dir, extra_opts=extra_opts)
                                      if mirror.get("_mirror") == "cobalt" else ydl.process_ie_result(mirror, download=True))
                        except Exception:
                            # A fixer may extract successfully but fail when the actual file is fetched.
                            if mirror.get("_mirror") == "cobalt" or not self.cobalt or cancel.is_set():
                                raise
                            provider_stats.record(mirror.get("_mirror") or "mirror", "file", False)
                            self._clear_dir(job_dir)
                            result = self._cobalt_download(ydl, url, choice, max_bytes, max_height, progress, cancel, job_dir, extra_opts=extra_opts)
                if result and not cancel.is_set():  # thumbnail needs the live ydl (proxy/cookies); normally already done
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

    def _cobalt_download(self, ydl, url, choice, max_bytes, max_height, progress, cancel, job_dir, *, extra_opts=None):
        if not self.cobalt:
            raise UserFacingError("bot_check", "cobalt disabled")
        if choice.section or choice.subs or choice.extra or extra_opts:
            raise UserFacingError("unsupported", "cobalt cannot apply section/subtitle/extra options")
        from .cobalt import site_for, media_extension
        cap = min(x for x in (max_bytes, self._hard_cap, 500 * 1024 * 1024) if x > 0)
        progress.phase = "downloading"

        def fetch(mode):
            raw = mirrors.cobalt_info(self.cobalt, url, mode=mode,
                                      height=min(choice.height or 1080, max_height or 1080))
            if not raw or raw.get("_cobalt_picker"):
                raise UserFacingError("not_found", "cobalt picker requires album download")
            path = job_dir / ("cobalt." + raw["ext"])
            self.cobalt.download(raw["url"], path, site=site_for(url), max_bytes=cap, cancel=cancel)
            media_extension(path, "audio" if mode == "audio" else "video")
            return raw, path

        try:
            try:
                raw, path = fetch(choice.kind)
            except UserFacingError as exc:
                if choice.kind != "audio" or cancel.is_set() or exc.code not in ("not_found", "bot_check", "timeout", "unsupported"):
                    raise
                # Some cobalt installations return an empty transcoded audio tunnel even
                # when the original MP4 is healthy. Fetch it once and use our existing local PP.
                log.info("cobalt audio tunnel failed (%s); trying original video for local audio extraction", exc.code)
                raw, path = fetch("video")
            # Restrict native processing to local media, even for unusual container references.
            ydl.params["postprocessor_args"] = pp_hardening_args()
            progress.downloaded = path.stat().st_size
            progress.phase = "processing"
            # Only a local file reaches postprocessors. Cobalt URLs never enter yt-dlp's downloader.
            raw.update(filepath=str(path), format="cobalt", format_id="cobalt",
                       vcodec="none" if raw["ext"] == "mp3" else "h264",
                       acodec="mp3" if raw["ext"] == "mp3" else "aac",
                       __files_to_move={})
            processed = ydl.post_process(str(path), raw)
            processed["_mirror"] = "cobalt"
            return processed
        except Exception:
            provider_stats.record("cobalt", "file", False)
            raise

    @staticmethod
    def _kill_aria2c(job_dir: Path) -> None:
        """aria2c is a blocking child process of yt-dlp that never calls our hooks: kill the one working in job_dir."""
        needle = str(job_dir)
        try:
            if os.name == "nt":
                ps = ("Get-CimInstance Win32_Process -Filter \"Name='aria2c.exe'\" | "
                      f"Where-Object {{ $_.CommandLine -and $_.CommandLine.Contains('{needle.replace(chr(39), chr(39) * 2)}') }} | "
                      "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
                subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, timeout=20, creationflags=_NO_WINDOW)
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
                    if argv and os.path.basename(argv[0]).startswith(b"aria2c") and \
                            any(needle.encode() in a for a in argv[1:]):
                        try:
                            os.kill(int(pid), signal.SIGKILL)
                        except OSError:
                            pass
        except Exception as e:  # noqa: BLE001
            log.debug("could not kill aria2c: %s", e)

    @staticmethod
    def _poll_parts(job_dir: Path, progress: ProgressState, stop: threading.Event, info: MediaInfo | None,
                    cancel: threading.Event, hard_cap: int = 0, size_exceeded: threading.Event | None = None):
        """aria2c reports no progress to yt-dlp: derive it from the growing .part files; honour cancellation
        and the absolute disk ceiling (aria2c never calls our progress hook, so the cap is enforced here)."""
        last, last_t = 0, time.monotonic()
        if info is not None and progress.total is None:
            ests = list(info.size_estimates.values())
            progress.total = max(ests) if ests else None
        stopping = False   # once cancelled or over the cap, keep killing: aria2c may start only later
        tick = 0
        while not stop.wait(0.5):
            tick += 1
            if stopping:
                if tick % 4 == 0:
                    Downloader._kill_aria2c(job_dir)
                continue
            try:
                size = sum(p.stat().st_size for p in job_dir.iterdir() if ".part" in p.name or p.suffix == ".ytdl")
            except OSError:
                size = 0
            if hard_cap and size > hard_cap:
                if size_exceeded is not None:
                    size_exceeded.set()
                stopping = True
                Downloader._kill_aria2c(job_dir)
                continue
            if cancel.is_set():
                stopping = True
                Downloader._kill_aria2c(job_dir)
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

    # ------------------------------------------------------------------ post-processing of the result
    @staticmethod
    def _walk_results(res: dict) -> list[dict]:
        out = []
        if res.get("entries"):
            for e in res["entries"]:
                if isinstance(e, dict):
                    out.extend(Downloader._walk_results(e))
        elif res.get("requested_downloads") or res.get("filepath"):
            out.append(res)
        return out

    def _collect_files(self, result: dict, job_dir: Path) -> tuple[list[Path], dict]:
        paths: list[Path] = []
        main: dict = {}
        for r in self._walk_results(result):
            for rd in r.get("requested_downloads") or [r]:
                fp = rd.get("filepath") or rd.get("_filename") or r.get("filepath")
                if fp and Path(fp).exists() and Path(fp) not in paths:
                    paths.append(Path(fp))
                    if not main:
                        main = {**r, **rd}
        if not paths:  # fallback: biggest media file in job_dir
            cands = [p for p in job_dir.iterdir()
                     if p.is_file() and not p.name.startswith("_") and p.suffix.lower() in (AUDIO_EXTS | VIDEO_EXTS)]
            if cands:
                paths = [max(cands, key=lambda p: p.stat().st_size)]
                main = main or result
        return paths, main

    def _probe(self, path: Path) -> dict:
        try:
            cp = subprocess.run(
                [self._ffprobe, "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", LOCAL_DEMUXERS,
                 "-print_format", "json",
                 "-show_streams", "-show_format", str(path)],
                capture_output=True, timeout=60, creationflags=_NO_WINDOW)
            data = json.loads(cp.stdout.decode("utf-8", "replace") or "{}")
        except Exception as e:  # noqa: BLE001
            log.debug("ffprobe failed: %s", e)
            return {}
        out: dict[str, Any] = {}
        for s in data.get("streams", []):
            if s.get("codec_type") == "video" and "width" not in out and not s.get("disposition", {}).get("attached_pic"):
                out["width"], out["height"] = s.get("width"), s.get("height")
                rot = (s.get("side_data_list") or [{}])[0].get("rotation") if s.get("side_data_list") else None
                if rot in (90, -90, 270, -270):
                    out["width"], out["height"] = out["height"], out["width"]
        dur = (data.get("format") or {}).get("duration")
        if dur:
            with contextlib.suppress(ValueError):
                out["duration"] = float(dur)
        return out

    def _make_thumb(self, src: Path, dst: Path, cancel) -> Path | None:
        for q in (4, 8, 14, 22):
            # untrusted input: local file only, and only image/video demuxers (no playlists, no concat lists)
            cmd = [self._ffmpeg, "-y", "-v", "error", "-protocol_whitelist", "file",
                   "-format_whitelist", THUMB_DEMUXERS, "-i", str(src), "-frames:v", "1",
                   "-vf", f"scale={THUMB_MAX_PX}:{THUMB_MAX_PX}:force_original_aspect_ratio=decrease",
                   "-q:v", str(q), str(dst)]
            try:
                rc, tail = _run_ffmpeg(cmd, cancel, timeout=30)
            except DownloadCancelled:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("thumb ffmpeg failed: %s", e)
                return None
            if rc != 0 or not dst.exists():
                log.debug("thumb ffmpeg rc=%s %s", rc, tail)
                return None
            if dst.stat().st_size <= THUMB_MAX_BYTES:
                return dst
        with contextlib.suppress(OSError):
            dst.unlink()
        return None

    def _remux_mp4(self, path: Path, cancel) -> Path:
        out = path.with_suffix(".mp4")
        tmp = path.with_name(path.stem + ".remux.mp4")
        for audio_args in (["-c", "copy"], ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]):
            cmd = [self._ffmpeg, "-y", "-v", "error", "-i", str(path), "-map", "0:v:0", "-map", "0:a?", *audio_args,
                   "-movflags", "+faststart", str(tmp)]
            rc, tail = _run_ffmpeg(cmd, cancel)
            if rc == 0 and tmp.exists():
                with contextlib.suppress(OSError):
                    path.unlink()
                os.replace(tmp, out)
                return out
            log.info("remux to mp4 failed (%s): %s", audio_args[:2], tail[-300:])
            with contextlib.suppress(OSError):
                tmp.unlink()
        return path

    def _ensure_faststart(self, path: Path, cancel) -> None:
        """Merged/segmented outputs already carry +faststart (yt-dlp adds it to every ffmpeg output); progressive
        mp4 files copied as-is from some sites may not -> stream-copy remux, only when the moov atom is at the end."""
        if path.suffix.lower() not in MP4_OK_EXTS or _moov_first(path):
            return
        tmp = path.with_name(path.stem + ".fs" + path.suffix)
        try:
            rc, tail = _run_ffmpeg([self._ffmpeg, "-y", "-v", "error", "-i", str(path), "-map", "0:v?", "-map", "0:a?", "-map", "0:s?",
                                    "-c", "copy", "-movflags", "+faststart", str(tmp)], cancel)
        except DownloadCancelled:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        if rc == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, path)
        else:
            log.info("faststart remux failed: %s", tail[-200:])
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _split_video(self, path: Path, max_bytes: int, duration: float | None, progress: ProgressState,
                     cancel) -> list[Path]:
        size = path.stat().st_size
        if size <= max_bytes:
            return [path]
        if not duration:
            duration = self._probe(path).get("duration")
        if not duration:
            raise UserFacingError("too_large", "cannot split: unknown duration")
        seg = max(2.0, duration * max_bytes / size * 0.9)
        progress.phase = "processing"
        for attempt in range(6):
            pattern = path.with_name(f"{path.stem}.part%03d.mp4")
            for old in path.parent.glob(f"{path.stem}.part*.mp4"):
                with contextlib.suppress(OSError):
                    old.unlink()
            cmd = [self._ffmpeg, "-y", "-v", "error", "-i", str(path), "-map", "0", "-c", "copy",
                   "-f", "segment", "-segment_time", f"{seg:.2f}", "-reset_timestamps", "1",
                   "-segment_format_options", "movflags=+faststart", str(pattern)]
            rc, tail = _run_ffmpeg(cmd, cancel)
            parts = sorted(path.parent.glob(f"{path.stem}.part*.mp4"))
            if rc != 0 or not parts:
                raise UserFacingError("generic", f"ffmpeg split failed: {tail[-300:]}")
            biggest = max(p.stat().st_size for p in parts)
            log.info("split attempt %d: seg=%.1fs -> %d parts, biggest %d / limit %d", attempt, seg, len(parts), biggest, max_bytes)
            if biggest <= max_bytes:
                with contextlib.suppress(OSError):
                    path.unlink()
                progress.item_count = len(parts)
                return parts
            if len(parts) > 400 or seg < 1.0:
                break
            seg = max(1.0, seg * max_bytes / biggest * 0.85)
        for old in path.parent.glob(f"{path.stem}.part*.mp4"):
            with contextlib.suppress(OSError):
                old.unlink()
        raise UserFacingError("too_large", f"cannot split {size} bytes under {max_bytes}")

    def _tag_audio(self, path: Path, title: str, artist: str | None, cover: Path | None, cancel) -> None:
        ext = path.suffix.lower()
        tmp = path.with_name(path.stem + ".tag" + ext)
        cmd = [self._ffmpeg, "-y", "-v", "error", "-i", str(path)]
        use_cover = bool(cover) and ext in (".m4a", ".mp3", ".flac")
        if use_cover:
            cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-c", "copy", "-disposition:v:0", "attached_pic"]
            if ext == ".mp3":
                cmd += ["-id3v2_version", "3", "-metadata:s:v", "title=Album cover"]
        else:
            cmd += ["-map", "0:a", "-c", "copy"]
        cmd += ["-metadata", f"title={title}"]
        if artist:
            cmd += ["-metadata", f"artist={artist}"]
        cmd += [str(tmp)]
        try:
            rc, tail = _run_ffmpeg(cmd, cancel, timeout=120)
        except DownloadCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log.debug("audio tagging skipped: %s", e)
            return
        if rc == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, path)
        else:
            log.debug("audio tagging failed rc=%s: %s", rc, tail[-200:])
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _finalize(self, result: dict, choice: Choice, info: MediaInfo | None, max_bytes: int,
                  progress: ProgressState, cancel, job_dir: Path, thumb: _ThumbFetcher) -> DownloadResult:
        progress.phase = "processing"
        files, main = self._collect_files(result, job_dir)
        if not files:
            raise UserFacingError("generic", "no output file produced")
        title = main.get("title") or (info.title if info else None) or files[0].stem
        w, h = main.get("width"), main.get("height")
        duration = main.get("duration")
        ext0 = files[0].suffix.lower()
        is_audio = ext0 in AUDIO_EXTS
        kind = "audio" if is_audio else "video"

        # ---- thumbnail (fetched in parallel with the download)
        thumb.kick(main or result)
        src = thumb.result()
        tg_thumb: Path | None = None
        if src is not None:
            tg_thumb = self._make_thumb(src, job_dir / "_tgthumb.jpg", cancel)

        performer = None
        if is_audio:
            title = main.get("track") or title
            performer = (main.get("artist") or (", ".join(main["artists"]) if main.get("artists") else None)
                         or main.get("creator") or main.get("uploader") or main.get("channel"))
            if performer:
                performer = re.sub(r" - Topic$", "", performer)
            if len(files) == 1:
                cover = tg_thumb
                self._tag_audio(files[0], title, performer, cover, cancel)
            if max_bytes and any(f.stat().st_size > max_bytes for f in files):
                raise UserFacingError("too_large", f"audio {files[0].stat().st_size} > {max_bytes}")
            if duration is None or choice.section or choice.sponsorblock:
                duration = self._probe(files[0]).get("duration") or duration
        else:
            # video: keep mp4 (stream copy only), split if still too large
            files = [self._remux_mp4(f, cancel) if f.suffix.lower() not in MP4_OK_EXTS and f.suffix.lower() in VIDEO_EXTS else f
                     for f in files]
            for f in files:
                self._ensure_faststart(f, cancel)
            if w is None or h is None or duration is None or choice.section or choice.sponsorblock:
                pr = self._probe(files[0])
                w, h = pr.get("width") or w, pr.get("height") or h
                duration = pr.get("duration") or duration
            if max_bytes and len(files) == 1 and files[0].stat().st_size > max_bytes:
                files = self._split_video(files[0], max_bytes, duration, progress, cancel)
            elif max_bytes and any(f.stat().st_size > max_bytes for f in files):
                raise UserFacingError("too_large", "multiple files exceed limit")
        if cancel.is_set():
            raise DownloadCancelled()
        total = sum(f.stat().st_size for f in files)
        out_kind = "document" if choice.as_document else kind
        return DownloadResult(
            files=files, kind=out_kind, title=str(title),
            duration=int(round(duration)) if duration else None,
            width=int(w) if w else None, height=int(h) if h else None,
            performer=performer if is_audio else None,
            thumb=tg_thumb, total_size=total,
        )
