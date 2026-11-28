"""Small bounded public-metadata reader with explicit redirect allowlists."""

import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .errors import UserFacingError
from .netguard import guard_url


def allowed(url: str, hosts: set[str]) -> bool:
    try:
        p = urlsplit(url)
        return p.scheme == "https" and p.hostname in hosts and not p.username and p.port in (None, 443)
    except ValueError:
        return False


def get(url: str, hosts: set[str], *, timeout: float = 8, ua: str = "Fetchling (telegram bot)") -> tuple[str, str]:
    class Redirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not allowed(newurl, hosts):
                raise UserFacingError("unsupported", "metadata redirect outside provider")
            guard_url(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if not allowed(url, hosts):
        raise UserFacingError("unsupported", "metadata host not allowed")
    guard_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "en"})
    try:
        with urllib.request.build_opener(Redirects).open(req, timeout=timeout) as r:
            body = r.read(4_000_001)
            if len(body) > 4_000_000:
                raise UserFacingError("generic", "metadata response too large")
            return r.geturl(), body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise UserFacingError("not_found" if e.code in (400, 404) else "generic", f"metadata http {e.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise UserFacingError("timeout", "metadata request failed") from None
