"""Settings loaded from the project's .env file (see .env.example for every option)."""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_REQUIRED = ("BOT_TOKEN", "API_ID", "API_HASH", "OWNER_ID")
FOREVER_DAYS = 36500  # "/grant <id>" without a number of days: access until /revoke

# Optional AI services for speech-to-text and translation.
GOOGLE_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
AI_DEFAULTS = {
    # provider: (base url, speech-to-text model, translation model)
    "google": (GOOGLE_BASE_URL, "gemini-flash-latest", "gemini-flash-latest"),
    "openai": ("https://api.openai.com/v1", "whisper-1", "gpt-4.1-mini"),
}


@dataclass(frozen=True)
class Settings:
    base_dir: Path  # project root (parent of bot/) - holds the code and bin/
    home_dir: Path  # where data/, downloads/ and cookies/ live
    brand: str  # display name shown to users
    bot_token: str
    api_id: int
    api_hash: str
    owner_id: int  # the only person who can use the bot (plus people they /grant)

    # limits
    max_filesize_mb: int  # default 2000 (Telegram's limit for bots)
    daily_limit: int  # downloads per granted user per day, 0 = unlimited (the owner is never limited)
    playlist_max_items: int  # default 50
    max_concurrent_jobs: int  # default 4
    max_jobs_per_user: int  # default 3
    download_hard_cap_mb: int  # absolute per-job disk ceiling (0 = disabled), default 6000

    # yt-dlp / network
    proxy: str | None
    youtube_proxy: str | None
    fallback_proxy: str | None
    concurrent_fragments: int  # default 16
    use_aria2c: bool
    pot_provider_url: str | None
    cookies_dir: Path
    downloads_dir: Path
    data_dir: Path
    bin_dir: Path

    # rate limits (per-user message flood). granted = owner + granted users; everyone else gets the stricter one.
    flood_granted: int
    flood_ungranted: int
    flood_window: float  # sliding window in seconds

    # uploads: extra parallel MTProto connections per big upload (0/1 = stock single-connection uploader)
    upload_connections: int = 6

    # languages offered on this bot (first = default when the user's Telegram language isn't offered)
    languages: tuple[str, ...] = ("en", "nl")
    wait_sticker_pack: str = "UtyaDuck"  # sticker pack for the "working on it" sticker, "" = off

    quiet_hours: tuple[int, int] | None = (1, 6)  # server local time

    # channel / playlist subscriptions (/following)
    subs_enabled: bool = True
    follow_targets: str = "granted"  # granted | owner | off
    subs_max_per_user: int = 10  # the owner is unlimited
    subs_check_minutes: int = 30  # how often each followed channel is checked
    subs_max_new_per_check: int = 3  # at most this many new uploads sent per channel per check

    # playlists: pause between VIDEO items (seconds, plus a little random jitter) so sites don't rate-limit us
    playlist_video_delay: float = 4.0

    # health monitor: tell the owner when a site starts failing, cookies are about to expire, disk is low...
    health_alerts: bool = True

    # small ready-made mp4s: hand Telegram the link and let ITS servers fetch the file (no download/upload here)
    direct_send: bool = True
    # second opinion when yt-dlp can't read an Instagram / TikTok / Reddit post: public embed-fixer mirrors
    use_mirrors: bool = True
    cobalt_api_url: str = ""  # separate optional HTTP service; empty = disabled
    cobalt_api_key: str = field(default="", repr=False)
    # a restart waits up to this long for running downloads to finish
    restart_wait_seconds: int = 300
    # off-server backup: every N hours send a compressed copy of the database to the owner's private chat
    # (0 = off). The file holds user ids, grants and history, so it only ever goes to the owner.
    backup_hours: int = 0
    # Groups: the bot answers links in these group ids (people you /grant only). Empty = private chats only.
    allowed_groups: frozenset = frozenset()
    # Optional: people must join this channel (@name or -100... id) before using the bot. Empty = off.
    join_channel: str = ""
    join_channel_url: str = ""
    # Several links in one message (or a .txt file): at most this many per message
    bulk_max_links: int = 20
    # Optional pool of proxies; each download takes the next one
    proxy_pool: tuple = ()
    # Uploaded media: one CPU-heavy job per process; bounded independently of link downloads.
    convert_max_input_mb: int = 40
    convert_max_output_mb: int = 100
    convert_max_pixels: int = 20000000
    convert_max_pages: int = 30
    convert_max_frames: int = 40
    convert_frame_seconds: int = 5
    convert_timeout: int = 100
    converter_socket: str = "/run/fetchling-convert/convert.sock"
    media_max_input_mb: int = 500
    media_max_duration: int = 3600
    media_max_output_mb: int = 2000
    media_gif_max_mb: int = 10
    media_timeout: int = 240
    media_download_timeout: int = 180
    recognition_timeout: int = 40
    recognition_enabled: bool = True
    chapters_max: int = 60
    live_wait_limit: int = 5
    live_wait_hours: int = 24

    # Optional AI service (speech-to-text + translation): "google" (Google AI Studio) or "openai" (any
    # OpenAI-compatible service). Empty provider or key = both features off.
    ai_provider: str = ""
    translate_api_key: str = field(default="", repr=False)
    translate_api_url: str = ""
    translate_model: str = ""
    translate_max_chars: int = 30000
    translate_user_daily_chars: int = 60000
    translate_user_daily_calls: int = 20
    translate_global_daily_chars: int = 500000
    translate_global_monthly_chars: int = 5000000
    translate_cooldown: int = 20
    translate_timeout: int = 60
    translate_failure_limit: int = 3
    translate_breaker_cooldown: int = 600
    translate_auth_cooldown: int = 3600

    stt_api_key: str = field(default="", repr=False)
    stt_api_url: str = ""
    stt_model: str = ""
    stt_max_seconds: int = 600
    stt_user_daily_minutes: int = 15
    stt_user_daily_calls: int = 10
    stt_global_daily_minutes: int = 300
    stt_global_monthly_minutes: int = 3000
    stt_concurrency: int = 2
    stt_cooldown: int = 20
    stt_timeout: int = 120
    stt_failure_limit: int = 3
    stt_breaker_cooldown: int = 600
    stt_auth_cooldown: int = 3600
    whisper_model: str = ""
    whisper_max_duration: int = 600
    whisper_timeout: int = 1200

    @property
    def admin_ids(self) -> frozenset[int]:
        """The owner, as a set (most checks only ask "is this the owner?")."""
        return frozenset({self.owner_id}) if self.owner_id else frozenset()


