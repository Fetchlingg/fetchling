"""Inspect yt-dlp metadata and build format selectors without importing yt-dlp."""

import re
from collections.abc import Iterator
from math import isfinite

_LANGUAGE_NAMES = {
    "ar": "Arabic",
    "bn": "Bengali",
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fa": "Persian",
    "fi": "Finnish",
    "fr": "French",
    "he": "Hebrew",
    "hi": "Hindi",
    "hu": "Hungarian",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sv": "Swedish",
    "th": "Thai",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "vi": "Vietnamese",
    "zh": "Chinese",
}
_LANGUAGE_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_ORIGINAL_NOTE = re.compile(r"\boriginal\b", re.IGNORECASE)
_TRACK_SUFFIX = re.compile(r"\s*[-–]\s*(?:original|default|dubbed|auto[- ]dubbed)$", re.IGNORECASE)
_TECHNICAL_NOTE = re.compile(
    r"\b(?:audio|video|quality|track|original|default|dubbed|drc|dash|hls|"
    r"tiny|low|medium|high|premium|unknown|standard|stereo|mono|surround|opus|aac|webm)\b",
    re.IGNORECASE,
)
_CODEC_FILTERS = {
    "avc": "[vcodec^=avc1]",
    "av1": "[vcodec^=av01]",
    "vp9": "[vcodec~='^vp0?9']",
}
_CODEC_PREFIXES = {
    "avc1": "avc",
    "avc3": "avc",
    "h264": "avc",
    "av01": "av1",
    "vp09": "vp9",
    "vp08": "vp8",
    "hev1": "hevc",
    "hvc1": "hevc",
    "h265": "hevc",
}
_HTTP_URLS = ("https://", "http://")
_TABLE_HLS = {"m3u8", "m3u8_native"}
_MANIFEST_PROTOCOLS = {"dash", "http_dash_segments", "f4m", "ism"}


def _number(value: object) -> int | float | None:
    if isinstance(value, int) or isinstance(value, float) and isfinite(value):
        return value
    return None


def _height(fmt: dict) -> int:
    return max(0, int(_number(fmt.get("height")) or 0))


def _media_formats(info: dict) -> Iterator[tuple[dict, str]]:
    for fmt in info.get("formats") or ():
        if not isinstance(fmt, dict):
            continue
        if fmt.get("ext") == "mhtml" or "storyboard" in (fmt.get("format_note") or "").casefold():
            continue
        video, audio = fmt.get("vcodec"), fmt.get("acodec")
        if video == audio == "none" or not (video or audio):
            continue
        if video == "none" or (not video and audio != "none"):
            yield fmt, "audio"
        elif audio == "none" or not audio:
            yield fmt, "video"
        else:
            yield fmt, "video+audio"


def language_name(code: str) -> str:
    """Return the base language's display name, or the code if unknown."""
    base = re.split(r"[-_]", code or "", maxsplit=1)[0].casefold()
    return _LANGUAGE_NAMES.get(base, code or "")


def _language_note(note: str) -> str:
    head = re.split(r"[,(]", note, maxsplit=1)[0].strip()
    head = _TRACK_SUFFIX.sub("", head)
    if (
        head
        and head[0].isalpha()
        and not _TECHNICAL_NOTE.search(head)
        and all(char.isalpha() or char in " -–'’" for char in head)
    ):
        return head
    return ""


def audio_languages(info: dict) -> list[dict]:
    """List selectable audio languages, with the original first when known."""
    tracks = list(_media_formats(info))
    audio_only = [fmt for fmt, kind in tracks if kind == "audio"]
    candidates = audio_only or [fmt for fmt, kind in tracks if kind == "video+audio"]
    names: dict[str, str] = {}
    ranks: dict[str, tuple[bool, int | float]] = {}
    for fmt in candidates:
        code = (fmt.get("language") or "").strip()
        if not code:
            continue
        note = fmt.get("format_note") or ""
        name = _language_note(note)
        if name and name.casefold() != code.casefold():  # a bare code ("bn") is no name: use the table
            names.setdefault(code, name)
        preference = _number(fmt.get("language_preference"))
        if preference is None:
            preference = -float("inf")
        rank = bool(_ORIGINAL_NOTE.search(note)), preference
        if code not in ranks or rank > ranks[code]:
            ranks[code] = rank

    if len(ranks) < 2:
        return []
    codes = sorted(ranks, key=lambda code: (names.get(code, language_name(code)).casefold(), code))
    strongest = max(ranks.values())
    leaders = [code for code in codes if ranks[code] == strongest]
    original = leaders[0] if strongest[0] or len(leaders) == 1 else None
    return [
        {"code": code, "name": names.get(code, language_name(code)), "original": code == original}
        for code in sorted(codes, key=lambda code: code != original)
    ]


def subtitle_languages(info: dict) -> dict[str, list[str]]:
    """List manual subtitles and up to 20 untranslated automatic captions."""
    manual = {code for code in info.get("subtitles") or {} if code and code != "live_chat"}
    auto = {
        code for code in info.get("automatic_captions") or {} if code and ("-" not in code or code.endswith("-orig"))
    }
    return {"manual": sorted(manual), "auto": sorted(auto)[:20]}


def _preferred_video(video: str, codec_filter: str) -> str:
    return f"({video}{codec_filter}/{video})" if codec_filter else video


