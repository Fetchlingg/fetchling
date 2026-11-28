"""Embed-fixer mirrors as a second way to read a post (Instagram, TikTok, Reddit).

When yt-dlp cannot read a post from this server ("empty media response", login wall, rate limit), the public
"embed fixer" sites people use for Discord/Telegram previews (vxinstagram, eeinstagram, tnktok, vxreddit...)
often still can: they answer a preview-bot request with the post's video file. This module asks them and turns
the answer into a yt-dlp style info dict, so the rest of the bot treats it like any other extraction.

They only ever see the post's public id. They are other people's free services: each one may vanish or change,
so every provider is optional, tried in order, and any failure just moves on to the next one.

What they can NOT do: posts Instagram marks "can't be seen by certain audiences" (age-restricted) and private
accounts need a logged-in Instagram session; the fixers are logged out too. Those still need cookies.

X/Twitter has its own, older implementation in downloader.py (fxtwitter / vxtwitter JSON APIs).
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from . import provider_stats
from .errors import UserFacingError
from .netguard import guard_url

log = logging.getLogger(__name__)

# yt-dlp error codes after which a mirror is worth asking
CODES = ("login_required", "bot_check", "rate_limited", "not_found", "generic", "geo", "timeout")
BOT_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
TIMEOUT = 12
MAX_ALBUM = 20

Http = Callable[[str], "tuple[int, dict[str, str], str]"]

_IG_CDN = ("cdninstagram.com", "fbcdn.net")
_IG_POST = re.compile(r"^/(?:[A-Za-z0-9_.]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]{5,40})(?:/|$)")
_TT_VIDEO = re.compile(r"^/@([A-Za-z0-9_.-]{1,60})/video/(\d{8,25})")
_TT_SHORT_HOSTS = ("vm.tiktok.com", "vt.tiktok.com")
_REDDIT_POST = re.compile(r"/comments/([a-z0-9]{4,12})")
_META = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


# ----------------------------------------------------------------------------- small pure helpers (tested)


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _host_in(url: Any, roots: tuple[str, ...]) -> bool:
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    h = _host(url)
    return any(h == r or h.endswith("." + r) for r in roots)


def site_for(url: str) -> str | None:
    h = _host(url)
    for name, roots in (
        ("instagram", ("instagram.com",)),
        ("tiktok", ("tiktok.com",)),
        ("reddit", ("reddit.com", "redd.it")),
    ):
        if any(h == r or h.endswith("." + r) for r in roots):
            return name
    return None


def instagram_code(url: str) -> tuple[str, str] | None:
    """Instagram post URL -> (kind, shortcode); kind is "p" or "reel"."""
    if site_for(url) != "instagram":
        return None
    m = _IG_POST.match(urlparse(url).path or "")
    if not m:
        return None
    return ("p" if m.group(1) == "p" else "reel"), m.group(2)


def meta_tags(page: str) -> dict[str, str]:
    """<meta property|name="k" content="v"> -> {k: v} (first one wins, entities decoded)."""
    out: dict[str, str] = {}
    for tag in _META.findall(page or ""):
        attrs = {k.lower(): (a if a else b) for k, a, b in _ATTR.findall(tag)}
        key = attrs.get("property") or attrs.get("name")
        if key and "content" in attrs:
            out.setdefault(key.lower(), html.unescape(attrs["content"]).strip())
    return out


def _int(v: Any) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _clean(text: Any, limit: int = 100) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t[:limit].rstrip()


def _title(name: str, text: str, fallback: str) -> str:
    return " - ".join(x for x in (_clean(name, 60), _clean(text)) if x) or fallback


def video_info(
    *,
    site: str,
    extractor_key: str,
    vid: str,
    page_url: str,
    original_url: str,
    media_url: str,
    title: str,
    uploader: str | None = None,
    width: int | None = None,
    height: int | None = None,
    via: str = "",
) -> dict:
    """One ready-made mp4 -> the info dict yt-dlp's process_ie_result() accepts."""
    fmt = {
        "format_id": "mirror",
        "url": media_url,
        "ext": "mp4",
        "protocol": "https",
        "width": width,
        "height": height,
        "vcodec": "h264",
        "acodec": "aac",
    }
    return {
        "_type": "video",
        "id": vid,
        "title": title,
        "uploader": uploader,
        "webpage_url": page_url,
        "original_url": original_url,
        "extractor": site,
        "extractor_key": extractor_key,
        "webpage_url_domain": _host(page_url),
        "webpage_url_basename": vid,
        "formats": [fmt],
        "url": media_url,
        "_mirror": via,
    }


