"""`python -m bot` entrypoint: logging, wiring, background tasks, graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from pyrogram import idle

from .config import Settings, load_settings
from .cookies import CookieManager
from .db import Database
from .downloader import Downloader
from .redact import RedactingFormatter
from .tg.app import build_app
from .tg.ctx import Ctx

log = logging.getLogger("bot")

CLEANUP_INTERVAL = 30 * 60
JOB_DIR_MAX_AGE = 2 * 3600
SHUTDOWN_TIMEOUT = 10


def setup_logging(cfg: Settings) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
    # URLs are cut down to their site in every log line, so /logs never shows what people download
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    log_dir = cfg.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    file_h = RotatingFileHandler(log_dir / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    file_h.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.INFO)
    root.addHandler(file_h)
    root.addHandler(console)
    logging.getLogger("pyrogram").setLevel(logging.WARNING)


def clean_downloads(root: Path, max_age: float = 0.0, *, active: frozenset[Path] = frozenset()) -> int:
    """Remove job dirs/files older than max_age seconds (0 = everything). Returns count removed."""
    removed = 0
    now = time.time()
    for entry in root.iterdir() if root.exists() else []:
        try:
            if entry in active or (max_age and now - entry.stat().st_mtime < max_age):
                continue
            shutil.rmtree(entry, ignore_errors=True) if entry.is_dir() else entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            log.debug("cleanup failed for %s", entry, exc_info=True)
    return removed


async def cleanup_loop(ctx: Ctx) -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL)
        try:
            n = await asyncio.to_thread(clean_downloads, ctx.cfg.downloads_dir, JOB_DIR_MAX_AGE,
                                        active=frozenset(ctx.working_dirs))
            if n:
                log.info("cleaned %d stale download entries", n)
        except Exception:  # noqa: BLE001
            log.exception("download cleanup failed")


_LOCK = None  # keeps the single-instance lock file open for the life of the process


def single_instance(data_dir: Path) -> None:
    """Exit if another copy of the bot already runs from this folder (it would share the DB and downloads)."""
    global _LOCK
    _LOCK = open(data_dir / "bot.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            _LOCK.seek(0)
            msvcrt.locking(_LOCK.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_LOCK.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another copy of the bot is already running from this folder. Stop it first.")


async def amain() -> None:
    cfg = load_settings()
    setup_logging(cfg)
    single_instance(cfg.data_dir)
    clean_downloads(cfg.downloads_dir)
    db = Database()
    await db.connect(cfg.data_dir / "bot.db")
    cookies = CookieManager(cfg.cookies_dir, cfg.data_dir)
    downloader = Downloader(cfg, cookies)
    tgapp = build_app(cfg, db, downloader, cookies)
    ctx = tgapp.ctx
    background: list[asyncio.Task] = []
    restart = False

    async def shutdown() -> None:
        log.info("shutting down")
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await tgapp.stop()
        downloader.close()
        await db.close()

    try:
        await tgapp.start()
        background.append(asyncio.create_task(cleanup_loop(ctx), name="cleanup"))
        if cfg.log_chat_id:
            try:
                await tgapp.client.send_message(cfg.log_chat_id, f"✅ Bot started (yt-dlp {downloader.version})")
            except Exception:  # noqa: BLE001
                log.warning("could not send startup notice to log chat", exc_info=True)
        log.info("bot is up (yt-dlp %s)", downloader.version)
        stop_signal = asyncio.create_task(idle())
        update_ready = asyncio.create_task(ctx.restart_requested.wait())
        try:
            done, _ = await asyncio.wait((stop_signal, update_ready), return_when=asyncio.FIRST_COMPLETED)
            restart = stop_signal not in done and update_ready in done
        finally:
            stop_signal.cancel()
            update_ready.cancel()
            await asyncio.gather(stop_signal, update_ready, return_exceptions=True)
        await ctx.drain()
    finally:
        closing = asyncio.create_task(shutdown())
        done, _ = await asyncio.wait({closing}, timeout=SHUTDOWN_TIMEOUT)
        if not done:
            log.warning("shutdown exceeded %ss", SHUTDOWN_TIMEOUT)
        else:
            closing.result()
        if restart or not done or (ctx.drain_finished and ctx.active_work()):
            # The service manager handles restarts. Running executor threads cannot be
            # interrupted by asyncio and must not keep the old process alive.
            if restart:
                log.info("Restarting after yt-dlp update")
            logging.shutdown()
            os._exit(0)


def install_network_guard(cfg) -> None:
    """Before anything connects: no connections to private/loopback addresses except configured services."""
    from .netguard import install_connect_guard, set_download_proxy
    set_download_proxy(getattr(cfg, "proxy", None) or next(iter(getattr(cfg, "proxy_pool", ()) or ()), None))
    install_connect_guard([getattr(cfg, k, None) for k in (
        "proxy", "youtube_proxy", "fallback_proxy", "pot_provider_url", "cobalt_api_url", "translate_api_url",
        "stt_api_url")] + list(getattr(cfg, "proxy_pool", ()) or ()))


def _fast_event_loop():
    """uvloop (Linux/macOS) makes the event loop noticeably faster; without it the normal loop is used."""
    if sys.platform == "win32" or os.environ.get("FETCHLING_NO_UVLOOP"):
        return None
    try:
        import uvloop  # type: ignore[import-not-found]
    except ImportError:
        return None
    return uvloop.new_event_loop


def main() -> None:
    install_network_guard(load_settings())
    loop_factory = _fast_event_loop()
    try:
        if loop_factory is not None:
            asyncio.run(amain(), loop_factory=loop_factory)
        else:
            asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
