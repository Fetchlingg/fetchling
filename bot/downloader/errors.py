"""Turn yt-dlp errors into messages the bot can show."""

from __future__ import annotations

import logging
import re

import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError

from ..errors import UserFacingError

log = logging.getLogger("bot.downloader")


# =============================================================================== error mapping
def _msg_of(exc: BaseException) -> str:
    msg = str(exc)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    cause = getattr(exc, "exc_info", None)
    if cause and cause[1] is not None and str(cause[1]) not in msg:
        msg += " | " + str(cause[1])
    return msg.strip()


def map_error(exc: BaseException, *, youtube: bool = False) -> UserFacingError:
    """yt-dlp / OS exception -> UserFacingError (heuristics on the message, case-insensitive)."""
    if isinstance(exc, UserFacingError):
        return exc
    if isinstance(exc, DownloadCancelled):
        return UserFacingError("cancelled", "download cancelled")
    msg = _msg_of(exc)
    low = msg.lower()
    unwrapped = exc.exc_info[1] if isinstance(exc, DownloadError) and exc.exc_info else exc
    detail = msg

    def has(*needles: str) -> bool:
        return any(n in low for n in needles)

    if isinstance(unwrapped, yt_dlp.utils.UnsupportedError) or has("unsupported url", "no suitable extractor"):
        code = "unsupported"
    elif has("drm"):
        code = "drm"
    elif has("not a bot", "confirm you", "confirm that you"):
        code = "bot_check" if "age" not in low.split("confirm")[-1][:30] else "login_required"
    elif has("private video", "this video is private", "is a private", "video is private"):
        code = "private"
    elif isinstance(unwrapped, yt_dlp.utils.GeoRestrictedError) or has(
        "geo restrict",
        "geo-restrict",
        "not available in your country",
        "in your country",
        "from your location",
        "not available in your region",
        "geographic",
    ):
        code = "geo"
    elif has("larger than max-filesize", "file is larger than"):
        code = "too_large"
    elif has(
        "sign in",
        "log in",
        "login",
        "cookies",
        "members-only",
        "members only",
        "age-restricted",
        "age restricted",
        "authentication",
        "requires payment",
        "join this channel",
        "isn't available to everyone",
        "can't be seen by certain audiences",
        "inappropriate for some users",
    ):
        code = "login_required"
    elif has("empty media response", "ip address is blocked", "challenge_required"):
        code = "bot_check"
    elif has("http error 429", "too many requests", "429"):
        code = "bot_check" if youtube else "rate_limited"
    elif has("is live", "live event will begin", "live stream", "premiere", "livestream", "will begin in"):
        code = "live"
    elif has("timed out", "timeout"):
        code = "timeout"
    elif has(
        "404",
        "not found",
        "unavailable",
        "removed",
        "deleted",
        "does not exist",
        "no longer available",
        "terminated",
        "no video formats",
        "no video could be found",
        "no media found",
        "no video in this post",
    ):
        code = "not_found"
    else:
        code = "generic"
    return UserFacingError(code, detail)


class _YtdlpLogger:
    """Adapter: yt-dlp logger protocol -> stdlib logging (never prints)."""

    _progress_re = re.compile(r"^\r?\[download\]\s+[\d.]+%")

    def debug(self, msg):
        if self._progress_re.match(msg):
            return
        log.debug("%s", msg)

    def info(self, msg):
        log.debug("%s", msg)

    # "[youtube] dQw4w9WgXcQ: Sign in..." -> "[youtube] Sign in...": the item id says what was downloaded
    _id_re = re.compile(r"^((?:ERROR: |WARNING: )?\[[^\]]+\])\s*[^\s:]+:\s*")
    _path_re = re.compile(
        r"(?<![:\w/.])(?:[A-Za-z]:)?[\\/](?:[^\\/\n\"']*[\\/])+[^\\/\n\"']*"
    )  # a path, to the line end

    def _clean(self, msg) -> str:
        return self._path_re.sub("<file>", self._id_re.sub(r"\1 ", str(msg)))[:500]

    def warning(self, msg):
        log.warning("%s", self._clean(msg))

    def error(self, msg):
        log.error("%s", self._clean(msg))


_LOGGER = _YtdlpLogger()
