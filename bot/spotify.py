"""Spotify track / album / playlist links, without any Spotify credentials.

The track list comes from Spotify's public embed page
(open.spotify.com/embed/<kind>/<id>), which carries it as Next.js page data. Spotify audio itself is DRM'd,
so each song is found on YouTube (a yt-dlp search) and scored against title, artists and duration; anything
below MATCH_THRESHOLD is treated as "no reliable match" rather than sending the wrong song.

Note: the embed page lists at most ~100 tracks of a big playlist (Spotify's limit, not ours).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .errors import UserFacingError

if TYPE_CHECKING:  # pragma: no cover
    from .downloader import Downloader

log = logging.getLogger(__name__)

MAX_TRACKS = 200
MATCH_THRESHOLD = 55
_ID = re.compile(r"^[A-Za-z0-9]{22}$")
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
_NEXT_DATA = re.compile(r"<script[^>]*id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>", re.S | re.I)
_SHORT_HOSTS = ("spotify.link", "spotify.app.link")
_MUSIC_SEARCH_LOCK = threading.Lock()


@dataclass
class Track:
    title: str
    artists: list[str]
    duration_ms: int = 0
    album: str | None = None
    id: str | None = None
    src: str = "spotify"  # where the track list came from: spotify | apple (Apple Music, bot/applemusic.py)

    @property
    def url(self) -> str:
        if not self.id or self.src != "spotify":
            return ""
        return f"https://open.spotify.com/track/{self.id}"

    @property
    def performer(self) -> str:
        return ", ".join(self.artists[:3])

    @property
    def label(self) -> str:
        return f"{self.performer} - {self.title}" if self.artists else self.title

    def digest(self) -> str:
        """10-hex cache-key suffix: a Spotify request gets its own cache entry (Spotify title/artist on the file)."""
        return hashlib.sha1(f"{self.src}:{self.id or self.label}".encode()).hexdigest()[:10]


@dataclass
class Collection:
    kind: str  # track | album | playlist
    id: str
    title: str
    tracks: list[Track] = field(default_factory=list)
    cover: str | None = None


# --------------------------------------------------------------------------- links


def parse_url(url: str) -> tuple[str, str] | None:
    """open.spotify.com/[intl-xx/]{track|album|playlist}/<22-char id> -> (kind, id); anything else None."""
    text = (url or "").strip()
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if (parts.hostname or "").lower() != "open.spotify.com":
        return None
    segs = [p for p in parts.path.split("/") if p]
    if segs and re.fullmatch(r"intl-[a-z]{2}(-[a-z]{2})?", segs[0], re.I):
        segs.pop(0)
    if len(segs) != 2 or segs[0] not in ("track", "album", "playlist") or not _ID.match(segs[1]):
        return None
    return segs[0], segs[1]


def _is_short(url: str) -> bool:
    try:
        host = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    except ValueError:
        return False
    return host in _SHORT_HOSTS


def is_spotify_url(url: str) -> bool:
    """Spotify link, or an Apple Music one: both are music-only sources handled by the same song matcher."""
    from . import applemusic, deezer, tidal

    return (
        parse_url(url) is not None
        or _is_short(url)
        or applemusic.is_apple_url(url)
        or deezer.is_deezer_url(url)
        or tidal.is_tidal_url(url)
    )


def _get(url: str, timeout: float = 20.0) -> tuple[str, str]:
    """GET -> (final url, body). Only ever called with Spotify hosts (fixed above), never user-chosen ones."""
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "en"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310 - fixed https Spotify hosts
            return res.geturl(), res.read(4_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UserFacingError("not_found", "spotify 404") from None
        raise UserFacingError("generic", f"spotify http {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise UserFacingError("timeout" if isinstance(e, TimeoutError) else "generic", f"spotify: {e}") from None


def _resolve_short(url: str) -> str:
    """spotify.link/... is a redirect to open.spotify.com; follow it (urllib follows 30x) and read the result."""
    final, body = _get(url)
    if parse_url(final):
        return final
    m = re.search(r"https://open\.spotify\.com/(?:intl-[a-z-]+/)?(?:track|album|playlist)/[A-Za-z0-9]{22}", body)
    if m:
        return m.group(0)
    raise UserFacingError("unsupported", "spotify short link did not resolve")


# --------------------------------------------------------------------------- embed parsing


def _s(v: Any) -> str:
    return re.sub(r"\s+", " ", v).strip() if isinstance(v, str) else ""


def _track_id(uri: Any) -> str | None:
    m = re.fullmatch(r"spotify:track:([A-Za-z0-9]{22})", uri) if isinstance(uri, str) else None
    return m.group(1) if m else None


def _cover(entity: dict) -> str | None:
    imgs = (entity.get("visualIdentity") or {}).get("image") if isinstance(entity.get("visualIdentity"), dict) else None
    if isinstance(imgs, list):
        best = max(
            (i for i in imgs if isinstance(i, dict) and i.get("url")),
            key=lambda i: i.get("maxWidth") or 0,
            default=None,
        )
        if best:
            return best["url"]
    return None


def parse_embed(html: str, kind: str, cid: str) -> Collection:
    changed = UserFacingError("generic", "spotify embed layout changed")
    m = _NEXT_DATA.search(html or "")
    if not m:
        raise changed
    try:
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    except (ValueError, KeyError, TypeError):
        raise changed from None
    if not isinstance(entity, dict):
        raise changed
    name = _s(entity.get("name")) or _s(entity.get("title"))
    coll = Collection(kind, cid, name or "Spotify", cover=_cover(entity))
    if kind == "track":
        if not name:
            raise changed
        artists = [_s(a.get("name")) for a in entity.get("artists") or [] if isinstance(a, dict)]
        dur = entity.get("duration") if isinstance(entity.get("duration"), int) else 0
        coll.tracks = [Track(name, [a for a in artists if a], dur, None, _track_id(entity.get("uri")) or cid)]
        return coll
    items = entity.get("trackList")
    if not isinstance(items, list):
        raise changed
    album = name if kind == "album" else None
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("entityType") not in (None, "track"):  # podcast episodes in playlists: not songs on YouTube
            continue
        title = _s(it.get("title"))
        if not title:
            continue
        artists = [a for a in re.split(r"\s*,\s*", _s(it.get("subtitle"))) if a]
        dur = it.get("duration") if isinstance(it.get("duration"), int) else 0
        coll.tracks.append(Track(title, artists, dur, album, _track_id(it.get("uri"))))
        if len(coll.tracks) >= MAX_TRACKS:
            break
    if not coll.tracks and items:
        raise changed
    return coll


def fetch(url: str) -> Collection:
    """Blocking: Spotify (or Apple Music) link -> its tracks. Run it in an executor."""
    from . import applemusic, deezer, tidal

    if deezer.is_deezer_url(url):
        return deezer.fetch(url)
    if tidal.is_tidal_url(url):
        return tidal.fetch(url)
    if applemusic.is_apple_url(url):
        return applemusic.fetch(url)
    if _is_short(url):
        url = _resolve_short(url)
    parsed = parse_url(url)
    if not parsed:
        raise UserFacingError("unsupported", "not a spotify track/album/playlist link")
    kind, cid = parsed
    _, html = _get(f"https://open.spotify.com/embed/{kind}/{cid}")
    coll = parse_embed(html, kind, cid)
    if not coll.tracks:
        raise UserFacingError("not_found", f"spotify {kind} has no tracks")
    return coll


# --------------------------------------------------------------------------- matching (port of scoreMatch)

_STOP = {
    "feat",
    "ft",
    "featuring",
    "with",
    "the",
    "a",
    "an",
    "and",
    "x",
    "vs",
    "official",
    "video",
    "audio",
    "lyrics",
    "lyric",
    "music",
    "hd",
    "hq",
    "remastered",
    "remaster",
    "version",
}
_VARIANTS = ("cover", "karaoke", "live", "remix", "slowed", "8d", "instrumental", "nightcore", "reverb", "sped")


def tokens(text: str) -> list[str]:
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return [w for w in re.sub(r"[^\w]+", " ", t).replace("_", " ").split() if w]


def _overlap(wanted: list[str], hay: set[str]) -> float:
    words = [w for w in wanted if w not in _STOP] or wanted
    if not words:
        return 0.0
    return sum(1 for w in words if w in hay) / len(words)


def score(track: Track, title: str, uploader: str | None, duration: float | None) -> float:
    """~0..105: title words (50) + artist words (30) + duration (20) + official channel (5); variants -50."""
    tw, uw = tokens(title), tokens(uploader or "")
    hay = set(tw) | set(uw)
    wanted = tokens(track.title)
    if not tw or not wanted:
        return 0.0
    if any(w not in _STOP for w in wanted):
        title_overlap = _overlap(wanted, hay)
    else:
        # For "The" or "X", an isolated title segment is evidence; a stray token is not.
        bare = re.split(r"\s*[\[(]", title, maxsplit=1)[0]
        segments = re.split(r"\s+(?:-|–|—|\|)\s+", bare)
        title_overlap = float(any(tokens(segment) == wanted for segment in segments))
    if not title_overlap:
        return 0.0
    s = 50 * title_overlap
    if track.artists:
        main = _overlap(tokens(track.artists[0]), hay)
        rest = _overlap([w for a in track.artists[1:] for w in tokens(a)], hay) if len(track.artists) > 1 else main
        s += 24 * main + 6 * rest
    if duration and duration > 0 and track.duration_ms > 0:
        diff = abs(duration - track.duration_ms / 1000)
        s += 20 if diff <= 3 else max(-60.0, 20 - (diff - 3) * 2)
    tset, wset = set(tw), set(wanted)
    for v in _VARIANTS:
        if v in tset and v not in wset:
            s -= 50
    up = (uploader or "").lower()
    if up.endswith(" - topic") or up.endswith("vevo"):
        s += 5
    # Measured on a real server: selects original audio over a lyric re-upload/video intro.
    if s >= 80 and ("official audio" in title.lower() or up.endswith(" - topic")):
        s += 3
    return round(s, 1)


def _music_search(query: str) -> list[dict]:
    """Optional MIT ytmusicapi; no credentials, disk state, or user-specific headers."""
    try:
        import requests
        from ytmusicapi import YTMusic
    except ImportError:
        return []

    class BoundedSession(requests.Session):
        def request(self, *args, **kwargs):
            kwargs["timeout"] = 5
            return super().request(*args, **kwargs)

        def send(self, request, **kwargs):
            from .music_http import allowed
            from .netguard import guard_url

            if not allowed(request.url, {"music.youtube.com", "www.youtube.com", "youtubei.googleapis.com"}):
                raise ValueError("music search host not allowed")
            guard_url(request.url)
            kwargs["allow_redirects"] = False
            return super().send(request, **kwargs)

    # A client per search avoids sharing mutable sessions across prefetch workers.
    with _MUSIC_SEARCH_LOCK:
        session = BoundedSession()
        try:
            client = YTMusic(requests_session=session)
            rows = client.search(query, filter="songs", limit=5)
            return [
                {
                    "url": f"https://www.youtube.com/watch?v={r['videoId']}",
                    "title": r.get("title") or "",
                    "uploader": ", ".join(a["name"] for a in r.get("artists", []) if a.get("name")),
                    "duration": r.get("duration_seconds"),
                }
                for r in rows[:5]
                if re.fullmatch(r"[\w-]{11}", str(r.get("videoId", "")))
            ]
        except Exception as exc:
            log.info("YouTube Music search unavailable; using yt-dlp: %s", type(exc).__name__)
            return []
        finally:
            session.close()


async def find_match(downloader: "Downloader", track: Track) -> str | None:
    """Best YouTube URL for `track`, or None when no result is a reliable match."""
    query = re.sub(r"\s+", " ", f"{' '.join(track.artists[:2])} - {track.title}").strip()
    music = await asyncio.to_thread(_music_search, query)
    reliable = []
    for r in music:
        artist = _overlap(tokens(track.artists[0]), set(tokens(r["uploader"]))) if track.artists else 0
        title = _overlap(tokens(track.title), set(tokens(r["title"])))
        dur = r.get("duration")
        if artist < 0.8 or title < 0.8 or (track.duration_ms and (not dur or abs(dur - track.duration_ms / 1000) > 6)):
            continue
        sc = score(track, r["title"], r["uploader"], dur)
        if sc >= 80:
            reliable.append((sc, r["url"]))
    if reliable:
        best_music = max(reliable, key=lambda r: r[0])
        log.info("music song match found (score %.1f)", best_music[0])
        return best_music[1]
    results = await downloader.search(query, 5)
    best: tuple[float, str] | None = None
    for r in results:
        if not r.get("url") or not r.get("title"):
            continue
        sc = score(track, r["title"], r.get("uploader"), r.get("duration"))
        if best is None or sc > best[0]:
            best = (sc, r["url"])
    if best and best[0] >= MATCH_THRESHOLD:
        log.info("music match found (score %.1f)", best[0])
        return best[1]
    log.info("music: no reliable match (best %s)", best[0] if best else None)
    return None
