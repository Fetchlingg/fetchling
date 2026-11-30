"""Photo posts and albums (X, Instagram, TikTok slideshows, Reddit galleries, and whatever gallery-dl knows).

yt-dlp only does video/audio, so a photo post fails there ("Unsupported URL", "No video could be found",
"There is no video in this post"). The pipeline then asks this module, which returns the post's images (and any
videos mixed into the album) as files in the job folder, to be sent as a Telegram album.

Sources, in order:
  * X: fxtwitter and vxtwitter (work without a login, also for sensitive posts), then gallery-dl;
  * Reddit: the post's own JSON (with the bot's Reddit cookies + a browser TLS fingerprint, like yt-dlp);
  * Instagram without Instagram cookies: an embed-fixer mirror (whole carousel), else the public embed page
    (first image only);
  * everything else, and Instagram with cookies: gallery-dl (TikTok slideshows, carousels, Pinterest, Imgur...).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any
from urllib.parse import urlparse

from . import mirrors, provider_stats
from .downloader import _X_MIRRORS, _is_youtube_host, _twimg, guard_url, x_status_id
from .errors import UserFacingError

log = logging.getLogger(__name__)

MAX_ITEMS = 40  # 4 albums of 10
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif", ".bmp"}
CONVERT_EXTS = {".webp", ".heic", ".heif", ".avif", ".bmp"}  # Telegram photos: send these as JPEG
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
ANIM_EXTS = {".gif"}
TRY_CODES = ("unsupported", "not_found", "generic", "login_required", "rate_limited", "bot_check")
GALLERY_DL_TIMEOUT = 150
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"


@dataclass
class Album:
    key: str  # cache key, "photos:<site>:<id>"
    title: str
    items: list[tuple[Path, str]] = field(default_factory=list)  # (file, "photo" | "video" | "animation")

    complete: bool = True

    @property
    def total_size(self) -> int:
        return sum(p.stat().st_size for p, _ in self.items if p.exists())


def worth_trying(code: str, url: str) -> bool:
    """After yt-dlp failed with `code`: could this be a photo post?"""
    return code in TRY_CODES and not _is_youtube_host(url) and "spotify.com" not in url and "music.apple.com" not in url


def site_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for name, roots in (
        ("x", ("x.com", "twitter.com")),
        ("instagram", ("instagram.com",)),
        ("tiktok", ("tiktok.com",)),
        ("reddit", ("reddit.com", "redd.it")),
    ):
        if any(host == r or host.endswith("." + r) for r in roots):
            return name
    return host.removeprefix("www.") or "web"


def key_for(url: str) -> str:
    tid = x_status_id(url)
    if tid:
        return f"photos:x:{tid}"
    ig = mirrors.instagram_code(url)
    if ig:
        return f"photos:instagram:{ig[1]}"
    return f"photos:{site_of(url)}:{hashlib.sha1(url.encode()).hexdigest()[:16]}"


def kind_of(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in PHOTO_EXTS:
        return "photo"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in ANIM_EXTS:
        return "animation"
    return None


def _title(*parts: Any) -> str:
    for p in parts:
        if isinstance(p, str):
            t = re.sub(r"\s*https://t\.co/\S+", "", p).strip()
            t = re.sub(r"\s+", " ", t)
            if t:
                return t[:200]
    return ""


# ----------------------------------------------------------------------------- source parsers (pure, tested)


def x_photo_items(data: dict) -> tuple[str, list[tuple[str, str]]]:
    """fxtwitter JSON -> (title, [(url, kind)]) for every photo / video / gif of the post, in order."""
    t = (data or {}).get("tweet") or {}
    if not t and isinstance((data or {}).get("media_extended"), list):
        t = {
            "text": data.get("text"),
            "author": {"name": data.get("user_name")},
            "media": {
                "all": [
                    {**m, "type": "photo" if m.get("type") == "image" else m.get("type")}
                    for m in data["media_extended"]
                    if isinstance(m, dict)
                ]
            },
        }
    author = t.get("author") or {}
    title = " - ".join(x for x in (author.get("name"), _title(t.get("text"))) if x)
    out: list[tuple[str, str]] = []
    for m in (t.get("media") or {}).get("all") or []:
        if not isinstance(m, dict):
            continue
        u, typ = m.get("url"), m.get("type")
        if typ == "photo" and _twimg(u):
            # pbs.twimg.com/media/ID.jpg -> the original size
            out.append(
                (re.sub(r"(\.(?:jpe?g|png|webp))(?:\?.*)?$", r"\1?name=orig", u) if "/media/" in u else u, "photo")
            )
        elif typ in ("video", "gif"):
            best = max(
                (
                    f
                    for f in (m.get("formats") or [])
                    if isinstance(f, dict) and f.get("container") == "mp4" and _twimg(f.get("url"))
                ),
                key=lambda f: f.get("bitrate") or 0,
                default=None,
            )
            vu = best["url"] if best else u
            if _twimg(vu) and ".m3u8" not in vu:
                out.append((vu, "video"))
    return title, out


def reddit_items(post: dict) -> tuple[str, list[tuple[str, str]]]:
    """One Reddit post (the `data` of a t3 child) -> (title, [(url, kind)])."""
    title = _title(post.get("title"))
    mm = post.get("media_metadata") or {}
    out: list[tuple[str, str]] = []
    if post.get("is_gallery") and mm:
        order = [i.get("media_id") for i in ((post.get("gallery_data") or {}).get("items") or [])] or list(mm)
        for mid in order:
            meta = mm.get(mid) or {}
            if meta.get("status") not in (None, "valid"):
                continue
            s = meta.get("s") or {}
            if meta.get("e") == "AnimatedImage":
                u = (s.get("mp4") or s.get("gif") or "").replace("&amp;", "&")
                if u:
                    out.append((u, "video" if s.get("mp4") else "animation"))
                continue
            ext = {"image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(meta.get("m") or "", "jpg")
            out.append((f"https://i.redd.it/{mid}.{ext}", "animation" if ext == "gif" else "photo"))
        return title, out
    u = post.get("url_overridden_by_dest") or post.get("url") or ""
    host = (urlparse(u).hostname or "").lower()
    if host in ("i.redd.it", "i.imgur.com") and re.search(r"\.(jpe?g|png|webp|gif)$", u, re.I):
        out.append((u, "animation" if u.lower().endswith(".gif") else "photo"))
    elif post.get("post_hint") == "image":
        img = (((post.get("preview") or {}).get("images") or [{}])[0].get("source") or {}).get("url")
        if img:
            out.append((img.replace("&amp;", "&"), "photo"))
    return title, out


def instagram_embed_items(html: str) -> tuple[str, list[tuple[str, str]]]:
    """Instagram's public embed page -> (caption, [(first image url, "photo")])."""
    out = []
    m = re.search(r'class="EmbeddedMediaImage"[^>]*?src="([^"]+)"', html) or re.search(
        r'<img[^>]+class="EmbeddedMediaImage"[^>]*?src="([^"]+)"', html
    )
    if m:
        out.append((m.group(1).replace("&amp;", "&"), "photo"))
    cap = re.search(r'class="Caption"[^>]*>(.*?)</div>', html, re.S)
    text = ""
    if cap:
        text = re.sub(r"<[^>]+>", " ", cap.group(1))
        text = re.sub(r"&#?\w+;", " ", text)
    return _title(text), out


