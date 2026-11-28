"""Apple Music links (song / album / playlist), without any Apple account or API key.

Like Spotify, the audio itself is DRM'd, so this module only reads the track list: the public web page
(music.apple.com) carries it as JSON in <script id="serialized-server-data">, and the free iTunes lookup API
answers single songs. Each song is then found on YouTube by `spotify.find_match`, exactly like a Spotify track.

Only fixed Apple hosts are ever contacted; a redirect to any other host is refused.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .errors import UserFacingError
from .spotify import MAX_TRACKS, Collection, Track

log = logging.getLogger(__name__)

HOST = "music.apple.com"
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
_DATA = re.compile(r"<script[^>]*id=[\"']serialized-server-data[\"'][^>]*>(.*?)</script>", re.S | re.I)
_PLAYLIST_ID = re.compile(r"^pl\.[A-Za-z0-9._-]{4,60}$")
_NUMERIC = re.compile(r"^\d{4,20}$")
_STOREFRONT = re.compile(r"^[a-z]{2}$")
Get = Callable[[str], str]


# --------------------------------------------------------------------------- links


def parse_url(url: str) -> tuple[str, str, str, str | None] | None:
    """music.apple.com link -> (kind, id, storefront, song id or None); kind is song | album | playlist."""
    text = (url or "").strip()
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if (parts.hostname or "").lower() != HOST:
        return None
    segs = [p for p in parts.path.split("/") if p]
    storefront = "us"
    if segs and _STOREFRONT.match(segs[0].lower()):
        storefront = segs.pop(0).lower()
    if len(segs) < 2 or segs[0] not in ("song", "album", "playlist"):
        return None
    kind, ident = segs[0], segs[-1]  # .../<kind>/<slug>/<id> or .../<kind>/<id>
    if kind == "playlist":
        return (kind, ident, storefront, None) if _PLAYLIST_ID.match(ident) else None
    if not _NUMERIC.match(ident):
        return None
    song = (parse_qs(parts.query).get("i") or [""])[0]
    if kind == "album" and _NUMERIC.match(song):
        return "song", song, storefront, song
    return kind, ident, storefront, None


def is_apple_url(url: str) -> bool:
    return parse_url(url) is not None


# --------------------------------------------------------------------------- http (Apple hosts only)


class _AppleRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        host = (urlsplit(newurl).hostname or "").lower()
        if urlsplit(newurl).scheme != "https" or not (host == "apple.com" or host.endswith(".apple.com")):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_AppleRedirects)


def _get(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "en"})
    try:
        with _OPENER.open(req, timeout=timeout) as res:  # noqa: S310 - fixed https Apple hosts
            return res.read(8_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            raise UserFacingError("not_found", f"apple music {e.code}") from None
        raise UserFacingError("generic", f"apple music http {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise UserFacingError("timeout" if isinstance(e, TimeoutError) else "generic", f"apple music: {e}") from None


# --------------------------------------------------------------------------- parsing


def _s(v: Any) -> str:
    return re.sub(r"\s+", " ", v).strip() if isinstance(v, str) else ""


def _cover(header: dict) -> str | None:
    art = (header.get("artwork") or {}).get("dictionary") if isinstance(header.get("artwork"), dict) else None
    url = art.get("url") if isinstance(art, dict) else None
    if not isinstance(url, str):
        return None
    url = url.replace("{w}", "600").replace("{h}", "600").replace("{c}", "bb").replace("{f}", "jpg")
    return url if url.startswith("https://") and ".mzstatic.com/" in url else None


def _artists(item: dict) -> list[str]:
    links = item.get("subtitleLinks")
    names = [_s(a.get("title")) for a in links if isinstance(a, dict)] if isinstance(links, list) else []
    names = [n for n in names if n]
    if names:
        return names
    one = _s(item.get("artistName"))
    return [one] if one else []


def _track(item: dict, album: str | None) -> Track | None:
    title = _s(item.get("title"))
    if not title:
        return None
    desc = item.get("contentDescriptor") if isinstance(item.get("contentDescriptor"), dict) else {}
    ident = str((desc.get("identifiers") or {}).get("storeAdamID") or "") if isinstance(desc, dict) else ""
    dur = item.get("duration") if isinstance(item.get("duration"), int) else 0
    return Track(title, _artists(item), dur, album, f"apple:{ident}" if _NUMERIC.match(ident) else None, "apple")


def parse_page(html: str, kind: str, cid: str) -> Collection:
    changed = UserFacingError("generic", "apple music page layout changed")
    m = _DATA.search(html or "")
    if not m:
        raise changed
    try:
        sections = json.loads(m.group(1))["data"][0]["data"]["sections"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise changed from None
    if not isinstance(sections, list):
        raise changed
    header: dict = {}
    items: list = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        kind_name = sec.get("itemKind")
        if kind_name == "containerDetailHeaderLockup" and not header and sec.get("items"):
            header = sec["items"][0] if isinstance(sec["items"][0], dict) else {}
        elif kind_name == "trackLockup" and not items:
            items = sec.get("items") or []
    name = _s(header.get("title"))
    album = name if kind == "album" else None
    coll = Collection(kind, cid, name or "Apple Music", cover=_cover(header))
    for it in items:
        if not isinstance(it, dict):
            continue
        track = _track(it, album)
        if track is not None:
            coll.tracks.append(track)
        if len(coll.tracks) >= MAX_TRACKS:
            break
    if not coll.tracks and items:
        raise changed
    return coll


def parse_lookup(text: str, song_id: str) -> Collection:
    """iTunes lookup JSON for one song -> a one-track collection."""
    try:
        results = json.loads(text)["results"]
    except (ValueError, KeyError, TypeError):
        raise UserFacingError("generic", "apple music lookup layout changed") from None
    for r in results if isinstance(results, list) else []:
        if isinstance(r, dict) and r.get("wrapperType") == "track" and _s(r.get("trackName")):
            artist = _s(r.get("artistName"))
            dur = r.get("trackTimeMillis") if isinstance(r.get("trackTimeMillis"), int) else 0
            track = Track(
                _s(r["trackName"]),
                [artist] if artist else [],
                dur,
                _s(r.get("collectionName")) or None,
                f"apple:{song_id}",
                "apple",
            )
            return Collection("track", song_id, track.title, [track])
    raise UserFacingError("not_found", "apple music song not found")


def fetch(url: str, get: Get = _get) -> Collection:
    """Blocking: Apple Music link -> its tracks. Run it in an executor."""
    parsed = parse_url(url)
    if not parsed:
        raise UserFacingError("unsupported", "not an apple music song/album/playlist link")
    kind, cid, storefront, song = parsed
    if kind == "song":
        sid = song or cid
        coll = parse_lookup(get(f"https://itunes.apple.com/lookup?id={sid}&country={storefront}&entity=song"), sid)
    else:
        coll = parse_page(get(f"https://{HOST}/{storefront}/{kind}/{cid}"), kind, cid)
    if not coll.tracks:
        raise UserFacingError("not_found", f"apple music {kind} has no tracks")
    return coll
