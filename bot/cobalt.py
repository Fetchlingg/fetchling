"""Optional HTTP-only cobalt client. No cobalt code/packages run inside the bot.

API answers are untrusted: validate every URL, fetch files here (never via yt-dlp
or Telegram), bound reads/time, and never forward API credentials to media URLs.
"""

from __future__ import annotations

import hashlib
import json
import socket
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .errors import UserFacingError
from .netguard import guard_url

JSON_CAP = 1 << 20
MEDIA_CAP = 500 * 1024 * 1024
API_TIMEOUT = 20
MEDIA_TIMEOUT = 90
MAX_ITEMS = 40
CDNS = {
    "instagram": ("cdninstagram.com", "fbcdn.net"),
    "tiktok": (
        "tiktokcdn.com",
        "tiktokcdn-us.com",
        "tiktokcdn-eu.com",
        "byteoversea.com",
        "ibytedtos.com",
        "ibyteimg.com",
        "muscdn.com",
        "musical.ly",
    ),
    "x": ("twimg.com",),
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def origin(url: str) -> tuple[str, str, int]:
    p = urlsplit(url)
    if p.username is not None or p.password is not None or not p.hostname:
        raise ValueError("invalid cobalt URL")
    return p.scheme, p.hostname.lower(), p.port or (443 if p.scheme == "https" else 80)


def validate_api_url(url: str) -> str:
    p = urlsplit(url)
    scheme, host, _port = origin(url)
    if p.query or p.fragment or p.path not in ("", "/"):
        raise ValueError("COBALT_API_URL must be an origin, without a path/query/credentials")
    if scheme != "https" and not (scheme == "http" and host in ("127.0.0.1", "::1")):
        raise ValueError("COBALT_API_URL needs HTTPS, or http://127.0.0.1:<port>")
    return url.rstrip("/") + "/"


def site_for(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    for site, roots in (
        ("instagram", ("instagram.com",)),
        ("tiktok", ("tiktok.com",)),
        ("x", ("x.com", "twitter.com")),
    ):
        if any(host == r or host.endswith("." + r) for r in roots):
            return site
    return None


def error_code(code: str) -> str:
    """Cobalt machine codes -> existing translated bot errors; never expose context."""
    code = str(code).lower()
    if ".auth." in code or code.startswith("auth."):
        return "bot_check"
    if any(s in code for s in ("private", "login", "age", "restricted", "sensitive", "content.paid")):
        return "login_required"
    if any(s in code for s in ("rate", "limit.exceeded")):
        return "rate_limited"
    if any(s in code for s in ("duration", "too_large", "too_big", "content.too_long")):
        return "too_large"
    if "geo" in code or "region" in code:
        return "geo"
    if "timeout" in code or "timed_out" in code:
        return "timeout"
    if "content.video.live" in code:
        return "live"
    if "drm" in code:
        return "drm"
    if any(s in code for s in ("not_found", "notfound", "unavailable", "no_media", "deleted")):
        return "not_found"
    if any(s in code for s in ("unsupported", "not_supported", "disabled", "link.invalid")):
        return "unsupported"
    return "bot_check"  # service/auth/extractor failure: useful existing site-block message


def media_extension(path: Path, kind: str) -> str:
    """Reject manifests/text before local ffmpeg can inspect any downloaded file."""
    with path.open("rb") as stream:
        head = stream.read(32)
    if kind == "audio" and (head.startswith(b"ID3") or (len(head) > 1 and head[0] == 255 and head[1] & 224 == 224)):
        return "mp3"
    if kind == "photo":
        if head.startswith(b"\xff\xd8\xff"):
            return "jpg"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "png"
        if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            return "webp"
        if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1"):
            return "avif" if head[8:12] in (b"avif", b"avis") else "heic"
    if kind == "gif" and head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if kind in ("video", "gif") and head[4:8] == b"ftyp":
        return "mp4"
    raise UserFacingError("unsupported", "cobalt file is not supported media")


class Client:
    def __init__(self, api_url: str, api_key: str = "", *, opener=None):
        self.api_url = validate_api_url(api_url)
        self.api_key = api_key
        self.opener = opener or OPENER

    def check_url(self, url: str, site: str = "", *, api_only: bool = False) -> None:
        try:
            target = origin(url)
            configured = origin(self.api_url)
            if target == configured:
                # Only this configured origin gets the explicit loopback exception.
                guard_url(url, allow_loopback=target[1] in ("127.0.0.1", "::1"))
                return
            if not api_only and target[0] == "https" and target[2] == 443:
                if any(target[1] == r or target[1].endswith("." + r) for r in CDNS.get(site, ())):
                    guard_url(url)
                    return
        except (ValueError, TypeError):
            pass
        raise UserFacingError("unsupported", "cobalt rejected foreign media/redirect origin")

    def _open(self, req, timeout):
        try:
            return self.opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            return e  # handle redirects/status explicitly, including JSON errors
        except (TimeoutError, socket.timeout):
            raise UserFacingError("timeout", "cobalt request timed out") from None
        except (OSError, urllib.error.URLError):
            raise UserFacingError("bot_check", "cobalt unavailable") from None

    @contextmanager
    def _response(self, req, timeout):
        try:
            with self._open(req, timeout) as res:
                yield res
        except TimeoutError:
            raise UserFacingError("timeout", "cobalt response timeout") from None
        except (OSError, urllib.error.URLError):
            raise UserFacingError("bot_check", "cobalt response failed") from None

    def request(self, url: str, *, mode: str = "video", height: int = 1080) -> dict:
        site = site_for(url)
        if not site:
            raise UserFacingError("unsupported", "cobalt source not enabled")
        guard_url(url)
        self.check_url(self.api_url, api_only=True)
        height = min(1080, max(144, height or 1080))
        quality = max(q for q in (144, 240, 360, 480, 720, 1080) if q <= height)
        payload = {
            "url": url,
            "downloadMode": "audio" if mode == "audio" else "auto",
            "audioFormat": "mp3",
            "videoQuality": str(quality),
            "alwaysProxy": True,
            "localProcessing": "disabled",
            "convertGif": False,
        }
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Api-Key " + self.api_key
        req = urllib.request.Request(self.api_url, data=json.dumps(payload).encode(), headers=headers)
        started = time.monotonic()
        with self._response(req, API_TIMEOUT) as res:
            if res.status in (301, 302, 303, 307, 308):
                raise UserFacingError("unsupported", "cobalt API redirects are refused")
            body = bytearray()
            while True:
                if time.monotonic() - started > API_TIMEOUT:
                    raise UserFacingError("timeout", "cobalt API deadline")
                chunk = res.read1(min(65536, JSON_CAP - len(body) + 1))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > JSON_CAP:
                    raise UserFacingError("too_large", "cobalt JSON exceeds cap")
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError):
                raise UserFacingError("bot_check", "cobalt invalid JSON") from None
            if not isinstance(data, dict):
                raise UserFacingError("bot_check", "cobalt invalid response")
            if data.get("status") == "error":
                err = data.get("error") or {}
                code = err.get("code", "unknown") if isinstance(err, dict) else "unknown"
                raise UserFacingError(error_code(code), "cobalt: " + str(code)[:100])
            if res.status != 200:
                raise UserFacingError("rate_limited" if res.status == 429 else "bot_check", "cobalt HTTP failure")
        status = data.get("status")
        if status in ("tunnel", "redirect"):
            items = [{"type": "audio" if mode == "audio" else "video", "url": data.get("url")}]
        elif status == "picker":
            if mode == "audio" and data.get("audio"):
                items = [{"type": "audio", "url": data["audio"]}]
            else:
                items = data.get("picker")
        else:
            # local-processing was explicitly disabled. Do not implement a second remux engine.
            raise UserFacingError("unsupported", "cobalt unsupported response status")
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
            raise UserFacingError("not_found", "cobalt empty/oversized picker")
        checked = []
        for item in items:
            if not isinstance(item, dict) or item.get("type") not in ("photo", "video", "gif", "audio"):
                raise UserFacingError("unsupported", "cobalt invalid picker item")
            media = item.get("url")
            if not isinstance(media, str):
                raise UserFacingError("unsupported", "cobalt missing media URL")
            self.check_url(media, site, api_only=status == "tunnel")
            checked.append({"url": media, "type": item["type"]})
        # Match normal extractor cache ids whenever a canonical id is available.
        import re

        pattern = {
            "instagram": r"/(?:p|reels?|tv)/([\w-]{5,40})",
            "tiktok": r"/(?:video|photo)/(\d{8,25})",
            "x": r"/status/(\d+)",
        }[site]
        match = re.search(pattern, urlsplit(url).path)
        vid = match[1] if match else hashlib.sha1(url.encode()).hexdigest()[:16]
        ext = "mp3" if mode == "audio" else "mp4"
        return {
            "id": vid,
            "title": f"{site.title()} {vid}",
            "webpage_url": url,
            "original_url": url,
            "extractor": site,
            "extractor_key": {"instagram": "Instagram", "tiktok": "TikTok", "x": "Twitter"}[site],
            "_mirror": "cobalt",
            "_cobalt_items": checked,
            "_cobalt_mode": mode,
            "_cobalt_picker": status == "picker" and not (mode == "audio" and data.get("audio")),
            "ext": ext,
            "url": checked[0]["url"],
            "formats": [
                {
                    "format_id": "cobalt",
                    "url": checked[0]["url"],
                    "ext": ext,
                    "vcodec": "none" if mode == "audio" else "h264",
                    "acodec": "mp3" if mode == "audio" else "aac",
                }
            ],
        }

    def download(self, url: str, dest: Path, *, site: str, max_bytes: int, cancel=None) -> Path:
        cap = min(max_bytes or MEDIA_CAP, MEDIA_CAP)
        deadline = time.monotonic() + MEDIA_TIMEOUT
        try:
            for hop in range(4):
                if cancel is not None and cancel.is_set():
                    raise UserFacingError("cancelled", "cobalt cancelled")
                self.check_url(url, site)
                if time.monotonic() >= deadline:
                    raise UserFacingError("timeout", "cobalt media deadline")
                # API keys never leave POST /, even for a same-origin media request.
                req = urllib.request.Request(url, headers={"Accept": "*/*"})
                with self._response(req, min(10, max(0.1, deadline - time.monotonic()))) as res:
                    if res.status in (301, 302, 303, 307, 308):
                        url = urljoin(url, res.headers.get("Location", ""))
                        self.check_url(url, site)
                        continue
                    if res.status != 200:
                        raise UserFacingError(
                            "rate_limited" if res.status == 429 else "bot_check", "cobalt media HTTP failure"
                        )
                    length = res.headers.get("Content-Length")
                    try:
                        size = int(length) if length is not None else None
                        if size is not None and size < 0:
                            raise ValueError()
                    except (ValueError, TypeError):
                        raise UserFacingError("unsupported", "cobalt invalid content length") from None
                    if size is not None and size > cap:
                        raise UserFacingError("too_large", "cobalt media exceeds cap")
                    ctype = res.headers.get("Content-Type", "").lower()
                    if any(t in ctype for t in ("text/", "json", "mpegurl", "dash+xml")):
                        raise UserFacingError("unsupported", "cobalt did not return a file")
                    total = 0
                    with dest.open("wb") as out:
                        while True:
                            if cancel is not None and cancel.is_set():
                                raise UserFacingError("cancelled", "cobalt cancelled")
                            if time.monotonic() >= deadline:
                                raise UserFacingError("timeout", "cobalt media deadline")
                            chunk = res.read1(min(65536, cap - total + 1))
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > cap:
                                raise UserFacingError("too_large", "cobalt media exceeds cap")
                            out.write(chunk)
                    if not total or (size is not None and total != size):
                        raise UserFacingError(
                            "not_found", f"cobalt empty/truncated file ({total}/{length or 'unknown'} bytes)"
                        )
                    return dest
            raise UserFacingError("unsupported", "cobalt too many redirects")
        except BaseException as exc:
            dest.unlink(missing_ok=True)
            if isinstance(exc, (TimeoutError, socket.timeout)):
                raise UserFacingError("timeout", "cobalt media timeout") from None
            raise