# ----------------------------------------------------------------------------- fetcher


class IncompleteAlbum(OSError):
    """An item in a discovered album could not be downloaded."""

    def __init__(self, message: str, album: Album | None = None) -> None:
        super().__init__(message)
        self.album = album


def _dir_bytes(folder: Path) -> int:
    total = 0
    for p in folder.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


class PhotoFetcher:
    def __init__(
        self, cookies: Any, ffmpeg: str = "ffmpeg", *, use_mirrors: bool = True, cobalt=None, job_cap_bytes: int = 0
    ) -> None:
        self.cookies = cookies
        self.job_cap_bytes = max(0, int(job_cap_bytes or 0))  # all files of one album together (0 = no cap)
        self.ffmpeg = ffmpeg
        self.use_mirrors = use_mirrors
        self.cobalt = cobalt

    async def fetch(self, url: str, job_dir: Path, *, max_bytes: int, cancel: threading.Event) -> Album | None:
        return await asyncio.get_running_loop().run_in_executor(
            None, self.fetch_sync, url, Path(job_dir), max_bytes, cancel
        )

    # -- http
    @staticmethod
    def _session(cookies: list | None = None) -> Any:
        try:
            from curl_cffi import requests as cr

            s = cr.Session(impersonate="chrome")
        except Exception:  # noqa: BLE001
            import requests as cr  # type: ignore  # pragma: no cover - curl_cffi is a dependency of yt-dlp[curl-cffi]

            s = cr.Session()
            s.headers["User-Agent"] = UA
        from .netguard import download_proxy

        if download_proxy():  # the owner's PROXY: media hosts never see this server's own address
            s.proxies = {"http": download_proxy(), "https": download_proxy()}
        s.fl_cookies = list(cookies or [])  # sent by hand per request: see _cookie_header
        return s

    @staticmethod
    def _cookie_header(sess: Any, url: str) -> dict:
        """The Cookie header for `url`, built the way a browser would: a host-only cookie only for its exact
        host, a domain cookie for that domain and its subdomains, path prefix, Secure only over https, and
        nothing expired. (Copying them into the HTTP client's jar loses the host-only and expiry flags.)"""
        parts = urlparse(url)
        host, path, now = (parts.hostname or "").lower(), parts.path or "/", time.time()
        pairs = []
        for c in getattr(sess, "fl_cookies", []):
            dom = (c.domain or "").lower()
            if dom.startswith("."):
                if not (host == dom[1:] or host.endswith(dom)):
                    continue
            elif host != dom:
                continue
            if not path.startswith(c.path or "/") or (c.secure and parts.scheme != "https"):
                continue
            if c.expires and c.expires < now:
                continue
            pairs.append(f"{c.name}={c.value}")
        return {"Cookie": "; ".join(pairs)} if pairs else {}

    def _cookie_dict(self, job_dir: Path, domain: str) -> list:
        """The cookie objects for `domain` (unexpired), with their domain/path/secure attributes intact."""
        path = self.cookies.job_cookiefile(job_dir) if self.cookies else None
        if not path:
            return []
        import http.cookiejar

        jar = http.cookiejar.MozillaCookieJar(str(path))
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            return []
        now = time.time()
        return [
            c
            for c in jar
            if (c.domain.lstrip(".") == domain or c.domain.lstrip(".").endswith("." + domain))
            and not (c.expires and c.expires < now)
        ]

    def _get_json(self, sess: Any, url: str) -> Any:
        guard_url(url)
        hdr = self._cookie_header(sess, url)
        r = sess.get(url, timeout=20, allow_redirects=False, headers=hdr)  # a redirect would carry cookies off
        if r.status_code == 429:  # brief throttling (Reddit): one more try after a pause
            time.sleep(4)
            r = sess.get(url, timeout=20, allow_redirects=False, headers=hdr)
        if r.status_code != 200:
            raise UserFacingError("not_found", f"HTTP {r.status_code} from {urlparse(url).hostname}")
        return r.json()

    def _download(self, sess: Any, url: str, dest: Path, max_bytes: int, cancel: threading.Event) -> Path | None:
        r = None
        for _hop in range(6):  # follow redirects ourselves so every hop passes the network guard
            guard_url(url)
            r = sess.get(
                url,
                timeout=60,
                stream=True,
                allow_redirects=False,
                headers={"Referer": "https://" + (urlparse(url).hostname or "")},
            )
            loc = r.headers.get("Location") if 300 <= r.status_code < 400 else None
            if not loc:
                break
            r.close()
            from urllib.parse import urljoin

            url = urljoin(url, loc)
        try:
            if r.status_code != 200:
                log.info("photos: HTTP %s for %s", r.status_code, url[:120])
                return None
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/webp": ".webp",
                "image/gif": ".gif",
                "image/heic": ".heic",
                "image/avif": ".avif",
                "video/mp4": ".mp4",
            }.get(ctype)
            if ext is None:
                m = re.search(r"\.(jpe?g|png|webp|gif|mp4|heic|avif)(?:$|\?)", urlparse(url).path + "?", re.I)
                ext = "." + m.group(1).lower().replace("jpeg", "jpg") if m else ".jpg"
            dest = dest.with_suffix(ext)
            n = 0
            with open(dest, "wb") as fp:
                for chunk in r.iter_content(chunk_size=256 * 1024):
                    if cancel.is_set():
                        raise UserFacingError("cancelled", "cancelled by user")
                    n += len(chunk)
                    if max_bytes and n > max_bytes:
                        log.info("photos: %s is over the size limit, skipped", url[:120])
                        fp.close()
                        dest.unlink(missing_ok=True)
                        return None
                    fp.write(chunk)
            return dest if n else None
        finally:
            r.close()

    def _download_all(
        self,
        sess: Any,
        album: Album,
        items: list[tuple[str, str]],
        job_dir: Path,
        max_bytes: int,
        cancel: threading.Event,
    ) -> Album:
        left = self.job_cap_bytes - _dir_bytes(job_dir)  # the whole job folder counts, earlier tries included
        for i, (u, kind) in enumerate(items[:MAX_ITEMS], 1):
            if cancel.is_set():
                raise UserFacingError("cancelled", "cancelled by user")
            limit = max_bytes
            if self.job_cap_bytes:
                if left <= 0:
                    raise IncompleteAlbum("album is over the disk cap")
                limit = min(limit, left) if limit else left
            try:
                p = self._download(sess, u, job_dir / f"{i:03d}", limit, cancel)
            except UserFacingError:
                raise
            except Exception as e:  # noqa: BLE001
                log.info("photos: could not fetch item %d (%s): %s", i, u[:100], str(e)[:160])
                raise IncompleteAlbum(f"could not fetch item {i}", album) from e
            if p is None:
                raise IncompleteAlbum(f"could not fetch item {i}", album)
            left -= p.stat().st_size
            album.items.append((p, kind_of(p) or kind))
        return album

    # -- sources
    def _from_x(self, url: str, job_dir: Path, max_bytes: int, cancel: threading.Event) -> Album | None:
        tid = x_status_id(url)
        if not tid:
            return None
        sess = self._session()
        for template in _X_MIRRORS:
            api = template.format(id=tid)
            started = time.monotonic()
            try:
                status, _headers, body = mirrors.http_get(api)
                title, items = x_photo_items(json.loads(body)) if status == 200 else ("", [])
            except Exception:
                provider_stats.record(urlparse(api).hostname, "lookup", False, started)
                continue
            provider_stats.record(urlparse(api).hostname, "lookup", bool(items), started)
            if items:
                album = Album(f"photos:x:{tid}", title or f"X post {tid}")
                return self._download_all(sess, album, items, job_dir, max_bytes, cancel)
        return None

    def _from_reddit(self, url: str, job_dir: Path, max_bytes: int, cancel: threading.Event) -> Album | None:
        sess = self._session(self._cookie_dict(job_dir, "reddit.com"))
        try:
            sess.get(
                "https://old.reddit.com/",
                timeout=15,
                allow_redirects=False,
                headers=self._cookie_header(sess, "https://old.reddit.com/"),
            )  # sets the session cookies reddit expects
        except Exception:  # noqa: BLE001
            pass
        final = url
        if "/s/" in urlparse(url).path:  # share link: follow it to the post, https only, each hop checked
            final = url if url.startswith("https://") else "https://" + url.split("://", 1)[-1]
            from urllib.parse import urljoin

            hop = self._session()  # share-link hops can leave reddit.com: never send the cookies there
            for _hop in range(6):
                guard_url(final)
                r = hop.get(final, timeout=20, allow_redirects=False)
                loc = r.headers.get("Location") if 300 <= r.status_code < 400 else None
                r.close()
                if not loc:
                    break
                final = urljoin(final, loc)
                if not final.startswith("https://"):
                    return None
        m = re.search(r"/(?:comments|gallery)/([a-z0-9]{4,12})", final) or re.match(
            r"https?://redd\.it/([a-z0-9]{4,12})", final
        )
        if not m:
            return None
        pid = m.group(1)
        data = self._get_json(sess, f"https://www.reddit.com/comments/{pid}/.json?raw_json=1")
        post = data[0]["data"]["children"][0]["data"]
        if post.get("crosspost_parent_list"):
            post = post["crosspost_parent_list"][0]
        title, items = reddit_items(post)
        if not items:
            return None
        album = Album(f"photos:reddit:{pid}", title or f"Reddit post {pid}")
        return self._download_all(self._session(), album, items, job_dir, max_bytes, cancel)  # media: no cookies

    def _from_instagram_embed(self, url: str, job_dir: Path, max_bytes: int, cancel: threading.Event) -> Album | None:
        m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]{5,40})", urlparse(url).path)
        if not m:
            return None
        sess = self._session()
        page = f"https://www.instagram.com/p/{m.group(1)}/embed/captioned/"
        guard_url(page)
        r = sess.get(page, timeout=20)
        if r.status_code != 200:
            return None
        title, items = instagram_embed_items(r.text)
        if not items:
            return None
        album = Album(f"photos:instagram:{m.group(1)}", title or "Instagram post", complete=False)
        return self._download_all(sess, album, items, job_dir, max_bytes, cancel)

    def _from_instagram_mirror(self, url: str, job_dir: Path, max_bytes: int, cancel: threading.Event) -> Album | None:
        found = mirrors.instagram_album(url)
        if not found:
            return None
        code, title, items = found
        album = Album(f"photos:instagram:{code}", title or "Instagram post")
        return self._download_all(self._session(), album, items, job_dir, max_bytes, cancel)

    def _from_gallery_dl(self, url: str, job_dir: Path, max_bytes: int, cancel: threading.Event) -> Album | None:
        out_dir = job_dir / "g"
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            "-m",
            "bot.gallery_dl_guarded",
            "--quiet",
            "--no-mtime",
            "--no-part",
            "--write-info-json",
            "--range",
            f"1-{MAX_ITEMS}",
            "-D",
            str(out_dir),
            "-o",
            "extractor.tiktok.audio=false",
            "-o",
            "extractor.tiktok.videos=true",
            "-o",
            "extractor.instagram.videos=true",
            "-o",
            "extractor.reddit.videos=true",
        ]
        if max_bytes:
            cmd += ["--filesize-max", f"{max(1, max_bytes // (1024 * 1024))}M"]
        cf = self.cookies.job_cookiefile(job_dir) if self.cookies else None
        if cf:
            cmd += ["--cookies", str(cf)]
        from .netguard import download_proxy

        cmd.append(url)
        deadline = time.monotonic() + GALLERY_DL_TIMEOUT
        timed_out = False
        with TemporaryFile(dir=job_dir) as stderr:
            try:
                root = str(Path(__file__).resolve().parents[1])  # so the child can import bot.*
                proxy = download_proxy() or ""
                env = {
                    **os.environ,
                    "FETCHLING_PROXY": proxy,
                    **({"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "ALL_PROXY": proxy} if proxy else {}),
                    "PYTHONPATH": os.pathsep.join(p for p in (root, os.environ.get("PYTHONPATH", "")) if p),
                }
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as e:
                log.warning("photos: gallery-dl could not start: %s", e)
                return None
            try:
                while proc.poll() is None:
                    if cancel.is_set():
                        raise UserFacingError("cancelled", "cancelled by user")
                    if time.monotonic() >= deadline:
                        timed_out = True
                        log.info("photos: gallery-dl timed out on %s", url)
                        break
                    if self.job_cap_bytes and _dir_bytes(job_dir) > self.job_cap_bytes:
                        raise IncompleteAlbum("album is over the disk cap")
                    time.sleep(0.2)
            finally:
                if proc.poll() is None:
                    proc.kill()
                status = proc.wait()
            size = stderr.seek(0, 2)
            stderr.seek(max(0, size - 600))
            err = stderr.read().decode("utf-8", "replace")
        files = sorted(
            (p for p in out_dir.rglob("*") if p.is_file() and kind_of(p)), key=lambda p: (p.stat().st_mtime_ns, p.name)
        )  # --no-mtime: write order = post order
        if not files:
            if err.strip():
                log.info("photos: gallery-dl found nothing on %s: %s", url, err.strip().replace("\n", " | ")[:400])
            return None
        if self.job_cap_bytes and _dir_bytes(job_dir) > self.job_cap_bytes:
            raise UserFacingError("too_large", "album is over the disk cap")
        if timed_out or status != 0:
            raise IncompleteAlbum(f"gallery-dl did not finish the post (exit {status})")
        meta: dict = {}
        for info_json in out_dir.rglob("info.json"):
            try:
                meta = json.loads(info_json.read_text(encoding="utf-8"))
                break
            except (OSError, ValueError):
                pass
        author = meta.get("author") if isinstance(meta.get("author"), dict) else {}
        title = _title(meta.get("title"), meta.get("desc"), meta.get("description"), meta.get("content"))
        name = author.get("nickname") or author.get("name") or meta.get("username") or meta.get("owner_username")
        if name and title:
            title = f"{name} - {title}"
        pid = str(meta.get("id") or meta.get("post_id") or meta.get("shortcode") or "")
        key = f"photos:{site_of(url)}:{pid}" if pid else key_for(url)
        return Album(key, title or name or "Photos", [(p, kind_of(p) or "photo") for p in files])

    def _from_cobalt(self, url, job_dir, max_bytes, cancel):
        from .cobalt import media_extension, site_for

        if not self.cobalt or not site_for(url):
            return None
        info = mirrors.cobalt_info(self.cobalt, url)
        if not info:
            return None
        items = []
        folder = job_dir / "cobalt"
        folder.mkdir(exist_ok=True)
        try:
            total = 0
            cap = min(max_bytes or 500 * 1024 * 1024, 500 * 1024 * 1024)
            if self.job_cap_bytes:
                cap = min(cap, self.job_cap_bytes - _dir_bytes(job_dir))
            for n, item in enumerate(info["_cobalt_items"]):
                kind = item["type"]
                ext = {"photo": "jpg", "video": "mp4", "gif": "gif"}.get(kind)
                if not ext or total >= cap:
                    raise UserFacingError("too_large" if total >= cap else "unsupported", "cobalt album cap/type")
                path = self.cobalt.download(
                    item["url"], folder / f"{n:03d}.{ext}", site=site_for(url), max_bytes=cap - total, cancel=cancel
                )
                suffix = media_extension(path, kind)
                if path.suffix != "." + suffix:
                    path = path.rename(path.with_suffix("." + suffix))
                total += path.stat().st_size
                items.append((path, "video" if suffix == "mp4" else "animation" if kind == "gif" else kind))
            provider_stats.record("cobalt", "file", True)
            return Album(f"photos:{site_for(url)}:{info['id']}", info["title"], items)
        except BaseException:
            provider_stats.record("cobalt", "file", False)
            shutil.rmtree(folder, ignore_errors=True)
            raise

    # -- main
    def fetch_sync(self, url: str, job_dir: Path, max_bytes: int, cancel: threading.Event) -> Album | None:
        guard_url(url)
        job_dir.mkdir(parents=True, exist_ok=True)
        site = site_of(url)
        sources = []
        if site == "x":
            sources.append(self._from_x if self.use_mirrors else self._from_gallery_dl)
        elif site == "reddit":
            sources += [self._from_reddit, self._from_gallery_dl]
        elif site == "instagram":
            if self.cookies is not None and self.cookies.has_cookies_for("instagram.com"):
                sources.append(self._from_gallery_dl)
            if self.use_mirrors:
                sources.append(self._from_instagram_mirror)
            sources.append(self._from_instagram_embed)
        else:
            sources.append(self._from_gallery_dl)
        if self.cobalt and site in ("instagram", "tiktok", "x"):
            # Complete sources first; a public IG embed is only a first-image preview.
            if self._from_instagram_embed in sources:
                sources.remove(self._from_instagram_embed)
                sources += [self._from_cobalt, self._from_instagram_embed]
            else:
                sources.append(self._from_cobalt)
        if site == "x" and self.use_mirrors:
            sources.append(self._from_gallery_dl)
        incomplete = False
        partial = None
        fallback_error = None
        for src in sources:
            if incomplete and src == self._from_instagram_embed:
                continue  # never downgrade an incomplete carousel to a single preview
            started = time.monotonic()
            if cancel.is_set():
                raise UserFacingError("cancelled", "cancelled by user")
            try:
                album = src(url, job_dir, max_bytes, cancel)
                if src != self._from_cobalt:
                    provider_stats.record(
                        src.__name__.removeprefix("_from_"), "lookup", bool(album and album.items), started
                    )
            except (IncompleteAlbum, mirrors.IncompleteInstagramAlbum) as e:
                log.info("photos: incomplete post from %s for %s: %s", src.__name__, url, e)
                if src != self._from_cobalt:
                    provider_stats.record(src.__name__.removeprefix("_from_"), "lookup", False, started)
                incomplete = True
                # Instagram carousels still require a complete album after a failed item.
                if (
                    partial is None
                    and site != "instagram"
                    and isinstance(e, IncompleteAlbum)
                    and e.album
                    and e.album.items
                ):
                    partial = src, e.album
                    e.album.complete = False
                continue
            except UserFacingError as e:
                if src != self._from_cobalt:
                    provider_stats.record(src.__name__.removeprefix("_from_"), "lookup", False, started)
                if e.code in ("cancelled", "too_large"):
                    raise
                if src == self._from_cobalt:
                    fallback_error = e
                log.info("photos: %s gave nothing for %s: %s", src.__name__, url, getattr(e, "detail", ""))
                continue
            except Exception as e:  # noqa: BLE001
                if src != self._from_cobalt:
                    provider_stats.record(src.__name__.removeprefix("_from_"), "lookup", False, started)
                log.info("photos: %s failed for %s: %s: %s", src.__name__, url, type(e).__name__, str(e)[:200])
                continue
            if album and not album.complete and self.cobalt and site == "instagram":
                continue  # configured full-carousel provider failed: never deliver a silent first-image result
            if album and album.items:
                break
        else:
            if partial is None:
                if fallback_error is not None:
                    raise fallback_error
                return None
            src, album = partial
        ready = []
        for p, k in album.items:  # one at a time, checking the disk cap after each
            ready.append(self._telegram_ready(p, k, job_dir))
            if self.job_cap_bytes and _dir_bytes(job_dir) > self.job_cap_bytes:
                raise UserFacingError("too_large", "album is over the disk cap")
        album.items = ready
        if src != self._from_cobalt:
            provider_stats.record(src.__name__.removeprefix("_from_"), "file", True)
        log.info("photos: %d item(s) from %s via %s", len(album.items), url, src.__name__)
        return album

    def _telegram_ready(self, path: Path, kind: str, job_dir: Path | None = None) -> tuple[Path, str]:
        """webp / heic / avif -> JPEG (Telegram shows those badly or not at all as photos)."""
        if kind != "photo" or path.suffix.lower() not in CONVERT_EXTS:
            return path, kind
        dst = path.with_suffix(".jpg")
        try:  # a JPEG can be larger than the source: keep 3x its size plus 64 MB free, or send it as a file
            if shutil.disk_usage(path.parent).free < 3 * path.stat().st_size + 64 * 1024 * 1024:
                return path, "document"
        except OSError:
            return path, "document"
        cmd = [self.ffmpeg, "-y", "-v", "error", "-i", str(path), "-q:v", "2"]
        left = 0
        if self.job_cap_bytes and job_dir is not None:  # never write past what is left of the job's disk cap
            left = self.job_cap_bytes - _dir_bytes(job_dir)
            if left <= 0:
                return path, "document"
            cmd += ["-fs", str(left)]
        try:
            from .downloader import harden_inputs

            cp = subprocess.run(
                harden_inputs(cmd + [str(dst)]),
                capture_output=True,
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            dst.unlink(missing_ok=True)
            return path, kind
        size = dst.stat().st_size if dst.exists() else 0
        if cp.returncode == 0 and size > 0 and not (left and size >= left):  # reaching -fs = cut off
            path.unlink(missing_ok=True)
            return dst, kind
        dst.unlink(missing_ok=True)  # a failed or cut-off conversion is never sent
        return path, "document"


def cleanup(job_dir: Path) -> None:
    shutil.rmtree(job_dir, ignore_errors=True)