# ----------------------------------------------------------------------------- http (no redirects followed)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401
        return None


def _opener() -> urllib.request.OpenerDirector:
    from .netguard import download_proxy

    proxy = download_proxy()
    if proxy and not proxy.lower().startswith(("http://", "https://")):
        raise OSError("mirror lookups need an http(s) PROXY")  # never go around a SOCKS proxy
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}), _NoRedirect
    )


def http_get(url: str) -> tuple[int, dict[str, str], str]:
    """GET as a preview bot. Returns (status, lower-cased headers, body text up to 1 MB); never follows a
    redirect, so callers can read and check the Location themselves."""
    guard_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": BOT_UA, "Accept": "text/html,*/*"})
    try:
        with _opener().open(req, timeout=TIMEOUT) as r:  # noqa: S310 (https, guarded above)
            ctype = (r.headers.get("Content-Type") or "").lower()
            body = r.read(1 << 20).decode("utf-8", "replace") if "html" in ctype or "json" in ctype else ""
            return r.status, {k.lower(): v for k, v in r.headers.items()}, body
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, ""


def _location(http: Http, url: str, roots: tuple[str, ...]) -> tuple[str | None, dict[str, str]]:
    """Follow ONE redirect by hand: the Location if it is an https URL on one of `roots`."""
    status, headers, _body = http(url)
    loc = headers.get("location") or ""
    if status in (301, 302, 303, 307, 308) and _host_in(loc, roots):
        return loc, headers
    return None, headers


# ----------------------------------------------------------------------------- Instagram


def _ig_vx(http: Http, kind: str, code: str) -> dict | None:
    status, _h, page = http(f"https://vxinstagram.com/{kind}/{code}/")
    if status != 200:
        return None
    meta = meta_tags(page)
    video = meta.get("og:video") or meta.get("twitter:player:stream") or ""
    if not video.startswith("https://vxinstagram.com/offload/"):
        return None
    media, _hh = _location(http, video, _IG_CDN)
    if not media or ".mp4" not in urlparse(media).path:
        return None
    name = re.sub(r"\s*\(@[^)]*\)\s*$", "", meta.get("og:title") or "")
    return {
        "url": media,
        "width": _int(meta.get("og:video:width")),
        "height": _int(meta.get("og:video:height")),
        "name": name,
        "text": meta.get("og:description") or "",
    }


def _ig_instafix(host: str) -> Callable[[Http, str, str], dict | None]:
    """eeinstagram / uuinstagram (InstaFix-style): og:video is a relative /videos/<code>/<n> that redirects."""

    def provider(http: Http, kind: str, code: str) -> dict | None:
        base = f"https://{host}"
        status, _h, page = http(f"{base}/{kind}/{code}/")
        if status != 200:
            return None
        meta = meta_tags(page)
        video = meta.get("og:video") or meta.get("twitter:player:stream") or ""
        if not video:
            return None
        video = urljoin(base + "/", video)
        if not video.startswith(base + "/"):
            return None
        media, headers = _location(http, video, _IG_CDN)
        if not media or ".mp4" not in urlparse(media).path:
            return None
        return {
            "url": media,
            "width": _int(headers.get("x-video-width")),
            "height": _int(headers.get("x-video-height")),
            "name": (meta.get("twitter:title") or "").lstrip("@"),
            "text": meta.get("og:description") or "",
        }

    return provider


def _ig_kk(http: Http, kind: str, code: str) -> dict | None:
    media, _h = _location(http, f"https://kkinstagram.com/{kind}/{code}/", _IG_CDN)
    if not media or ".mp4" not in urlparse(media).path:
        return None
    return {"url": media, "width": None, "height": None, "name": "", "text": ""}


_IG_PROVIDERS: tuple[tuple[str, Callable[[Http, str, str], dict | None]], ...] = (
    ("vxinstagram.com", _ig_vx),
    ("eeinstagram.com", _ig_instafix("eeinstagram.com")),
    ("uuinstagram.com", _ig_instafix("uuinstagram.com")),
    ("kkinstagram.com", _ig_kk),
)


class IncompleteInstagramAlbum(OSError):
    """The provider did not confirm the end of the post."""


def _instagram_item(http: Http, base: str, code: str, index: int) -> tuple[str, str] | None:
    for endpoint, kind in (("videos", "video"), ("images", "photo")):
        status, headers, body = http(f"{base}/{endpoint}/{code}/{index}")
        loc = headers.get("location") or ""
        if status in (301, 302, 303, 307, 308) and _host_in(loc, _IG_CDN):
            if kind == "photo" or ".mp4" in urlparse(loc).path.lower():
                return loc, kind
        if status == 200 and not loc and not body and headers.get("content-length", "0") == "0":
            continue
        raise IncompleteInstagramAlbum(f"unexpected {endpoint} response for slide {index}: HTTP {status}")
    return None


def _instagram_may_have_second_item(http: Http, code: str, provider: str) -> bool:
    # A video preview may represent only the first slide of a carousel.
    hosts = (
        ("uuinstagram.com", "eeinstagram.com")
        if provider == "uuinstagram.com"
        else ("eeinstagram.com", "uuinstagram.com")
    )
    for host in hosts:
        try:
            return _instagram_item(http, f"https://{host}", code, 2) is not None
        except (OSError, ValueError, UserFacingError) as e:
            log.info("mirror %s could not check second slide: %s", host, type(e).__name__)
    return True


def instagram_video(url: str, http: Http = http_get) -> dict | None:
    parsed = instagram_code(url)
    if not parsed:
        return None
    kind, code = parsed
    for name, provider in _IG_PROVIDERS:
        started = time.monotonic()
        try:
            got = provider(http, kind, code)
            provider_stats.record(name, "lookup", bool(got), started)
        except Exception as e:  # noqa: BLE001
            provider_stats.record(name, "lookup", False, started)
            log.info("mirror %s failed for instagram: %s", name, type(e).__name__)
            continue
        if got:
            if kind == "p" and _instagram_may_have_second_item(http, code, name):
                return None  # use the album path instead of returning only the first video
            log.info("instagram post read via %s", name)
            return video_info(
                site="instagram",
                extractor_key="Instagram",
                vid=code,
                page_url=f"https://www.instagram.com/{kind}/{code}/",
                original_url=url,
                media_url=got["url"],
                title=_title(got["name"], got["text"], f"Instagram {code}"),
                uploader=_clean(got["name"], 60) or None,
                width=got["width"],
                height=got["height"],
                via=name,
            )
    return None


def instagram_album(url: str, http: Http = http_get) -> tuple[str, str, list[tuple[str, str]]] | None:
    """A photo post / carousel -> (shortcode, title, [(cdn url, "photo" | "video")]) in post order."""
    parsed = instagram_code(url)
    if not parsed:
        return None
    kind, code = parsed
    failure: Exception | None = None
    for host in ("eeinstagram.com", "uuinstagram.com"):
        started = time.monotonic()
        base = f"https://{host}"
        try:
            status, _h, page = http(f"{base}/{kind}/{code}/")
            if status == 429 or 500 <= status < 600:
                raise IncompleteInstagramAlbum(f"preview HTTP {status}")
            if status != 200:
                provider_stats.record(host, "lookup", False, started)
                continue
            meta = meta_tags(page)
            items: list[tuple[str, str]] = []
            for n in range(1, MAX_ALBUM + 1):
                item = _instagram_item(http, base, code, n)
                if item is None:
                    break
                items.append(item)
        except Exception as e:  # noqa: BLE001
            failure = e
            provider_stats.record(host, "lookup", False, started)
            log.info("mirror %s failed for instagram album: %s", host, type(e).__name__)
            continue
        provider_stats.record(host, "lookup", bool(items), started)
        if items:
            log.info("instagram album (%d items) read via %s", len(items), host)
            name = (meta.get("twitter:title") or "").lstrip("@")
            return code, _title(name, meta.get("og:description") or "", "Instagram post"), items
    if failure is not None:
        raise IncompleteInstagramAlbum(f"could not verify Instagram post {code}") from failure
    return None


# ----------------------------------------------------------------------------- TikTok


def _tiktok_path(url: str, http: Http) -> tuple[str, str, str] | None:
    """-> (path, user, video id); follows vm./vt. short links (up to 2 hops) to the real post."""
    for _hop in range(3):
        p = urlparse(url)
        m = _TT_VIDEO.match(p.path or "")
        if m:
            return m.group(0), m.group(1), m.group(2)
        if _host(url) not in _TT_SHORT_HOSTS and not (p.path or "").startswith("/t/"):
            return None
        loc, _h = _location(http, url, ("tiktok.com",))
        if not loc:
            return None
        url = loc
    return None


def tiktok_video(url: str, http: Http = http_get) -> dict | None:
    if site_for(url) != "tiktok":
        return None
    found = _tiktok_path(url, http)
    if not found:
        return None
    path, user, vid = found
    name = "tnktok.com"
    try:
        status, _h, page = http(f"https://www.{name}{path}")
        if status != 200:
            return None
        meta = meta_tags(page)
        video = meta.get("og:video") or meta.get("og:video:secure_url") or ""
        if not _host_in(video, (name,)):
            return None
    except Exception as e:  # noqa: BLE001
        log.info("mirror %s failed for tiktok: %s", name, type(e).__name__)
        return None
    log.info("tiktok post read via %s", name)
    text = meta.get("og:description") or meta.get("og:title") or ""
    return video_info(
        site="tiktok",
        extractor_key="TikTok",
        vid=vid,
        page_url=f"https://www.tiktok.com{path}",
        original_url=url,
        media_url=video,
        title=_title(user, text, f"TikTok {vid}"),
        uploader=user,
        width=_int(meta.get("og:video:width")),
        height=_int(meta.get("og:video:height")),
        via=name,
    )


# ----------------------------------------------------------------------------- Reddit


def reddit_video(url: str, http: Http = http_get) -> dict | None:
    if site_for(url) != "reddit" or _host(url).endswith("redd.it"):
        return None
    path = urlparse(url).path or ""
    if "/comments/" not in path and "/s/" not in path:
        return None
    name = "vxreddit.com"
    try:
        status, _h, page = http(f"https://{name}{path}")
        if status != 200:
            return None
        meta = meta_tags(page)
        video = meta.get("og:video") or meta.get("og:video:secure_url") or ""
        if not _host_in(video, (name,)):
            return None
    except Exception as e:  # noqa: BLE001
        log.info("mirror %s failed for reddit: %s", name, type(e).__name__)
        return None
    m = _REDDIT_POST.search(path) or _REDDIT_POST.search(meta.get("og:url") or "")
    vid = m.group(1) if m else hashlib.sha1(url.encode()).hexdigest()[:12]
    log.info("reddit post read via %s", name)
    return video_info(
        site="reddit",
        extractor_key="Reddit",
        vid=vid,
        page_url=url,
        original_url=url,
        media_url=video,
        title=_clean(meta.get("og:title") or meta.get("og:description"), 150) or f"Reddit post {vid}",
        width=_int(meta.get("og:video:width")),
        height=_int(meta.get("og:video:height")),
        via=name,
    )


# ----------------------------------------------------------------------------- entry point

_SITES: dict[str, Callable[..., dict | None]] = {
    "instagram": instagram_video,
    "tiktok": tiktok_video,
    "reddit": reddit_video,
}


def find_video(url: str, http: Http = http_get, *, cobalt=None) -> dict | None:
    """yt-dlp could not read `url`: the same post from an embed-fixer mirror, or None."""
    fn = _SITES.get(site_for(url) or "")
    got = None
    if fn is not None:
        started = time.monotonic()
        try:
            got = fn(url, http)
        except Exception as e:  # noqa: BLE001
            log.info("mirror lookup failed (%s)", type(e).__name__)
        if site_for(url) != "instagram":  # Instagram records individual providers above
            provider_stats.record(
                {"tiktok": "tnktok.com", "reddit": "vxreddit.com"}.get(site_for(url), "mirror"),
                "lookup",
                bool(got),
                started,
            )
    if got is not None or cobalt is None:
        return got
    return cobalt_info(cobalt, url)


def cobalt_info(client, url: str, *, mode: str = "video", height: int = 1080) -> dict | None:
    from .cobalt import site_for as cobalt_site

    if not cobalt_site(url):
        return None
    started = time.monotonic()
    try:
        info = client.request(url, mode=mode, height=height)
    except Exception:
        provider_stats.record("cobalt", "lookup", False, started)
        raise
    provider_stats.record("cobalt", "lookup", True, started)
    return info
