"""Caption selection, bounded fetching and rolling-caption cleanup. No optional imports."""

from __future__ import annotations

import html
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from .errors import UserFacingError
from .netguard import guard_url

MAX_CAPTION_BYTES = 3_000_000
CAPTION_HOSTS = (
    "youtube.com",
    "googlevideo.com",
    "vimeo.com",
    "vimeocdn.com",
    "dmcdn.net",
    "dailymotion.com",
    "twitch.tv",
    "twitchcdn.net",
)


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


def languages(raw: dict) -> dict[str, list[dict]]:
    result = {}
    # Manual entries replace automatic entries for the same language.
    for source in ("automatic_captions", "subtitles"):
        for code, entries in (raw.get(source) or {}).items():
            if code != "live_chat" and isinstance(entries, list) and entries:
                result[code] = entries
    return result


def choose_language(raw: dict, user_lang: str) -> str | None:
    available = languages(raw)
    for pref in (user_lang, raw.get("language") or ""):
        if pref in available:
            return pref
        match = next((c for c in available if c.split("-")[0] == pref.split("-")[0]), None) if pref else None
        if match:
            return match
    manual = raw.get("subtitles") or {}
    return next((c for c in available if c in manual), next(iter(available), None))


def caption_format(entries: list[dict]) -> dict | None:
    for ext in ("vtt", "json3", "srv3", "srv2", "srv1", "srt", "ttml"):
        entry = next(
            (
                e
                for e in sorted(entries, key=lambda e: str(e.get("protocol") or "").startswith("m3u8"))
                if e.get("ext") == ext and e.get("url")
            ),
            None,
        )
        if entry:
            return entry
    return None


def validate_url(url: str, page_url: str):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443):
        raise UserFacingError("transcript_unavailable")
    page_host = (urlsplit(page_url).hostname or "").lower()
    if not (host == page_host or any(host == h or host.endswith("." + h) for h in CAPTION_HOSTS)):
        raise UserFacingError("transcript_unavailable")


def _fetch_one(url: str, timeout: float) -> bytes:
    guard_url(url)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    from .netguard import download_proxy

    proxy = download_proxy()
    if proxy and not proxy.lower().startswith(("http://", "https://")):
        raise UserFacingError("transcript_unavailable")  # urllib can't use a SOCKS proxy: don't go around it
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}), NoRedirect
    )
    with opener.open(
        urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=min(15, timeout)
    ) as res:
        data = res.read(MAX_CAPTION_BYTES + 1)
    if not data or len(data) > MAX_CAPTION_BYTES:
        raise UserFacingError("transcript_unavailable")
    return data


def fetch(url: str, page_url: str, *, http=None) -> bytes:
    """YouTube auto-captions may be a tiny VOD m3u8. Fetch text fragments ourselves, never invoke ffmpeg."""
    get = http or _fetch_one
    validate_url(url, page_url)
    deadline = time.monotonic() + 40
    data = get(url, 15)
    if not data.lstrip().startswith(b"#EXTM3U"):
        if len(data) > MAX_CAPTION_BYTES:
            raise UserFacingError("transcript_unavailable")
        return data
    manifest = data.decode("utf-8")
    if "#EXT-X-ENDLIST" not in manifest or "#EXT-X-KEY" in manifest or "#EXT-X-STREAM-INF" in manifest:
        raise UserFacingError("transcript_unavailable")
    urls = [urljoin(url, line.strip()) for line in manifest.splitlines() if line.strip() and not line.startswith("#")]
    if not 0 < len(urls) <= 20:
        raise UserFacingError("transcript_unavailable")
    fragments, size = [], 0
    for fragment in urls:
        validate_url(fragment, page_url)

        def google_caption_host(value):
            host = urlsplit(value).hostname or ""
            return any(host == h or host.endswith("." + h) for h in ("youtube.com", "googlevideo.com"))

        # Google manifests point to youtube.com timedtext; other platforms stay on the manifest host.
        same_provider = urlsplit(fragment).hostname == urlsplit(url).hostname or (
            google_caption_host(url) and google_caption_host(fragment)
        )
        if not same_provider or time.monotonic() >= deadline:
            raise UserFacingError("transcript_unavailable")
        body = get(fragment, max(0.1, deadline - time.monotonic()))
        size += len(body)
        if size > MAX_CAPTION_BYTES or body.lstrip().startswith(b"#EXTM3U"):
            raise UserFacingError("transcript_unavailable")
        fragments.append(body)
    return b"\n\n".join(fragments)


