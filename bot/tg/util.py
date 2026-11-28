"""Small pure helpers shared by the Telegram layer (URLs, times, formatting, safe API calls)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import logging
import re
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from pyrogram import errors as tg_errors

log = logging.getLogger(__name__)

T = TypeVar("T")

# --------------------------------------------------------------------------- URLs

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'`]+", re.IGNORECASE)
_TRACKING_PARAMS = frozenset({"si", "feature", "igshid", "igsh", "fbclid", "gclid", "pp", "ref_src", "s_cid"})
# Tracking parameters are only removed on these sites, where they are known to change nothing. Any other
# link is kept as sent: its query may be signed, or pick the content.
_TRACKING_HOSTS = ("youtube.com", "youtu.be", "spotify.com", "instagram.com", "tiktok.com", "x.com",
                   "twitter.com", "facebook.com", "fb.watch", "reddit.com", "soundcloud.com", "threads.net",
                   "threads.com", "pinterest.com", "pin.it", "vimeo.com", "twitch.tv", "bsky.app")


def _tracking_host(host: str) -> bool:
    h = host.lower()
    return any(h == d or h.endswith("." + d) for d in _TRACKING_HOSTS)
MAX_URLS_PER_MESSAGE = 5


def _clean_url_tail(url: str) -> str:
    url = url.rstrip(".,;:!?'\"»›")
    while url.endswith(")") and "(" not in url:
        url = url[:-1].rstrip(".,;:!?")
    return url


def extract_urls(text: str) -> list[str]:
    """All distinct URLs in `text`, in order (bare `www.` links get an https:// prefix)."""
    seen: dict[str, None] = {}
    for match in _URL_RE.finditer(text or ""):
        url = _clean_url_tail(match.group(0))
        if url.lower().startswith("www."):
            url = "https://" + url
        if len(url) > 8:
            seen.setdefault(url, None)
    return list(seen)


def strip_urls(text: str) -> str:
    return _URL_RE.sub(" ", text or "").strip()


# "Embed fixer" mirrors people share instead of the real site (fixupx.com/user/status/1 -> x.com/user/status/1).
# Same path, different host: rewrite them so the real site's extractor (and cache) is used.
_FIXER_HOSTS = {
    "x.com": ("fixupx.com", "fxtwitter.com", "vxtwitter.com", "fixvx.com", "twittpr.com", "xcancel.com",
              "nitter.net", "nitter.poast.org", "stupidpenisx.com"),
    "www.instagram.com": ("ddinstagram.com", "kkinstagram.com", "instagramez.com", "uuinstagram.com",
                          "d.ddinstagram.com", "vxinstagram.com", "eeinstagram.com", "instagramfix.com"),
    "www.tiktok.com": ("vxtiktok.com", "tnktok.com", "tiktxk.com", "tfxktok.com"),
    "www.reddit.com": ("rxddit.com", "vxreddit.com"),
    "bsky.app": ("fxbsky.app", "bskx.app", "vxbsky.app"),
}
_FIXER_TO_REAL = {fixer: real for real, fixers in _FIXER_HOSTS.items() for fixer in fixers}


def unfix_host(host: str) -> str:
    """fixupx.com / d.fxtwitter.com / www.ddinstagram.com ... -> the real site's host (else unchanged)."""
    h = host.lower()
    for fixer, real in _FIXER_TO_REAL.items():
        if h == fixer or h.endswith("." + fixer):
            return real
    return h


def normalize_url(url: str) -> str:
    """Drop fragment and tracking params (utm_*, si, feature, igshid, fbclid...), lowercase host, and turn
    embed-fixer mirrors (fixupx.com, ddinstagram.com...) back into the real site."""
    url = url.strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.IGNORECASE):
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    # Keep every other parameter byte for byte (signed links break if they are decoded and re-encoded).
    def tracking(pair: str) -> bool:
        k = unquote_plus(pair.split("=", 1)[0]).lower()
        return k.startswith("utm_") or k in _TRACKING_PARAMS
    host = unfix_host(parts.hostname or "")
    if _tracking_host(host):   # only where these are known to be tracking
        query = "&".join(p for p in parts.query.split("&") if p and not tracking(p))
    else:
        query = parts.query   # kept byte for byte: it may be signed
    netloc = parts.netloc
    if parts.hostname:
        userinfo, at, hostport = netloc.rpartition("@")
        netloc = userinfo + at + hostport.lower()  # only the host is case-insensitive
        if not at:
            real = unfix_host(parts.hostname)
            if real != parts.hostname.lower():
                netloc = real
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, query, ""))