def video_selector(height: int, codec: str = "", audio_lang: str = "") -> str:
    """Build a best-video selector with height, codec, and audio fallbacks."""
    cap = f"[height<={height}]" if height and height > 0 else ""
    codec_filter = _CODEC_FILTERS.get(codec, "")
    choices = []
    if codec_filter:
        choices.extend((f"bv*{cap}{codec_filter}+ba", f"b{cap}{codec_filter}"))
    choices.extend((f"bv*{cap}+ba", f"b{cap}"))
    if cap:
        choices.append("b")
    fallback = "/".join(choices)

    if audio_lang and _LANGUAGE_CODE.fullmatch(audio_lang):
        lang_filter = f"[language={audio_lang}]"
        # A video-only stream leaves room for the requested audio track.
        preferred = []
        for video_filter in (codec_filter, "") if codec_filter else ("",):
            preferred.extend((f"bv{cap}{video_filter}+ba{lang_filter}", f"b{cap}{video_filter}{lang_filter}"))
        selector = "/".join([*preferred, fallback])
        if len(selector) < 400:
            return selector
        video = _preferred_video(f"bv{cap}", codec_filter)
        selector = f"{video}+ba{lang_filter}/{fallback}"
        if len(selector) < 400:
            return selector
    return fallback


def multi_audio_selector(height: int, langs: list[str], codec: str = "") -> str:
    """Build a video-only selection with up to four distinct audio tracks."""
    valid_codes = (code for code in langs or () if code and _LANGUAGE_CODE.fullmatch(code))
    codes = list(dict.fromkeys(valid_codes))[:4]
    if not codes:
        return video_selector(height, codec)
    cap = f"[height<={height}]" if height and height > 0 else ""
    video = _preferred_video(f"bv{cap}", _CODEC_FILTERS.get(codec, ""))
    return "+".join([video, *(f"ba[language={code}]" for code in codes)])


def _size(fmt: dict, duration: int | float | None) -> int | None:
    size = _number(fmt.get("filesize")) or _number(fmt.get("filesize_approx"))
    if not size and duration and (bitrate := _number(fmt.get("tbr"))):
        size = _number(bitrate * duration * 125)
    return int(size) if size and size > 0 else None


def _video_rank(fmt: dict) -> tuple[int, int | float]:
    return _height(fmt), _number(fmt.get("tbr")) or 0


def format_table(info: dict, limit: int = 40) -> list[dict]:
    """Return display rows ordered by video resolution and audio bitrate."""
    formats = list(_media_formats(info))
    http_variants = set()
    for fmt, kind in formats:
        protocol = fmt.get("protocol")
        url = fmt.get("url") or ""
        is_http = protocol in {"http", "https"} or (not protocol and url.startswith(_HTTP_URLS))
        if is_http and (height := _height(fmt)):
            http_variants.add((kind, height))

    videos, audios = [], []
    for fmt, kind in formats:
        if fmt.get("protocol") in _TABLE_HLS and (kind, _height(fmt)) in http_variants:
            continue
        (audios if kind == "audio" else videos).append((fmt, kind))
    videos.sort(key=lambda entry: _video_rank(entry[0]), reverse=True)
    audios.sort(key=lambda entry: _number(entry[0].get("abr")) or 0, reverse=True)

    duration = _number(info.get("duration"))
    rows = []
    for fmt, kind in (videos + audios)[: max(0, limit)]:
        height = _height(fmt) if kind != "audio" else 0
        codec_key = "acodec" if kind == "audio" else "vcodec"
        codec = (fmt.get(codec_key) or "").lower().split(".", 1)[0]
        rows.append(
            {
                "id": fmt.get("format_id") or "",
                "kind": kind,
                "res": f"{height}p" if height else "",
                "codec": _CODEC_PREFIXES.get(codec, codec),
                "ext": fmt.get("ext") or "",
                "size": _size(fmt, duration),
                "lang": fmt.get("language") or "",
                "note": (fmt.get("format_note") or "").strip()[:30],
            }
        )
    return rows


def direct_links(info: dict, height: int = 0) -> list[dict]:
    """Return a combined stream or separate video and audio links for playback."""
    progressive, manifests = [], []
    for fmt, kind in _media_formats(info):
        if not (fmt.get("url") or "").startswith(_HTTP_URLS) or fmt.get("cookies"):
            continue
        if any(header.casefold() == "cookie" for header in fmt.get("http_headers") or {}):
            continue
        if height and kind != "audio" and not 0 < _height(fmt) <= height:
            continue
        protocol = (fmt.get("protocol") or "").lower()
        needs_manifest = protocol.startswith("m3u8") or protocol in _MANIFEST_PROTOCOLS
        targets = manifests if needs_manifest else progressive
        targets.append((fmt, kind))

    candidates = progressive or manifests
    combined = [fmt for fmt, kind in candidates if kind == "video+audio"]
    if combined:
        selected = [(max(combined, key=_video_rank), "video+audio")]
    else:
        videos = [fmt for fmt, kind in candidates if kind == "video"]
        audios = [fmt for fmt, kind in candidates if kind == "audio"]
        selected = []
        if videos:
            selected.append((max(videos, key=_video_rank), "video"))
        if audios:
            best_audio = max(audios, key=lambda fmt: _number(fmt.get("abr")) or _number(fmt.get("tbr")) or 0)
            selected.append((best_audio, "audio"))
    return [
        {"kind": kind, "url": fmt["url"], "height": _height(fmt) or None, "ext": fmt.get("ext") or ""}
        for fmt, kind in selected
    ]
