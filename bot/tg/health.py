"""Health monitor, database backups and idle restarts.

Every few minutes the monitor looks at the last hour of downloads and tells the owner (in their
private chat) when something needs attention:

* a site starts failing (>= 3 failed attempts and >= 50 % of attempts in the last hour, server-side errors
  only: "the site blocked us", timeouts, broken extractor... not user mistakes like private videos).
  Blocks and "sign in" errors are almost always fixed by adding your own browser cookies (/cookies);
* a site's cookies are about to expire (all cookies of that domain gone within 3 days);
* the disk is nearly full;
* the YouTube PO-token helper stops answering.

Each alert has a cooldown so you are told once, not every 10 minutes, and a short "recovered" note follows when
a failing site works again.

Backups (off unless BACKUP_HOURS > 0): every BACKUP_HOURS the bot sends a compressed copy of its database to the
owner's private chat. /backup sends one right away.

Idle restart: create the file ``data/restart.request`` and the bot restarts itself once no download is running
(your service manager or run script starts it again). /update does the same after upgrading yt-dlp.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import shutil
import time
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from .. import provider_stats
from .i18n import _, _f
from .util import esc, fmt_date, fmt_size

if TYPE_CHECKING:  # pragma: no cover
    from .ctx import Ctx

log = logging.getLogger(__name__)

CHECK_EVERY = 600.0  # seconds between health checks
WINDOW = 3600  # look at the last hour of downloads
MIN_FAILS, MIN_RATIO = 3, 0.5
SITE_COOLDOWN = 3 * 3600
COOKIE_WARN_DAYS = 3
COOKIE_COOLDOWN = 24 * 3600
DISK_MIN_FREE = 3 * 1024**3  # 3 GB
DISK_COOLDOWN = 6 * 3600
POT_COOLDOWN = 6 * 3600
BACKUP_FIRST_DELAY = 600.0  # first backup at the earliest 10 min after a start
RESTART_POLL = 30.0

# error codes that mean "our side / the site pushed back", not "the user sent a bad link"
SERVER_ERRORS = frozenset({"generic", "bot_check", "rate_limited", "timeout", "login_required"})


def installed_plugin_version() -> str:
    """Version of the yt-dlp PO-token plugin in this environment ("" when it is not installed)."""
    try:
        from importlib.metadata import version

        return version("bgutil-ytdlp-pot-provider")
    except Exception:  # noqa: BLE001
        return ""


def site_of(url: str, key: str) -> str:
    """'youtube', 'tiktok', ... from the cache key (extractor) or else the URL's host."""
    if key and ":" in key:
        return key.split(":", 1)[0].split("|")[0] or "?"
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "?"
    parts = [p for p in host.split(".") if p not in ("www", "m", "vm", "vt")]
    return parts[-2] if len(parts) >= 2 else (parts[0] if parts else "?")


def failing_sites(rows: list[dict]) -> dict[str, tuple[int, int, str]]:
    """{site: (failed, attempts, most common error)} for sites over the alert threshold."""
    stats: dict[str, list] = {}
    for r in rows:
        if r.get("cached"):
            continue
        site = site_of(r.get("url") or "", r.get("key") or "")
        s = stats.setdefault(site, [0, 0, {}])
        err = r.get("error")
        if not r.get("ok") and err not in SERVER_ERRORS:
            continue  # user-side failure: neither success nor a site problem
        s[1] += 1
        if not r.get("ok"):
            s[0] += 1
            s[2][err] = s[2].get(err, 0) + 1
    out = {}
    for site, (failed, attempts, errs) in stats.items():
        if failed >= MIN_FAILS and failed / max(1, attempts) >= MIN_RATIO:
            top = max(errs.items(), key=lambda kv: kv[1])[0] if errs else "?"
            out[site] = (failed, attempts, top)
    return out


def ok_sites(rows: list[dict]) -> set[str]:
    return {site_of(r.get("url") or "", r.get("key") or "") for r in rows if r.get("ok") and not r.get("cached")}


ERROR_HINTS = {
    "bot_check": "the site is blocking the server: add cookies from your own browser with /cookies (best fix), "
    "use a proxy, or wait",
    "rate_limited": "too many requests to the site: your own cookies (/cookies) usually lift the limit",
    "login_required": "the site wants a login: add your own cookies with /cookies (see cookies/README.txt)",
    "timeout": "requests are timing out",
    "generic": "yt-dlp errors: often fixed by a yt-dlp update",
}