def b64_encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def b64_decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode()


# --------------------------------------------------------------------------- /cut times

_TIME_RE = re.compile(r"^\d+(?::\d{1,2}){0,2}(?:\.\d+)?$")


def parse_time(text: str) -> float:
    """'90' / '1:30' / '1:02:03' / '1:30.5' -> seconds. Raises ValueError."""
    text = text.strip()
    if not _TIME_RE.match(text):
        raise ValueError("bad time")
    total = 0.0
    for part in text.split(":"):
        total = total * 60 + float(part)
    return total


def _num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:.2f}".rstrip("0").rstrip(".")


def parse_cut(args: str) -> tuple[str, str]:
    """'<url> <start>-<end>' -> (url, 'START-END' in seconds). Raises ValueError."""
    urls = extract_urls(args)
    if len(urls) != 1:
        raise ValueError("need exactly one url")
    rest = strip_urls(args).replace(" ", "")
    if "-" not in rest:
        raise ValueError("need range")
    start_s, _, end_s = rest.partition("-")
    start, end = parse_time(start_s), parse_time(end_s)
    if end <= start:
        raise ValueError("end must be after start")
    if end - start > 3 * 3600:
        raise ValueError("too long")
    return urls[0], f"{_num(start)}-{_num(end)}"


# --------------------------------------------------------------------------- formatting

def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def trim(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def fmt_duration(seconds: float | int | None) -> str:
    if not seconds or seconds < 0:
        return ""
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_size(num: float | int | None) -> str:
    if num is None:
        return ""
    n = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def fmt_date(ts: int | float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d %b %Y")


def fmt_duration_words(seconds: int) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


# --------------------------------------------------------------------------- telegram errors

BLOCKED_ERRORS: tuple[type[BaseException], ...] = (
    tg_errors.UserIsBlocked,
    tg_errors.InputUserDeactivated,
    tg_errors.PeerIdInvalid,
)


def flood_seconds(exc: BaseException) -> int:
    value = getattr(exc, "parameter", None) or getattr(exc, "value", None) or getattr(exc, "seconds", None) or 5
    try:
        return max(1, min(int(value), 3600))
    except (TypeError, ValueError):
        return 5


async def with_flood_retry(call: Callable[[], Awaitable[T]], *, retries: int = 1) -> T:
    """Await `call()`; on FloodWait sleep and retry (`retries` times)."""
    for attempt in range(retries + 1):
        try:
            return await call()
        except tg_errors.FloodWait as exc:
            if attempt >= retries:
                raise
            wait = flood_seconds(exc)
            log.warning("FloodWait %ss, retrying", wait)
            await asyncio.sleep(wait + 1)
    raise RuntimeError("unreachable")  # pragma: no cover


async def safe_call(call: Callable[[], Awaitable[T]], default: T | None = None) -> T | None:
    """Run a Telegram call, swallowing 'harmless' failures (not modified, blocked user, bad id)."""
    try:
        return await with_flood_retry(call)
    except (tg_errors.MessageNotModified, tg_errors.MessageIdInvalid, *BLOCKED_ERRORS):
        return default
    except tg_errors.RPCError:
        log.debug("telegram call failed", exc_info=True)
        return default


# --------------------------------------------------------------------------- chat action ("sending a video…")

CHAT_ACTION_EVERY = 4.5  # Telegram shows an action for ~5 s; refresh just before it fades


@contextlib.asynccontextmanager
async def chat_action(client: Any, chat_id: int, action: Any) -> AsyncIterator[None]:
    """Keep "<bot> is sending a video…" (etc.) under the bot's name while the block runs.

    Best effort: any failure (flood, user blocked the bot, no client) just stops the indicator, never the job.
    The indicator clears itself when the media message arrives (or ~5 s after the block ends)."""
    if client is None or action is None:
        yield
        return

    async def keep() -> None:
        while True:
            try:
                await client.send_chat_action(chat_id, action)
            except tg_errors.FloodWait as e:
                await asyncio.sleep(min(flood_seconds(e), 30))
                continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                return
            await asyncio.sleep(CHAT_ACTION_EVERY)

    task = asyncio.create_task(keep())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
