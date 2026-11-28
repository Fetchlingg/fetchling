"""Tidal public single-track JSON-LD, without authentication.

Collections are deliberately refused: the public pages do not reliably expose
complete track lists to anonymous datacenter clients.
"""

import json
import re
from urllib.parse import urlsplit

from . import music_http
from .errors import UserFacingError
from .spotify import Collection, Track

HOSTS = {"tidal.com", "www.tidal.com", "listen.tidal.com", "embed.tidal.com"}


def is_tidal_url(url: str) -> bool:
    try:
        return urlsplit(url if "://" in url else "https://" + url).hostname in HOSTS
    except ValueError:
        return False


def parse_url(url: str) -> tuple[str, str] | None:
    try:
        p = urlsplit(url if "://" in url else "https://" + url)
        if p.hostname not in HOSTS:
            return None
        m = re.fullmatch(r"/(?:browse/)?(track|album|playlist)/([\w-]{1,64})/?", p.path)
        if m and (m[1] == "playlist" or m[2].isdigit()):
            return m.groups()
    except ValueError:
        pass
    return None


def parse_page(page: str, cid: str) -> Collection:
    def nodes(obj):
        if isinstance(obj, list):
            for item in obj:
                yield from nodes(item)
        elif isinstance(obj, dict):
            yield obj
            yield from nodes(obj.get("@graph"))

    for raw in re.findall(r"<script[^>]*type=[\"\']application/ld\+json[\"\'][^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for item in nodes(data):
            if item.get("@type") != "MusicRecording":
                continue
            artist = item.get("byArtist") or item.get("byGroup")
            artists = artist if isinstance(artist, list) else [artist]
            names = [a["name"] for a in artists if isinstance(a, dict) and isinstance(a.get("name"), str)]
            name = item.get("name")
            if not isinstance(name, str) or not names:
                continue
            duration = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", str(item.get("duration", "")))
            seconds = (
                sum(float(v or 0) * scale for v, scale in zip(duration.groups(), (3600, 60, 1))) if duration else 0
            )
            album = item.get("inAlbum")
            track = Track(
                name, names, int(seconds * 1000), album.get("name") if isinstance(album, dict) else None, cid, "tidal"
            )
            return Collection(
                "track", cid, name, [track], item.get("image") if isinstance(item.get("image"), str) else None
            )
    raise UserFacingError("music_unsupported", "Tidal page has no reliable public track metadata")


def fetch(url: str, get=None) -> Collection:
    parsed = parse_url(url)
    if not parsed or parsed[0] != "track":
        raise UserFacingError("music_unsupported", "Tidal albums/playlists require unavailable public metadata")
    cid = parsed[1]
    read = get or (lambda u: music_http.get(u, HOSTS))
    try:
        _, page = read(f"https://tidal.com/track/{cid}")
        return parse_page(page, cid)
    except UserFacingError:
        raise UserFacingError("music_unsupported", "Tidal public metadata unavailable") from None