def clean(text: str) -> str:
    text = re.sub(r"<[^>]*>", "", text)
    text = html.unescape(text).replace("\u200b", "")
    return re.sub(r"\s+", " ", text).strip()


def seconds(value: str) -> float:
    result = 0.0
    for part in value.replace(",", ".").split(":"):
        result = result * 60 + float(part)
    return result


def parse(data: bytes, ext: str) -> list[Cue]:
    text = data.decode("utf-8-sig", "replace")
    cues = []
    if ext == "json3":
        for event in json.loads(text).get("events", []):
            start = float(event.get("tStartMs", 0)) / 1000
            content = "".join(s.get("utf8", "") for s in event.get("segs", []))
            cues.append(Cue(start, start + float(event.get("dDurationMs", 2000)) / 1000, clean(content)))
    elif ext in ("srv1", "srv2", "srv3", "ttml"):
        # ElementTree doesn't resolve external entities; reject internal declarations as well.
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise ValueError("XML declarations refused")
        root = ET.fromstring(text)
        for node in root.iter():
            tag = node.tag.rsplit("}", 1)[-1]
            if tag not in ("text", "p"):
                continue
            a = node.attrib
            if "t" in a:
                start, length = float(a["t"]) / 1000, float(a.get("d", 2000)) / 1000
                end = start + length
            elif "start" in a:
                start = float(a["start"])
                end = start + float(a.get("dur", 2))
            elif "begin" in a:

                def xml_time(v):
                    return (
                        float(v[:-2]) / 1000 if v.endswith("ms") else float(v[:-1]) if v.endswith("s") else seconds(v)
                    )

                start = xml_time(a["begin"])
                end = xml_time(a["end"]) if "end" in a else start + xml_time(a.get("dur", "2s"))
            else:
                continue
            cues.append(Cue(start, end, clean("".join(node.itertext()))))
    else:
        # Both VTT and SRT, including inline <00:01.230> rolling-word markers.
        pattern = r"(?m)^\s*((?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d+:)?\d{2}:\d{2}[.,]\d{3})[^\n]*\n(.*?)(?=\n\s*\n|\Z)"
        for m in re.finditer(pattern, text.replace("\r\n", "\n"), re.S):
            cues.append(Cue(seconds(m[1]), seconds(m[2]), clean(m[3])))
    import math

    result = []
    previous = ""
    last_end = -1.0
    for cue in sorted(cues, key=lambda c: c.start)[:30_000]:
        if (
            not cue.text
            or not math.isfinite(cue.start)
            or not math.isfinite(cue.end)
            or cue.start < 0
            or cue.end <= cue.start
        ):
            continue
        words = cue.text.split()
        old = previous.split() if cue.start <= last_end + 2 else []
        overlap = 0
        for n in range(min(len(old), len(words)), 0, -1):
            if old[-n:] == words[:n]:
                overlap = n
                break
        remaining = " ".join(words[overlap:])
        previous, last_end = cue.text, max(last_end, cue.end)
        if remaining:
            result.append(Cue(cue.start, cue.end, remaining))
    return result


def plain(cues: list[Cue]) -> str:
    paragraphs, words, minute = [], [], -1
    for cue in cues:
        current = int(cue.start // 60)
        if words and (current != minute or sum(map(len, words)) > 600):
            paragraphs.append(" ".join(words))
            words = []
        words.append(cue.text)
        minute = current
    if words:
        paragraphs.append(" ".join(words))
    return "\n\n".join(paragraphs)


def srt(cues: list[Cue]) -> str:
    def stamp(n):
        n = max(0, round(n * 1000))
        return f"{n // 3600000:02}:{n // 60000 % 60:02}:{n // 1000 % 60:02},{n % 1000:03}"

    return "\n\n".join(f"{i}\n{stamp(c.start)} --> {stamp(c.end)}\n{c.text}" for i, c in enumerate(cues, 1)) + "\n"


def messages(text: str, limit=3800) -> list[str]:
    """Telegram counts UTF-16 code units. Preserve every character without splitting surrogate pairs."""
    result, chunk, units = [], [], 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            result.append("".join(chunk))
            chunk, units = [], 0
        chunk.append(char)
        units += size
    if chunk:
        result.append("".join(chunk))
    return result
