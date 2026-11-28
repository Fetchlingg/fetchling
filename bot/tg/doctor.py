"""Owner-only /doctor command: self-hosted setup diagnostics in one Telegram message."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import importlib.metadata
import ipaddress
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence
from urllib.parse import urlsplit

from pyrogram import Client, filters
from pyrogram.types import Message

from .ctx import Ctx
from .handlers_admin import owner_filter
from .i18n import _, _f, use_lang
from .util import esc, fmt_size

log = logging.getLogger(__name__)

_SUBPROCESS_TIMEOUT = 2.5
_HTTP_TIMEOUT = 2.5
_YTDLP_MAX_AGE_DAYS = 30
_COOKIE_WARN_DAYS = 7
_DISK_MIN_FREE = 2 * 1024**3
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def N_(text: str) -> str:
    """Mark a template for i18n extraction without translating at import time."""
    return text


@dataclass
class Check:
    name: str
    ok: bool | None
    detail: str


_ADVICE: dict[str, str] = {
    "ffmpeg": N_("Install ffmpeg and ffprobe, or re-run the setup script."),
    "deno": N_("Install Deno (or re-run setup) so YouTube downloads work."),
    "aria2c": N_("Install aria2c or disable USE_ARIA2C in .env."),
    "po-token": N_(
        "Check POT_PROVIDER_URL and make sure bgutil-pot is running. Update bgutil-pot or run /update if versions differ."
    ),
    "yt-dlp": N_("Run /update to install the latest yt-dlp."),
    "gallery-dl": N_("Run /update to install gallery-dl."),
    "cookies": N_("Export fresh browser cookies and send them here with /cookies."),
    "disk": N_("Free up disk space in the downloads folder (at least 2 GB recommended)."),
    "database": N_("Check permissions and disk space in the bot's data folder."),
    "AI": N_("Check the AI settings in .env."),
}


def _advice_for(check: Check) -> str:
    return _(_ADVICE.get(check.name, N_("Check your configuration.")))


# --------------------------------------------------------------------------- helpers


def _release_number(value: object) -> str:
    """Return a bounded numeric release number, omitting build metadata."""
    if not isinstance(value, str):
        return ""
    match = re.fullmatch(r"([0-9]{1,4}(?:\.[0-9]{1,3}){1,2})(?:[-+][^\s]*|post[0-9]+)?", value)
    return match[1] if match else ""


def _find_binary(cfg: Any, name: str) -> str | None:
    bin_dir = getattr(cfg, "bin_dir", None)
    if bin_dir:
        base = Path(bin_dir)
        exe = base / (f"{name}.exe" if sys.platform == "win32" else name)
        if exe.is_file():
            return str(exe)
    found = shutil.which(name)
    if found:
        return found
    if name == "deno":
        home_deno = Path.home() / ".deno" / "bin" / ("deno.exe" if sys.platform == "win32" else "deno")
        if home_deno.is_file():
            return str(home_deno)
    return None


async def _run_version_cmd(exe: str, flag: str, pattern: str) -> str | None:
    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
    }
    if sys.platform == "win32" and _NO_WINDOW:
        kwargs["creationflags"] = _NO_WINDOW
    try:
        proc = await asyncio.create_subprocess_exec(exe, flag, **kwargs)
    except OSError:
        return None
    try:
        out, _stderr = await asyncio.wait_for(proc.communicate(), timeout=_SUBPROCESS_TIMEOUT)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        return None
    if proc.returncode != 0:
        return None
    first = out.decode("utf-8", errors="replace").splitlines()[0] if out else ""
    m = re.search(pattern, first, re.IGNORECASE)
    return (_release_number(m[1]) if m else "") or _("runs")


def _parse_ytdlp_date(version: str) -> date | None:
    m = re.match(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})(?:\b|[._a-zA-Z])", (version or "").strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _pkg_version(dist_name: str) -> str:
    try:
        return _release_number(importlib.metadata.version(dist_name))
    except importlib.metadata.PackageNotFoundError:
        return ""


# --------------------------------------------------------------------------- individual checks


async def _check_ffmpeg(ctx: Any) -> Check:
    cfg = getattr(ctx, "cfg", None)
    ff = _find_binary(cfg, "ffmpeg")
    fp = _find_binary(cfg, "ffprobe")
    missing = [n for n, p in (("ffmpeg", ff), ("ffprobe", fp)) if not p]
    if missing:
        if len(missing) == 2:
            return Check("ffmpeg", False, _("ffmpeg and ffprobe not found"))
        return Check("ffmpeg", False, _f("{tool} not found", tool=missing[0]))
    v_ff, v_fp = await asyncio.gather(
        _run_version_cmd(ff, "-version", r"\bffmpeg\s+version\s+([^\s]+)"),  # type: ignore[arg-type]
        _run_version_cmd(fp, "-version", r"\bffprobe\s+version\s+([^\s]+)"),  # type: ignore[arg-type]
    )
    if not v_ff or not v_fp:
        bad = [n for n, v in (("ffmpeg", v_ff), ("ffprobe", v_fp)) if not v]
        return Check("ffmpeg", False, _f("{tools} failed to run", tools=", ".join(bad)))
    return Check("ffmpeg", True, _f("ffmpeg {ffmpeg}, ffprobe {ffprobe}", ffmpeg=v_ff, ffprobe=v_fp))


async def _check_deno(ctx: Any) -> Check:
    cfg = getattr(ctx, "cfg", None)
    exe = _find_binary(cfg, "deno")
    if not exe:
        return Check("deno", False, _("not found (needed for YouTube)"))
    ver = await _run_version_cmd(exe, "--version", r"\bdeno\s+([^\s]+)")
    if not ver:
        return Check("deno", False, _("found but failed to run"))
    return Check("deno", True, ver)


async def _check_aria2c(ctx: Any) -> Check:
    cfg = getattr(ctx, "cfg", None)
    if not getattr(cfg, "use_aria2c", False):
        return Check("aria2c", None, _("disabled (optional)"))
    exe = _find_binary(cfg, "aria2c")
    if not exe:
        return Check("aria2c", False, _("not found"))
    ver = await _run_version_cmd(exe, "--version", r"\baria2\s+version\s+([^\s]+)")
    if not ver:
        return Check("aria2c", False, _("found but failed to run"))
    return Check("aria2c", True, ver)


def _ping_helper(scheme: str, host: str, port: int | None, path: str) -> tuple[bool, str]:
    # http.client connects directly and never follows redirects or uses proxy environment variables.
    connection = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    try:
        with contextlib.closing(connection(host, port, timeout=_HTTP_TIMEOUT)) as conn:
            conn.request("GET", path)
            with conn.getresponse() as response:
                if not 200 <= response.status < 300:
                    return False, ""
                try:
                    payload = json.loads(response.read(4096))
                except ValueError:
                    return True, ""
                version = _release_number(payload.get("version")) if isinstance(payload, dict) else ""
                return True, version
    except (OSError, http.client.HTTPException):
        return False, ""


async def _check_pot(ctx: Any) -> Check:
    url = (ctx.cfg.pot_provider_url or "").strip()
    if not url:
        return Check("po-token", None, _("not configured (optional)"))
    try:
        parts = urlsplit(url)
        # Pin localhost to a numeric loopback address so name resolution cannot redirect the check.
        host = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname or ""
        address = ipaddress.ip_address(host)
        port = parts.port
    except ValueError:
        return Check("po-token", False, _("needs a local HTTP or HTTPS URL"))
    if (
        not address.is_loopback
        or "%" in host
        or parts.scheme not in ("http", "https")
        or parts.username is not None
        or parts.query
        or parts.fragment
        or port == 0
    ):
        return Check("po-token", False, _("needs a local HTTP or HTTPS URL"))

    ok, helper_ver = await asyncio.to_thread(
        _ping_helper, parts.scheme, str(address), port, parts.path.rstrip("/") + "/ping"
    )
    if not ok:
        return Check("po-token", False, _("not answering"))
    plugin_ver = _pkg_version("bgutil-ytdlp-pot-provider")
    if not plugin_ver:
        return Check("po-token", False, _("helper answering, plugin version unknown"))
    if helper_ver and helper_ver.split(".")[0] != plugin_ver.split(".")[0]:
        return Check(
            "po-token",
            False,
            _f("version mismatch (helper {helper}, plugin {plugin})", helper=helper_ver, plugin=plugin_ver),
        )
    if helper_ver:
        return Check("po-token", True, _f("answering ({ver})", ver=helper_ver))
    return Check("po-token", True, _("answering, helper version unknown"))


async def _check_ytdlp(ctx: Any) -> Check:
    ver = _release_number(ctx.downloader.version) or _pkg_version("yt-dlp")
    if not ver:
        return Check("yt-dlp", False, _("version unknown"))
    rel = _parse_ytdlp_date(ver)
    if rel is None:
        return Check("yt-dlp", True, ver)
    days = max(0, (datetime.now(timezone.utc).date() - rel).days)
    detail = _f("{version} ({days} days old)", version=ver, days=days)
    return Check("yt-dlp", days <= _YTDLP_MAX_AGE_DAYS, detail)


async def _check_gallery_dl(_ctx: Any) -> Check:
    ver = _pkg_version("gallery-dl")
    if not ver:
        return Check("gallery-dl", False, _("not installed or version unknown"))
    return Check("gallery-dl", True, ver)


async def _check_cookies(ctx: Any) -> Check:
    cookies = getattr(ctx, "cookies", None)
    if cookies is None:
        return Check("cookies", None, _("none loaded (optional)"))
    rows = await asyncio.to_thread(cookies.status)
    if not rows:
        return Check("cookies", None, _("none loaded (optional)"))
    site_exp: dict[str, float] = {}
    for row in rows:
        domain = row["domain"]
        expiry = row.get("latest") or row.get("expires") or 0
        site_exp[domain] = max(site_exp.get(domain, 0), expiry)

    now = time.time()
    horizon = now + _COOKIE_WARN_DAYS * 86400
    expired = sum(0 < expiry <= now for expiry in site_exp.values())
    expiring = sum(now < expiry <= horizon for expiry in site_exp.values())
    base = _f("{n} site(s) with cookies", n=len(site_exp))
    notes = [base]
    if expired:
        notes.append(_f("{n} expired", n=expired))
    if expiring:
        notes.append(_f("{n} expiring within 7 days", n=expiring))
    return Check("cookies", not (expired or expiring), " · ".join(notes))


async def _check_disk(ctx: Any) -> Check:
    cfg = getattr(ctx, "cfg", None)
    dl_dir = getattr(cfg, "downloads_dir", None)
    if not dl_dir:
        return Check("disk", False, _("downloads folder not configured"))
    try:
        free = (await asyncio.to_thread(shutil.disk_usage, dl_dir)).free
    except OSError:
        return Check("disk", False, _("cannot read downloads folder"))
    if free < _DISK_MIN_FREE:
        return Check("disk", False, _f("{free} free (below 2 GB)", free=fmt_size(free)))
    return Check("disk", True, _f("{free} free", free=fmt_size(free)))


async def _check_database(ctx: Any) -> Check:
    await ctx.db.stats()
    return Check("database", True, _("readable"))


async def _check_ai(ctx: Any) -> Check:
    cfg = ctx.cfg
    features = []
    if cfg.stt_api_key:
        features.append(_("speech-to-text"))
    if cfg.translate_api_key:
        features.append(_("translation"))
    if cfg.whisper_model:
        features.append(_("offline Whisper"))
    if features:
        return Check("AI", True, ", ".join(features))
    return Check("AI", None, _("no AI features enabled (optional)"))


async def _check_proxies(ctx: Any) -> Check:
    cfg = ctx.cfg
    options = []
    if cfg.proxy:
        options.append(_("default"))
    if cfg.youtube_proxy:
        options.append(_("YouTube"))
    if cfg.fallback_proxy:
        options.append(_("fallback"))
    if cfg.proxy_pool:
        options.append(_f("pool ({n})", n=len(cfg.proxy_pool)))
    if not options:
        return Check("proxies", None, _("none configured (direct)"))
    return Check("proxies", True, _f("configured ({options})", options=", ".join(options)))


async def _safe(name: str, coro_fn: Callable[[Any], Awaitable[Check]], ctx: Any) -> Check:
    try:
        return await asyncio.wait_for(coro_fn(ctx), timeout=4.0)
    except asyncio.TimeoutError:
        return Check(name, False, _("timed out"))
    except Exception:  # noqa: BLE001
        log.warning("doctor check %s failed", name)
        return Check(name, False, _("check failed"))


async def run_checks(ctx: Any) -> list[Check]:
    """Run all self-hosted health checks independently without raising."""
    specs: tuple[tuple[str, Callable[[Any], Awaitable[Check]]], ...] = (
        ("ffmpeg", _check_ffmpeg),
        ("deno", _check_deno),
        ("aria2c", _check_aria2c),
        ("po-token", _check_pot),
        ("yt-dlp", _check_ytdlp),
        ("gallery-dl", _check_gallery_dl),
        (N_("cookies"), _check_cookies),
        (N_("disk"), _check_disk),
        (N_("database"), _check_database),
        ("AI", _check_ai),
        (N_("proxies"), _check_proxies),
    )
    return list(await asyncio.gather(*(_safe(name, fn, ctx) for name, fn in specs)))


def format_report(checks: Sequence[Check]) -> str:
    """Format diagnostic checks into short Telegram-safe HTML."""
    lines = [_("🩺 <b>Doctor</b>"), ""]
    problems = 0
    for c in checks:
        if c.ok is True:
            icon = "✅"
        elif c.ok is False:
            icon = "⚠️"
            problems += 1
        else:
            icon = "➖"
        lines.append(f"{icon} <b>{esc(_(c.name))}</b>: {esc(c.detail)}")
        if c.ok is False:
            lines.append(f"  <i>{esc(_advice_for(c))}</i>")
    lines.append("")
    if problems:
        lines.append(_f("⚠️ {n} issue(s) found.", n=problems))
    else:
        lines.append(_("✅ Everything looks healthy."))
    return "\n".join(lines)


def register_doctor(app: Client, ctx: Ctx) -> None:
    """Register the owner-only /doctor command."""

    @app.on_message(filters.private & owner_filter(ctx) & filters.command("doctor"))
    async def doctor_cmd(_client: Client, m: Message) -> None:
        user = await ctx.load_user(m.from_user)
        with use_lang(user.lang):
            status = await ctx.send(m.chat.id, _("🩺 Checking setup…"))
            report = format_report(await run_checks(ctx))
            if not status or not await ctx.edit(m.chat.id, status.id, report):
                await ctx.send(m.chat.id, report)