class Health:
    def __init__(self, ctx: "Ctx") -> None:
        self.ctx = ctx
        self._last: dict[str, float] = {}
        self._failing: set[str] = set()

    def _cool(self, key: str, seconds: float) -> bool:
        """True (and arm the cooldown) when an alert for `key` may be sent now."""
        now = time.monotonic()
        if now - self._last.get(key, -1e12) < seconds:
            return False
        self._last[key] = now
        return True

    async def alert(self, text: str) -> None:
        for chat in self.ctx.admin_targets():
            try:
                await self.ctx.send(chat, text)
            except Exception:  # noqa: BLE001
                log.warning("health alert to %s failed", chat, exc_info=True)

    # ------------------------------------------------------------------ checks
    async def check_sites(self) -> list[str]:
        rows = await self.ctx.db.recent_downloads(int(time.time()) - WINDOW)
        bad = failing_sites(rows)
        msgs = []
        for site, (failed, attempts, top) in sorted(bad.items()):
            if self._cool(f"site:{site}", SITE_COOLDOWN):
                hint = ERROR_HINTS.get(top, "")
                msgs.append(
                    f"🚨 <b>{esc(site)}</b> is failing: {failed} of {attempts} downloads in the last hour "
                    f"(<code>{esc(top)}</code>)" + (f"\n<i>{esc(hint)}</i>" if hint else "")
                )
        good = ok_sites(rows)
        for site in sorted(self._failing - set(bad)):
            if site in good:
                msgs.append(f"✅ <b>{esc(site)}</b> works again.")
                self._last.pop(f"site:{site}", None)
        self._failing = (self._failing | set(bad)) - (good - set(bad))
        return msgs

    def check_cookies(self) -> list[str]:
        now = time.time()
        latest: dict[str, float] = {}
        for r in self.ctx.cookies.status():
            if r.get("latest"):
                latest[r["domain"]] = max(latest.get(r["domain"], 0), r["latest"])
        msgs = []
        for dom, exp in sorted(latest.items()):
            if exp - now < COOKIE_WARN_DAYS * 86400 and self._cool(f"cookie:{dom}", COOKIE_COOLDOWN):
                when = "already expired" if exp < now else f"expire {fmt_date(exp)}"
                msgs.append(
                    f"🍪 Cookies for <b>{esc(dom)}</b> {when}. Send fresh ones to the bot in your private chat with the caption /cookies."
                )
        return msgs

    def check_disk(self) -> list[str]:
        try:
            free = shutil.disk_usage(self.ctx.cfg.downloads_dir).free
        except OSError:
            return []
        if free < DISK_MIN_FREE and self._cool("disk", DISK_COOLDOWN):
            return [f"💽 Low disk space: only {fmt_size(free)} free."]
        return []

    async def check_pot(self) -> list[str]:
        url = self.ctx.cfg.pot_provider_url
        if not url:
            return []

        def ping() -> tuple[bool, str]:
            """(answering, the helper's version or "")."""
            try:
                with urllib.request.urlopen(url.rstrip("/") + "/ping", timeout=5) as resp:  # noqa: S310 - local
                    ok = resp.status < 500
                    try:
                        return ok, str(json.loads(resp.read(4096)).get("version") or "")
                    except (ValueError, AttributeError):
                        return ok, ""
            except Exception:  # noqa: BLE001
                return False, ""

        ok, helper = await asyncio.to_thread(ping)
        if not ok:
            if self._cool("pot", POT_COOLDOWN):
                return [
                    "🛡 The YouTube PO-token helper is not answering. YouTube downloads may fail. "
                    "Check that bgutil-pot is running (/doctor shows its status)."
                ]
            return []
        plugin = installed_plugin_version()
        if (
            helper
            and plugin
            and helper.split(".")[0] != plugin.split(".")[0]
            and self._cool("pot-version", POT_COOLDOWN)
        ):
            return [
                f"🛡 The PO-token helper is version <code>{esc(helper)}</code> but the yt-dlp plugin is "
                f"<code>{esc(plugin)}</code>. The major versions must match or YouTube tokens stop working."
            ]
        return []

    async def run_once(self) -> list[str]:
        msgs: list[str] = []
        for check in (self.check_sites, self.check_pot):
            try:
                msgs += await check()
            except Exception:  # noqa: BLE001
                log.warning("health check %s failed", check.__name__, exc_info=True)
        for sync_check in (self.check_cookies, self.check_disk):
            try:
                msgs += sync_check()
            except Exception:  # noqa: BLE001
                log.warning("health check %s failed", sync_check.__name__, exc_info=True)
        return msgs

    async def loop(self) -> None:
        await asyncio.sleep(90)  # let the bot settle after a (re)start
        while True:
            if self.ctx.cfg.health_alerts:
                msgs = await self.run_once()
                if msgs:
                    await self.alert("🩺 <b>Health</b>\n\n" + "\n\n".join(msgs))
            await asyncio.sleep(CHECK_EVERY)

    async def report(self) -> str:
        """/health: everything, ignoring cooldowns."""
        saved, self._last = self._last, {}
        try:
            msgs = await self.run_once()
        finally:
            self._last = saved | self._last
        rows = await self.ctx.db.recent_downloads(int(time.time()) - WINDOW)
        fresh = [r for r in rows if not r.get("cached")]
        ok = sum(1 for r in fresh if r.get("ok"))
        head = (
            f"🩺 <b>Health</b>\nLast hour: {ok}/{len(fresh)} fresh downloads OK, "
            f"{sum(1 for r in rows if r.get('cached'))} cache hits.\n"
            f"yt-dlp <code>{esc(self.ctx.downloader.version)}</code>"
        )
        if getattr(getattr(self.ctx, "cfg", None), "stt_api_key", ""):
            from ..stt_guard import Guard

            today, month, opened = await Guard(self.ctx.db, self.ctx.cfg).snapshot()
            head += "\n" + _f(
                "STT: {today}/{daily} min today; {month}/{monthly} min month; breaker {state}",
                today=f"{today:.1f}",
                daily=self.ctx.cfg.stt_global_daily_minutes,
                month=f"{month:.1f}",
                monthly=self.ctx.cfg.stt_global_monthly_minutes,
                state=_("open") if opened else _("closed"),
            )
        if getattr(getattr(self.ctx, "cfg", None), "translate_api_key", ""):
            from ..translate_guard import Guard

            today, month, opened = await Guard(self.ctx.db, self.ctx.cfg).snapshot()
            head += "\n" + _f(
                "Translation: {today}/{daily} chars today; {month}/{monthly} chars month; breaker {state}",
                today=today,
                daily=self.ctx.cfg.translate_global_daily_chars,
                month=month,
                monthly=self.ctx.cfg.translate_global_monthly_chars,
                state=_("open") if opened else _("closed"),
            )
        counts = provider_stats.snapshot()
        if counts:
            head += "\n\n" + _("Providers since restart (lookup OK/fail; file OK/fail):")
            for name, values in counts.items():
                head += (
                    f"\n<code>{esc(name)}</code>: {values.get('lookup_ok', 0)}/{values.get('lookup_fail', 0)}; "
                    f"{values.get('file_ok', 0)}/{values.get('file_fail', 0)}"
                )
        return head + "\n\n" + ("\n\n".join(msgs) if msgs else "✅ Nothing to report.")

    # ------------------------------------------------------------------ off-server backup
    async def backup_once(self, chat_id: int | None = None) -> bool:
        """Send a compressed copy of the database to `chat_id` (default: the owner's private chat)."""
        ctx = self.ctx
        cfg = ctx.cfg
        target = chat_id or (min(cfg.admin_ids) if cfg.admin_ids else None)
        if not target or ctx.client is None:
            return False
        stamp = time.strftime("%Y%m%d-%H%M", time.gmtime())
        with TemporaryDirectory(prefix="backup-", dir=cfg.data_dir) as folder:
            raw = Path(folder) / "bot.db"
            packed = Path(folder) / f"fetchling-{stamp}.db.gz"

            def pack() -> None:
                with raw.open("rb") as src, gzip.open(packed, "wb", compresslevel=6) as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)

            await ctx.db.backup_to(raw)
            await asyncio.to_thread(pack)
            await ctx.client.send_document(
                target,
                str(packed),
                disable_notification=True,
                caption=(
                    f"🗄 <b>Database backup</b> · {esc(cfg.brand)} · {stamp} UTC · "
                    f"{fmt_size(packed.stat().st_size)}\nKeep this file private: it holds user ids, grants and history."
                ),
            )
        (cfg.data_dir / "backup.stamp").write_text(str(int(time.time())), encoding="utf-8")
        log.info("database backup sent to %s", target)
        return True

    async def backup_loop(self) -> None:
        """Every cfg.backup_hours (0 = off, the default): send the database to the owner, so a dead server
        doesn't lose grants, history and follows. Restore: unzip it into data/bot.db while the bot is stopped."""
        every = self.ctx.cfg.backup_hours * 3600
        if every <= 0:
            return
        stamp = self.ctx.cfg.data_dir / "backup.stamp"
        await asyncio.sleep(BACKUP_FIRST_DELAY)
        while True:
            try:
                last = int(stamp.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                last = 0
            wait = last + every - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait, 3600))
                continue
            try:
                await self.backup_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("database backup failed", exc_info=True)
                await self.alert("🗄 The database backup could not be sent. Details are in the log (/logs).")
                await asyncio.sleep(3600)

    # ------------------------------------------------------------------ auto-update handshake
    async def restart_watch(self) -> None:
        """Restart cleanly (once downloads are finished) when data/restart.request appears."""
        flag = self.ctx.cfg.data_dir / "restart.request"
        while True:
            await asyncio.sleep(RESTART_POLL)
            if not flag.exists():
                continue
            try:
                flag.unlink()
            except OSError:
                pass
            self.ctx.restart_requested.set()
            self.ctx.spawn(
                self.alert("♻️ Restart requested. Restarting once running downloads are finished…"), "update-alert"
            )
            return
