"""Transient LRCLIB lookups. Only song metadata leaves the bot; no user identifiers."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from difflib import SequenceMatcher
from urllib.parse import urlencode

from .netguard import guard_url
from .spotify import tokens

TTL = 1800
MAX_CACHE = 128
MAX_TEXT = 100_000


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, " ".join(tokens(a)), " ".join(tokens(b))).ratio()


def select(rows, title: str, artist: str, duration=None, album=None) -> str | None:
    """Conservative identity check, also applied to /get results."""
    best = None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("instrumental"):
            continue
        ts = similarity(title, str(row.get("trackName") or ""))
        ars = similarity(artist, str(row.get("artistName") or ""))
        if ts < 0.9 or ars < 0.85:
            continue
        variants = {"live", "remix", "cover", "acoustic", "instrumental", "slowed", "sped", "reverb", "karaoke", "demo"}
        if set(tokens(title)) & variants != set(tokens(str(row.get("trackName") or ""))) & variants:
            continue
        if duration:
            d = row.get("duration")
            if not isinstance(d, (float, int)) or not math.isfinite(d) or abs(d - duration) > 3:
                continue
        plain = row.get("plainLyrics")
        synced = row.get("syncedLyrics")
        text = plain if isinstance(plain, str) and plain.strip() else synced
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            continue
        # Remove LRC timestamps, including multiple per line and enhanced word timing.
        text = re.sub(r"\[\d{1,3}:\d{2}(?:[.:]\d+)?\]|<\d{1,3}:\d{2}(?:\.\d+)?>", "", text)
        text = re.sub(r"^\[(?:ar|al|ti|by|offset|length):.*?\]\s*$", "", text, flags=re.M | re.I).strip()
        if not text:
            continue
        rank = ts + ars + (0.1 * similarity(album, str(row.get("albumName") or "")) if album else 0)
        if best is None or rank > best[0]:
            best = rank, text
    return best[1] if best else None


def split_text(text: str, limit: int = 4000) -> list[str]:
    """Split by UTF-16 units (Telegram's length measure), preferably at line ends."""
    chunks = []
    while text:
        units = end = 0
        for c in text:
            n = 2 if ord(c) > 0xFFFF else 1
            if units + n > limit:
                break
            units += n
            end += 1
        if end == 0:
            raise ValueError("limit is too small")
        if end < len(text):
            newline = text.rfind("\n", 0, end)
            if newline > end // 2:
                end = newline + 1
        chunks.append(text[:end])
        text = text[end:]
    return chunks


class Unavailable(Exception):
    def __init__(self, retry_after=30):
        self.retry_after = retry_after


def _get(path: str):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    url = "https://lrclib.net/api/" + path
    guard_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "Fetchling/1.0 (telegram bot)"})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=5) as r:
            body = r.read(1_000_001)
            if len(body) > 1_000_000:
                raise Unavailable()
            return json.loads(body)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        try:
            delay = max(30, float(e.headers.get("Retry-After", "30")))
            if not math.isfinite(delay):
                delay = 60
        except (TypeError, ValueError):
            delay = 60
        raise Unavailable(delay) from None
    except (OSError, ValueError, TimeoutError):
        raise Unavailable() from None


class Client:
    def __init__(self, get=None, clock=time.monotonic):
        self.get = get or _get
        self.clock = clock
        self.cache = OrderedDict()
        self.lock = asyncio.Lock()
        self.next_request = 0

    async def lookup(self, title: str, artist: str, duration=None, album=None):
        if not title or not artist:
            return None
        key = (title.casefold(), artist.casefold(), duration, album)
        async with self.lock:
            now = self.clock()
            for old in list(self.cache):
                if self.cache[old][0] <= now:
                    del self.cache[old]
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key][1]
            if now < self.next_request:
                raise Unavailable(self.next_request - now)
            params = {"track_name": title[:300], "artist_name": artist[:300]}
            if album:
                params["album_name"] = album[:300]
            if duration and 1 <= duration <= 3600:
                params["duration"] = duration
            try:
                data = await asyncio.to_thread(self.get, "get?" + urlencode(params))
                found = select([data], title, artist, duration, album)
                if not found:
                    await asyncio.sleep(0.25)
                    rows = await asyncio.to_thread(self.get, "search?" + urlencode({"q": f"{title} {artist}"[:600]}))
                    found = select(rows, title, artist, duration, album)
            except Unavailable as e:
                self.next_request = self.clock() + e.retry_after
                raise
            self.next_request = self.clock() + 0.25
            self.cache[key] = (self.clock() + (TTL if found else 300), found)
            while len(self.cache) > MAX_CACHE:
                self.cache.popitem(last=False)
            return found

    async def search(self, query: str):
        """Small metadata picker for a typed lyrics query; reuse the same HTTP/throttle boundary."""
        if not 2 <= len(query.strip()) <= 200:
            return []
        async with self.lock:
            if self.clock() < self.next_request:
                raise Unavailable(self.next_request - self.clock())
            try:
                rows = await asyncio.to_thread(self.get, "search?" + urlencode({"q": query.strip()}))
            except Unavailable as exc:
                self.next_request = self.clock() + exc.retry_after
                raise
            self.next_request = self.clock() + 0.25
            choices, seen = [], set()
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                title, artist = row.get("trackName"), row.get("artistName")
                if not isinstance(title, str) or not isinstance(artist, str) or not title or not artist:
                    continue
                key = (title.casefold(), artist.casefold())
                if key not in seen and select([row], title, artist):
                    choices.append({"title": title[:300], "artist": artist[:300]})
                    seen.add(key)
                if len(choices) == 6:
                    break
            return choices
