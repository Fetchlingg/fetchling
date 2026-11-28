"""Deezer public metadata only; previews are never used as download sources."""

import json
import re
from urllib.parse import urlsplit

from . import music_http
from .errors import UserFacingError
from .spotify import MAX_TRACKS, Collection, Track

HOSTS = {"deezer.com", "www.deezer.com", "link.deezer.com", "deezer.page.link", "api.deezer.com"}
SHORT = {"link.deezer.com", "deezer.page.link"}


def parse_url(url: str) -> tuple[str, str] | None:
    try:
        p = urlsplit(url if "://" in url else "https://" + url)
        if p.hostname not in {"deezer.com", "www.deezer.com"}:
            return None
        m = re.fullmatch(r"/(?:[a-z]{2}/)?(track|album|playlist)/(\d{1,20})/?", p.path)
        return m.groups() if m else None
    except ValueError:
        return None


def is_deezer_url(url: str) -> bool:
    try:
        return urlsplit(url if "://" in url else "https://" + url).hostname in HOSTS - {"api.deezer.com"}
    except ValueError:
        return False


def _track(data: dict, album: str | None = None) -> Track | None:
    artist = data.get("artist") or {}
    title = data.get("title")
    if not isinstance(title, str) or not isinstance(artist, dict) or not artist.get("name") or not data.get("id"):
        return None
    contributors = data.get("contributors") or [artist]
    artists = [a["name"] for a in contributors if isinstance(a, dict) and isinstance(a.get("name"), str)]
    dur = data.get("duration")
    own_album = data.get("album") or {}
    return Track(
        title,
        artists,
        int(dur * 1000) if isinstance(dur, (int, float)) else 0,
        own_album.get("title", album) if isinstance(own_album, dict) else album,
        str(data["id"]),
        "deezer",
    )


def fetch(url: str, get=None) -> Collection:
    read = get or (lambda u: music_http.get(u, HOSTS))
    if urlsplit(url).hostname in SHORT:
        url, _ = read(url)
    parsed = parse_url(url)
    if not parsed:
        raise UserFacingError("unsupported", "invalid Deezer music link")
    kind, cid = parsed

    def api(path):
        try:
            data = json.loads(read("https://api.deezer.com/" + path)[1])
        except (ValueError, TypeError):
            raise UserFacingError("generic", "invalid Deezer response") from None
        if not isinstance(data, dict) or data.get("error"):
            raise UserFacingError("not_found", "Deezer metadata unavailable")
        return data

    data = api(f"{kind}/{cid}")
    coll = Collection(
        kind, cid, str(data.get("title") or "Deezer"), cover=data.get("cover_big") or data.get("picture_big")
    )
    if kind == "track":
        track = _track(data)
        coll.tracks = [track] if track else []
    else:
        # Construct pagination URLs ourselves; never fetch an API-supplied next URL.
        offset = 0
        seen = set()
        while offset < MAX_TRACKS:
            page = api(f"{kind}/{cid}/tracks?index={offset}&limit={min(100, MAX_TRACKS - offset)}")
            rows = page.get("data")
            if not isinstance(rows, list):
                raise UserFacingError("generic", "invalid Deezer track list")
            for row in rows[: MAX_TRACKS - len(coll.tracks)]:
                track = _track(row, coll.title if kind == "album" else None) if isinstance(row, dict) else None
                if track and track.id not in seen:
                    coll.tracks.append(track)
                    seen.add(track.id)
            offset += len(rows)
            if not rows or not page.get("next"):
                break
    if not coll.tracks:
        raise UserFacingError("not_found", "Deezer collection is empty")
    return coll
