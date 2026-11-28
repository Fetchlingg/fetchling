"""User-facing error type. `code` is mapped to a friendly message in bot/tg/texts.py."""

from __future__ import annotations

ERROR_CODES: frozenset[str] = frozenset(
    {
        "unsupported",
        "private",
        "login_required",
        "geo",
        "not_found",
        "live",
        "too_large",
        "filetype",
        "bot_check",
        "rate_limited",
        "bad_args",
        "drm",
        "cancelled",
        "timeout",
        "quota",
        "busy",
        "generic",
    }
)


class UserFacingError(Exception):
    """Error whose `code` is safe to show to users. `detail` is internal (logs only)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code: str = code
        self.detail: str = detail


# Instagram's "sensitive content" wall: only a logged-in adult account sees these, so mirrors/photo scrapers
# can't help either. The fix is the owner's own Instagram cookies (see cookies/README.txt).
AGE_GATE_HINTS = ("isn't available to everyone", "can't be seen by certain audiences", "inappropriate for some users")


def is_age_gated(exc: BaseException | None) -> bool:
    if not isinstance(exc, UserFacingError) or exc.code != "login_required":
        return False
    low = (exc.detail or "").lower()
    return any(h in low for h in AGE_GATE_HINTS)