class _ConfigError(Exception):
    """A setting is present but unusable. The message is safe to show the operator."""


def _raw(name: str) -> str | None:
    """Stripped env value, or None when unset or empty."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _int(name: str, default: int) -> int:
    value = _raw(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        raise _ConfigError(f"{name} must be a whole number.") from None


def _float(name: str, default: float) -> float:
    value = _raw(name)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        raise _ConfigError(f"{name} must be a number.") from None


def _bool(name: str, default: bool) -> bool:
    value = _raw(name)
    if value is None:
        return default
    return value.lower() in _TRUTHY


def _csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = _raw(name)
    if value is None:
        return default
    items = tuple(part.strip() for part in value.split(",") if part.strip())
    return items or default


def _owner_id() -> int:
    value = _raw("OWNER_ID") or ""
    try:
        owner = int(value)
    except ValueError:
        raise _ConfigError("OWNER_ID must be your numeric Telegram user id (get it from @userinfobot).") from None
    if owner <= 0:
        raise _ConfigError("OWNER_ID must be your numeric Telegram user id (get it from @userinfobot).")
    return owner


def _exit_with(message: str) -> None:
    print(f"\nFetchling: {message}\n", file=sys.stderr)
    sys.exit(1)


def _prepend_path(bin_dir: Path) -> None:
    entry = str(bin_dir)
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if entry not in parts:
        os.environ["PATH"] = os.pathsep.join([entry, *parts]) if parts else entry


def _detect_aria2c(bin_dir: Path) -> bool:
    if sys.platform == "win32":
        return (bin_dir / "aria2c.exe").exists()
    return shutil.which("aria2c") is not None


_KNOWN_LANGS = ("en", "nl")


def _languages() -> tuple[str, ...]:
    """LANGUAGES=en,nl. The first one is used when a user's Telegram language isn't offered."""
    langs = tuple(code.lower() for code in _csv("LANGUAGES", ("en", "nl")))
    bad = [c for c in langs if c not in _KNOWN_LANGS]
    if bad:
        raise _ConfigError(f"LANGUAGES has unknown code(s) {', '.join(bad)}; use any of {', '.join(_KNOWN_LANGS)}.")
    return langs


def _https_url(name: str, value: str) -> str:
    if not value.lower().startswith("https://"):
        raise _ConfigError(f"{name} must start with https://")
    return value.rstrip("/")


def _ai() -> dict:
    """AI_PROVIDER / AI_API_KEY / AI_BASE_URL / STT_MODEL / TRANSLATE_MODEL -> the stt_* and translate_* fields."""
    provider = (_raw("AI_PROVIDER") or "").lower()
    key = _raw("AI_API_KEY") or ""
    if not provider or not key:
        return {
            "ai_provider": "",
            "stt_api_key": "",
            "stt_api_url": "",
            "stt_model": "",
            "translate_api_key": "",
            "translate_api_url": "",
            "translate_model": "",
        }
    if provider not in AI_DEFAULTS:
        raise _ConfigError("AI_PROVIDER must be 'google' or 'openai' (or empty to turn it off).")
    base, stt_model, translate_model = AI_DEFAULTS[provider]
    if provider == "openai" and _raw("AI_BASE_URL"):
        base = _https_url("AI_BASE_URL", _raw("AI_BASE_URL") or "")
    stt_path = "/chat/completions" if provider == "google" else "/audio/transcriptions"
    return {
        "ai_provider": provider,
        "stt_api_key": key if _bool("SPEECH_TO_TEXT", True) else "",
        "stt_api_url": base + stt_path,
        "stt_model": _raw("STT_MODEL") or stt_model,
        "translate_api_key": key if _bool("TRANSLATION", True) else "",
        "translate_api_url": base + "/chat/completions",
        "translate_model": _raw("TRANSLATE_MODEL") or translate_model,
    }


def _quiet_hours() -> tuple[int, int] | None:
    value = os.environ.get("QUIET_HOURS", "01-06").strip()
    if not value:
        return None
    match = re.fullmatch(r"([01][0-9]|2[0-3])-([01][0-9]|2[0-3])", value)
    if match is None or match[1] == match[2]:
        _exit_with("Invalid setting: QUIET_HOURS. Use two different hours, like 01-06, or leave it empty.")
    return int(match[1]), int(match[2])


def _follow_targets() -> str:
    mode = (_raw("FOLLOW_TARGETS") or "granted").lower()
    if mode not in ("granted", "owner", "off"):
        _exit_with("Invalid setting: FOLLOW_TARGETS. Use granted, owner or off.")
    return mode


def _build(base_dir: Path) -> Settings:
    # BOT_HOME keeps this bot's state (data/downloads/cookies) somewhere else; defaults to the code folder.
    home_dir = Path(_raw("BOT_HOME") or base_dir).resolve()
    data_dir = home_dir / "data"
    downloads_dir = home_dir / "downloads"
    cookies_dir = home_dir / "cookies"
    bin_dir = base_dir / "bin"
    for directory in (data_dir, data_dir / "logs", downloads_dir, cookies_dir, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    _prepend_path(bin_dir)

    use_aria2c = _bool("USE_ARIA2C", False) if _raw("USE_ARIA2C") is not None else _detect_aria2c(bin_dir)

    return Settings(
        base_dir=base_dir,
        home_dir=home_dir,
        brand=_raw("BRAND_NAME") or "Fetchling",
        wait_sticker_pack=(
            ""
            if (_raw("WAIT_STICKER_PACK") or "").strip().lower() in ("off", "none", "0")
            else ((_raw("WAIT_STICKER_PACK") or "").strip() or "UtyaDuck")
        ),
        bot_token=_raw("BOT_TOKEN") or "",
        api_id=_int("API_ID", 0),
        api_hash=_raw("API_HASH") or "",
        owner_id=_owner_id(),
        max_filesize_mb=max(1, min(2000, _int("MAX_FILESIZE_MB", 2000))),
        daily_limit=max(0, _int("DAILY_LIMIT", 0)),
        playlist_max_items=_int("PLAYLIST_MAX_ITEMS", 50),
        max_concurrent_jobs=max(1, _int("MAX_CONCURRENT_JOBS", 4)),
        max_jobs_per_user=max(1, _int("MAX_JOBS_PER_USER", 3)),
        download_hard_cap_mb=max(0, _int("DOWNLOAD_HARD_CAP_MB", 6000)),
        proxy=_raw("PROXY"),
        youtube_proxy=_raw("YOUTUBE_PROXY"),
        fallback_proxy=_raw("FALLBACK_PROXY"),
        concurrent_fragments=_int("CONCURRENT_FRAGMENTS", 16),
        use_aria2c=use_aria2c,
        pot_provider_url=_raw("POT_PROVIDER_URL"),
        cookies_dir=cookies_dir,
        downloads_dir=downloads_dir,
        data_dir=data_dir,
        bin_dir=bin_dir,
        flood_granted=_int("FLOOD_GRANTED", 10),
        flood_ungranted=_int("FLOOD_UNGRANTED", 4),
        flood_window=max(1.0, _float("FLOOD_WINDOW", 12)),
        upload_connections=max(0, min(8, _int("UPLOAD_CONNECTIONS", 6))),
        languages=_languages(),
        quiet_hours=_quiet_hours(),
        subs_enabled=_bool("SUBSCRIPTIONS_ENABLED", True),
        follow_targets=_follow_targets(),
        subs_max_per_user=max(0, _int("SUBS_MAX_PER_USER", 10)),
        subs_check_minutes=max(5, _int("SUBS_CHECK_MINUTES", 30)),
        subs_max_new_per_check=max(1, _int("SUBS_MAX_NEW_PER_CHECK", 3)),
        playlist_video_delay=max(0.0, _float("PLAYLIST_VIDEO_DELAY", 4)),
        health_alerts=_bool("HEALTH_ALERTS", True),
        direct_send=_bool("DIRECT_SEND", True),
        use_mirrors=_bool("USE_MIRRORS", True),
        cobalt_api_url=_raw("COBALT_API_URL") or "",
        cobalt_api_key=_raw("COBALT_API_KEY") or "",
        restart_wait_seconds=max(0, min(3600, _int("RESTART_WAIT_SECONDS", 300))),
        backup_hours=max(0, _int("BACKUP_HOURS", 0)),
        allowed_groups=frozenset(
            int(x) for x in (_raw("ALLOWED_GROUPS") or "").replace(" ", "").split(",") if x.lstrip("-").isdigit()
        ),
        join_channel=(_raw("JOIN_CHANNEL") or "").strip(),
        join_channel_url=(_raw("JOIN_CHANNEL_URL") or "").strip(),
        bulk_max_links=max(1, min(100, _int("BULK_MAX_LINKS", 20))),
        proxy_pool=tuple(p.strip() for p in (_raw("PROXY_POOL") or "").split(",") if p.strip()),
        convert_max_input_mb=max(1, min(40, _int("CONVERT_MAX_INPUT_MB", 40))),
        convert_max_output_mb=max(1, min(100, _int("CONVERT_MAX_OUTPUT_MB", 100))),
        convert_max_pixels=max(1000, min(20000000, _int("CONVERT_MAX_PIXELS", 20000000))),
        convert_max_pages=max(1, min(30, _int("CONVERT_MAX_PAGES", 30))),
        convert_max_frames=max(1, min(40, _int("CONVERT_MAX_FRAMES", 40))),
        convert_frame_seconds=max(1, min(60, _int("CONVERT_FRAME_SECONDS", 5))),
        convert_timeout=max(10, min(120, _int("CONVERT_TIMEOUT", 100))),
        converter_socket=_raw("CONVERTER_SOCKET") or "/run/fetchling-convert/convert.sock",
        media_max_input_mb=max(1, _int("MEDIA_MAX_INPUT_MB", 500)),
        media_max_duration=max(1, _int("MEDIA_MAX_DURATION", 3600)),
        media_max_output_mb=max(1, min(2000, _int("MEDIA_MAX_OUTPUT_MB", 2000))),
        media_gif_max_mb=max(1, min(10, _int("MEDIA_GIF_MAX_MB", 10))),
        media_timeout=max(10, min(900, _int("MEDIA_TIMEOUT", 240))),
        media_download_timeout=max(10, min(900, _int("MEDIA_DOWNLOAD_TIMEOUT", 180))),
        recognition_timeout=max(5, min(120, _int("RECOGNITION_TIMEOUT", 40))),
        recognition_enabled=_bool("RECOGNITION_ENABLED", True),
        chapters_max=max(2, min(500, _int("CHAPTERS_MAX", 60))),
        live_wait_limit=max(1, min(50, _int("LIVE_WAIT_LIMIT", 5))),
        live_wait_hours=max(1, min(168, _int("LIVE_WAIT_HOURS", 24))),
        **_ai(),
        translate_max_chars=max(0, min(30000, _int("TRANSLATE_MAX_CHARS", 30000))),
        translate_user_daily_chars=max(0, _int("TRANSLATE_USER_DAILY_CHARS", 60000)),
        translate_user_daily_calls=max(0, _int("TRANSLATE_USER_DAILY_CALLS", 20)),
        translate_global_daily_chars=max(0, _int("TRANSLATE_GLOBAL_DAILY_CHARS", 500000)),
        translate_global_monthly_chars=max(0, _int("TRANSLATE_GLOBAL_MONTHLY_CHARS", 5000000)),
        translate_cooldown=max(1, _int("TRANSLATE_COOLDOWN", 20)),
        translate_timeout=max(1, min(120, _int("TRANSLATE_TIMEOUT", 60))),
        translate_failure_limit=max(1, _int("TRANSLATE_FAILURE_LIMIT", 3)),
        translate_breaker_cooldown=max(1, _int("TRANSLATE_BREAKER_COOLDOWN", 600)),
        translate_auth_cooldown=max(1, _int("TRANSLATE_AUTH_COOLDOWN", 3600)),
        stt_max_seconds=max(1, min(600, _int("STT_MAX_SECONDS", 600))),
        stt_user_daily_minutes=max(0, _int("STT_USER_DAILY_MINUTES", 15)),
        stt_user_daily_calls=max(0, _int("STT_USER_DAILY_CALLS", 10)),
        stt_global_daily_minutes=max(0, _int("STT_GLOBAL_DAILY_MINUTES", 300)),
        stt_global_monthly_minutes=max(0, _int("STT_GLOBAL_MONTHLY_MINUTES", 3000)),
        stt_concurrency=max(1, min(2, _int("STT_CONCURRENCY", 2))),
        stt_cooldown=max(1, _int("STT_COOLDOWN", 20)),
        stt_timeout=max(60, min(120, _int("STT_TIMEOUT", 120))),
        stt_failure_limit=max(1, _int("STT_FAILURE_LIMIT", 3)),
        stt_breaker_cooldown=max(60, _int("STT_BREAKER_COOLDOWN", 600)),
        stt_auth_cooldown=max(600, _int("STT_AUTH_COOLDOWN", 3600)),
        whisper_model=(_raw("WHISPER_MODEL") or "").strip(),
        whisper_max_duration=max(1, min(1800, _int("WHISPER_MAX_DURATION", 600))),
        whisper_timeout=max(30, min(3600, _int("WHISPER_TIMEOUT", 1200))),
    )


def load_settings() -> Settings:
    """Read .env (existing environment variables win), validate, create dirs, return Settings.

    Exits the process with a friendly message if a required variable is missing or invalid.
    """
    base_dir = Path(__file__).resolve().parent.parent
    # BOT_ENV_FILE lets a service point at an env file somewhere else; falls back to the code folder's .env.
    env_file = Path(_raw("BOT_ENV_FILE")) if _raw("BOT_ENV_FILE") else base_dir / ".env"
    load_dotenv(env_file, override=False)

    missing = [name for name in _REQUIRED if _raw(name) is None]
    if missing:
        _exit_with(
            "Missing required setting(s): " + ", ".join(missing) + ".\n"
            "Copy .env.example to .env in the project folder, fill in these values, "
            "then start the bot again. README.md explains where to get each one."
        )
    try:
        return _build(base_dir)
    except _ConfigError as exc:
        _exit_with(f"Invalid setting: {exc}\nFix it in .env and start the bot again.")
        raise  # unreachable: _exit_with always exits
