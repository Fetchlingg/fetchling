"""Match site names and choose a browser profile."""

from urllib.parse import urlparse

from .models import _YT_HOSTS


def _is_reddit_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "redd.it" or host == "reddit.com" or host.endswith((".reddit.com", ".redd.it"))


def _chrome_impersonate_target():
    """yt-dlp ImpersonateTarget for Chrome, or None when curl_cffi (or this yt-dlp's API) is unavailable."""
    try:
        import curl_cffi  # noqa: F401
        from yt_dlp.networking.impersonate import ImpersonateTarget

        return ImpersonateTarget.from_str("chrome")
    except Exception:  # noqa: BLE001
        return None


def _is_youtube_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in _YT_HOSTS)
