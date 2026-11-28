"""Download choices, media information and results."""

from __future__ import annotations

import hashlib
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
        from ..chapters import chapters
        from ..transcripts import languages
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
