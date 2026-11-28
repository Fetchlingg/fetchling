"""Site names and choices used by per-user defaults."""

import re

from ..youtubemusic import is_music_url
from .i18n import _

SITE_LIMIT = 30
SITE_CHOICES = ("audio", "video", "ask")
SITE_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def site_key(url: str, extractor: str) -> str:
    if is_music_url(url):
        return "youtube-music"
    family = extractor.lower().partition(":")[0]
    for prefix in ("youtube", "tiktok", "instagram", "soundcloud", "reddit", "vimeo"):
        if family.startswith(prefix):
            return prefix
    return family if family != "generic" and SITE_KEY.fullmatch(family) else ""


def site_name(key: str) -> str:
    return {
        "youtube": "YouTube",
        "youtube-music": "YouTube Music",
        "tiktok": "TikTok",
        "soundcloud": "SoundCloud",
        "twitter": "X",
    }.get(key, key.capitalize())


def choice_label(choice: str) -> str:
    return {"audio": _("Always audio"), "video": _("Always video"), "ask": _("Always ask")}[choice]


def load_defaults(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return dict(
        [
            (key, choice)
            for key, choice in value.items()
            if isinstance(key, str) and SITE_KEY.fullmatch(key) and choice in SITE_CHOICES
        ][:SITE_LIMIT]
    )
