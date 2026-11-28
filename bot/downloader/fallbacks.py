"""Download from alternate sources when a site blocks yt-dlp."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlparse

from .. import mirrors, provider_stats
from ..errors import UserFacingError
from .postprocess import pp_hardening_args

log = logging.getLogger("bot.downloader")

# ----------------------------------------------------------------------------- X/Twitter without a login
# X hides sensitive (NSFW) posts from logged-out visitors, so yt-dlp says "No video could be found". The public
# fxtwitter / vxtwitter APIs (the embed fixers) still return the post's video files; they only ever see the post id.
_X_HOSTS = ("x.com", "twitter.com")
_X_STATUS = re.compile(r"/status(?:es)?/(\d{5,25})")
_X_MIRROR_CODES = ("not_found", "login_required", "rate_limited", "generic")
_X_MIRRORS = ("https://api.fxtwitter.com/status/{id}", "https://api.vxtwitter.com/Twitter/status/{id}")


def x_status_id(url: str) -> str | None:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in _X_HOSTS):
        return None
    m = _X_STATUS.search(p.path or "")
    return m.group(1) if m else None


def _twimg(u: Any) -> bool:
    if not isinstance(u, str) or not u.startswith("https://"):
        return False
    host = (urlparse(u).hostname or "").lower()
    return host == "twimg.com" or host.endswith(".twimg.com")


def x_info_from_mirror(tid: str, url: str, data: dict) -> dict | None:
    """fxtwitter / vxtwitter JSON -> a yt-dlp style info dict (single video or a list of videos)."""
    if not isinstance(data, dict):
        return None
    vids: list[dict] = []
    if isinstance(data.get("tweet"), dict):  # fxtwitter
        t = data["tweet"]
        author = t.get("author") or {}
        name, handle, text = author.get("name"), author.get("screen_name"), t.get("text") or ""
        # A video-only preview would silently drop the photos of a mixed post.
        if any(isinstance(m, dict) and m.get("type") == "photo" for m in (t.get("media") or {}).get("all") or []):
            return None  # use the complete album path
        for v in (t.get("media") or {}).get("videos") or []:
            if not isinstance(v, dict) or v.get("type") not in ("video", "gif"):
                continue
            variants = [
                (f.get("url"), f.get("bitrate"))
                for f in (v.get("formats") or [])
                if isinstance(f, dict) and f.get("container") == "mp4"
            ]
            vids.append(
                {
                    "url": v.get("url"),
                    "variants": variants or [(v.get("url"), None)],
                    "w": v.get("width"),
                    "h": v.get("height"),
                    "duration": v.get("duration"),
                    "thumb": v.get("thumbnail_url"),
                    "gif": v.get("type") == "gif",
                }
            )
    else:  # vxtwitter
        name, handle, text = data.get("user_name"), data.get("user_screen_name"), data.get("text") or ""
        if any(isinstance(m, dict) and m.get("type") == "image" for m in data.get("media_extended") or []):
            return None
        for v in data.get("media_extended") or []:
            if not isinstance(v, dict) or v.get("type") not in ("video", "gif"):
                continue
            size = v.get("size") or {}
            dur = v.get("duration_millis")
            vids.append(
                {
                    "url": v.get("url"),
                    "variants": [(v.get("url"), None)],
                    "w": size.get("width"),
                    "h": size.get("height"),
                    "duration": dur / 1000 if dur else None,
                    "thumb": v.get("thumbnail_url"),
                    "gif": v.get("type") == "gif",
                }
            )
    text = re.sub(r"\s*https://t\.co/\S+", "", text).strip()
    title = " - ".join(x for x in (name, text[:100]) if x) or f"X post {tid}"
    page = f"https://x.com/{handle}/status/{tid}" if handle else url
    common = {
        "uploader": name,
        "uploader_id": handle,
        "webpage_url": page,
        "original_url": url,
        "extractor": "twitter",
        "extractor_key": "Twitter",
        "webpage_url_domain": "x.com",
        "webpage_url_basename": tid,
    }
    entries = []
    for n, v in enumerate(vids, 1):
        formats = []
        for u, br in v["variants"]:
            if not _twimg(u) or ".m3u8" in u:
                continue
            m = re.search(r"/(\d{2,5})x(\d{2,5})/", u)
            w, h = (int(m.group(1)), int(m.group(2))) if m else (v["w"], v["h"])
            formats.append(
                {
                    "format_id": f"http-{(br or 0) // 1000 or len(formats)}",
                    "url": u,
                    "ext": "mp4",
                    "protocol": "https",
                    "width": w,
                    "height": h,
                    "tbr": (br or 0) / 1000 or None,
                    "vcodec": "avc1",
                    "acodec": "none" if v["gif"] else "mp4a",
                }
            )
        if not formats:
            continue
        formats.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        entries.append(
            {
                **common,
                "_type": "video",
                "id": tid if len(vids) == 1 else f"{tid}_{n}",
                "title": title if len(vids) == 1 else f"{title} #{n}",
                "duration": v["duration"],
                "thumbnail": v["thumb"] if _twimg(v["thumb"]) else None,
                "formats": formats,
                "url": formats[-1]["url"],
            }
        )
    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    return {**common, "_type": "playlist", "id": tid, "title": title, "entries": entries}


class FallbacksMixin:
    def _cobalt_download(self, ydl, url, choice, max_bytes, max_height, progress, cancel, job_dir, *, extra_opts=None):
        if not self.cobalt:
            raise UserFacingError("bot_check", "cobalt disabled")
        if choice.section or choice.subs or choice.extra or extra_opts:
            raise UserFacingError("unsupported", "cobalt cannot apply section/subtitle/extra options")
        from ..cobalt import media_extension, site_for

        cap = min(x for x in (max_bytes, self._hard_cap, 500 * 1024 * 1024) if x > 0)
        progress.phase = "downloading"

        def fetch(mode):
            raw = mirrors.cobalt_info(
                self.cobalt, url, mode=mode, height=min(choice.height or 1080, max_height or 1080)
            )
            if not raw or raw.get("_cobalt_picker"):
                raise UserFacingError("not_found", "cobalt picker requires album download")
            path = job_dir / ("cobalt." + raw["ext"])
            self.cobalt.download(raw["url"], path, site=site_for(url), max_bytes=cap, cancel=cancel)
            media_extension(path, "audio" if mode == "audio" else "video")
            return raw, path

        try:
            try:
                raw, path = fetch(choice.kind)
            except UserFacingError as exc:
                if (
                    choice.kind != "audio"
                    or cancel.is_set()
                    or exc.code not in ("not_found", "bot_check", "timeout", "unsupported")
                ):
                    raise
                # Some cobalt installations return an empty transcoded audio tunnel even
                # when the original MP4 is healthy. Fetch it once and use our existing local PP.
                log.info("cobalt audio tunnel failed (%s); trying original video for local audio extraction", exc.code)
                raw, path = fetch("video")
            # Restrict native processing to local media, even for unusual container references.
            ydl.params["postprocessor_args"] = pp_hardening_args()
            progress.downloaded = path.stat().st_size
            progress.phase = "processing"
            # Only a local file reaches postprocessors. Cobalt URLs never enter yt-dlp's downloader.
            raw.update(
                filepath=str(path),
                format="cobalt",
                format_id="cobalt",
                vcodec="none" if raw["ext"] == "mp3" else "h264",
                acodec="mp3" if raw["ext"] == "mp3" else "aac",
                __files_to_move={},
            )
            processed = ydl.post_process(str(path), raw)
            processed["_mirror"] = "cobalt"
            return processed
        except Exception:
            provider_stats.record("cobalt", "file", False)
            raise
