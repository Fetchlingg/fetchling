"""Owner commands (cfg.owner_id only; everyone else gets no response at all).

/grant <id> [days]   let someone use the bot (no days = until /revoke)
/revoke <id>         take access away again
/users               who has access right now
/admin               bot status: version, jobs, cookies, counts
/cookies             cookie status; send a cookie file with the caption /cookies to add one
/uncache <url>       forget the cached copy of a link
/update              update yt-dlp and restart
/health              site failures, cookies, disk, AI budgets
/backup              send a database backup now
/logs                last 100 log lines

The bot never copies, stores or forwards what people send it. The owner only sees grant lists and counts.
"""

from __future__ import annotations

import asyncio
import io
import logging
import sys
import time
from collections import deque
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, Message

from .. import photos
from ..cookies import MAX_UPLOAD_BYTES
from . import keyboards as kb
from . import texts
from .ctx import Ctx
from .i18n import use_lang
from .util import esc, extract_urls, fmt_date, fmt_duration_words, normalize_url

log = logging.getLogger(__name__)

PIP_TARGETS = ["yt-dlp[default,curl-cffi]", "bgutil-ytdlp-pot-provider", "gallery-dl"]
FOREVER_DAYS = 36500
MAX_GRANT_DAYS = 3650


# --------------------------------------------------------------------------- pure helpers


def cookies_summary(rows: list[dict]) -> str:
    if not rows:
        return "none"
    total = sum(int(r.get("count") or 0) for r in rows)
    now = time.time()
    expired = sum(1 for r in rows if r.get("expires") and r["expires"] < now)
    out = f"{len(rows)} domains · {total} cookies"
    return out + (f" · ⚠️ {expired} expired" if expired else "")


def cookies_table(rows: list[dict]) -> str:
    if not rows:
        return (
            '🍪 <b>Cookies</b>\n\nNo cookies loaded yet. If sites start blocking downloads ("sign in", '
            '"rate limit", age-restricted posts), add cookies from your own browser: send a .txt/.json '
            "cookie file here with the caption <code>/cookies</code>, or drop it into the <code>cookies/</code> "
            "folder. See <code>cookies/README.txt</code>."
        )
    lines = ["🍪 <b>Cookies</b>", ""]
    now = time.time()
    for r in rows:
        exp = r.get("expires")
        when = "session" if not exp else (f"⚠️ expired {fmt_date(exp)}" if exp < now else f"until {fmt_date(exp)}")
        lines.append(f"• <code>{esc(r.get('domain'))}</code> · {r.get('count')} · {when} · {esc(r.get('file'))}")
    return "\n".join(lines)


def tail_lines(path: Any, n: int = 100) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return "".join(deque(fh, maxlen=n))
    except OSError:
        return ""


def parse_id(args: list[str]) -> int | None:
    try:
        value = int(args[0])
    except (IndexError, ValueError):
        return None
    return value if value > 0 else None


def parse_days(args: list[str]) -> int | None:
    """Second argument of /grant: a number of days, or nothing (= until /revoke). None when invalid."""
    if len(args) < 2:
        return FOREVER_DAYS
    try:
        days = int(args[1])
    except ValueError:
        return None
    return days if 0 < days <= MAX_GRANT_DAYS else None


def uptime(ctx: Ctx) -> str:
    return fmt_duration_words(int(time.time() - ctx.started_at))


async def admin_panel(ctx: Ctx) -> str:
    stats = await ctx.db.stats()
    sch = ctx.scheduler
    return texts.admin_panel(
        stats,
        ctx.downloader.version,
        cookies_summary(ctx.cookies.status()),
        sch.running,
        sch.waiting,
        sch.slots,
        ctx.user_jobs.count(),
        uptime(ctx),
    )


async def pip_upgrade() -> tuple[bool, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "pip",
        "install",
        "-U",
        *PIP_TARGETS,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    return proc.returncode == 0, out.decode(errors="replace")[-600:]


async def installed_ytdlp_version() -> str:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import yt_dlp.version as v; print(v.__version__)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return out.decode().strip() or "?"


# --------------------------------------------------------------------------- access


async def grant(ctx: Ctx, user_id: int, days: int) -> str:
    if user_id in ctx.cfg.admin_ids:
        return "You're the owner: you always have access."
    try:
        until = await ctx.db.grant_access(user_id, days)
    except Exception:  # noqa: BLE001
        log.warning("grant: saving failed", exc_info=True)
        ctx.invalidate_user(user_id)
        if not await ctx.db.has_access(user_id):
            return f"⚠️ Saving failed, so <code>{user_id}</code> still has no access (see /logs). Try /grant again."
        getattr(ctx, "revoked", set()).discard(user_id)  # the database has the grant: memory must agree
        return (
            f"✅ <code>{user_id}</code> can use the bot, but the backup copy of the access list "
            "(data/grants.json) could not be written; see /logs."
        )
    ctx.invalidate_user(user_id)
    getattr(ctx, "revoked", set()).discard(user_id)
    target = await ctx.user_by_id(user_id)
    with use_lang(target.lang if target else "en"):
        delivered = await ctx.send(user_id, texts.granted_text(until if days < FOREVER_DAYS else 0, ctx.cfg.brand))
    how_long = "until you /revoke it" if days >= FOREVER_DAYS else f"for {days} days (until {fmt_date(until)})"
    note = (
        ""
        if delivered
        else ("\nThey haven't opened the bot yet, so they weren't told. It works as soon as they press Start.")
    )
    return f"✅ <code>{user_id}</code> can use the bot {how_long}.{note}"


async def revoke(ctx: Ctx, user_id: int) -> str:
    if user_id in ctx.cfg.admin_ids:
        return "You're the owner: your access can't be revoked."
    had = await ctx.db.has_access(user_id)
    # stop them in memory first, so nothing below (a failed write) can leave them working
    if isinstance(getattr(ctx, "revoked", None), set):
        ctx.revoked.add(user_id)
    ctx.invalidate_user(user_id)
    ctx.user_jobs.cancel_user(user_id)
    note = ""
    try:
        await ctx.db.set_access_until(user_id, -1)  # -1 = revoked: marks the DB as having grant history
    except Exception:  # noqa: BLE001
        log.warning("revoke: saving failed", exc_info=True)
        if await ctx.db.has_access(user_id):
            return (
                f"⚠️ <code>{user_id}</code> is blocked until the bot restarts, but saving failed "
                "(see /logs). Try /revoke again."
            )
        note = "\n⚠️ The backup copy of the access list (data/grants.json) could not be written; see /logs."
    try:
        await ctx.db.forget_follows(user_id)
    except Exception:  # noqa: BLE001
        log.warning("revoke: removing follows failed", exc_info=True)
        note += "\n⚠️ Their follows could not be removed; see /logs."
    return (
        f"✅ Access removed for <code>{user_id}</code>."
        if had
        else f"<code>{user_id}</code> didn't have access. Nothing changed."
    ) + note


async def users_text(ctx: Ctx) -> str:
    rows = await ctx.db.list_granted()
    if not rows:
        return (
            "👥 <b>Access</b>\n\nOnly you can use the bot right now.\n"
            "Give someone access with <code>/grant &lt;user_id&gt;</code>. They can see their id by "
            "sending /start to the bot."
        )
    lines = [f"👥 <b>Access</b> · {len(rows)} {'person' if len(rows) == 1 else 'people'} besides you", ""]
    forever = time.time() + (FOREVER_DAYS - MAX_GRANT_DAYS) * 86400
    for r in rows:
        until = int(r.get("access_until") or 0)
        when = "until revoked" if until > forever else f"until {fmt_date(until)}"
        name = esc(r.get("first_name") or "?")
        handle = f" @{esc(r['username'])}" if r.get("username") else ""
        lines.append(f"• <code>{r['id']}</code> {name}{handle} · {when}")
    lines += ["", "Remove someone with <code>/revoke &lt;user_id&gt;</code>."]
    return "\n".join(lines)


# --------------------------------------------------------------------------- registration


def register_admin_handlers(app: Client, ctx: Ctx) -> None:
    ids = ctx.cfg.admin_ids
    is_admin = filters.create(
        lambda _, __, u: bool(getattr(u, "from_user", None)) and u.from_user.id in ids, name="IsOwner"
    )
    private_admin = filters.private & is_admin

    def args_of(m: Message) -> list[str]:
        return list(m.command[1:])

    @app.on_message(private_admin & filters.command("admin"))
    async def admin_cmd(client: Client, m: Message) -> None:
        await ctx.send(m.chat.id, await admin_panel(ctx), kb.admin_kb())

    @app.on_callback_query(is_admin & filters.regex(r"^adm:r$"))
    async def admin_refresh(client: Client, q: CallbackQuery) -> None:
        await q.answer("Refreshed")
        if q.message is not None:
            await ctx.edit(q.message.chat.id, q.message.id, await admin_panel(ctx), kb.admin_kb())

    # ---- access ------------------------------------------------------------------------------------
    @app.on_message(private_admin & filters.command("grant"))
    async def grant_cmd(client: Client, m: Message) -> None:
        a = args_of(m)
        uid, days = parse_id(a), parse_days(a)
        if uid is None or days is None:
            await ctx.send(
                m.chat.id,
                "Usage: <code>/grant &lt;user_id&gt;</code> (until you revoke it) or "
                f"<code>/grant &lt;user_id&gt; &lt;days&gt;</code> (1 to {MAX_GRANT_DAYS} days).\n"
                "People see their user id when they send /start to the bot.",
            )
            return
        await ctx.send(m.chat.id, await grant(ctx, uid, days))

    @app.on_message(private_admin & filters.command("revoke"))
    async def revoke_cmd(client: Client, m: Message) -> None:
        uid = parse_id(args_of(m))
        if uid is None:
            await ctx.send(m.chat.id, "Usage: <code>/revoke &lt;user_id&gt;</code> (see /users for the list).")
            return
        await ctx.send(m.chat.id, await revoke(ctx, uid))

    @app.on_message(private_admin & filters.command("users"))
    async def users_cmd(client: Client, m: Message) -> None:
        await ctx.send(m.chat.id, await users_text(ctx))

    # ---- cookies -----------------------------------------------------------------------------------
    @app.on_message(private_admin & filters.text & filters.command("cookies"))
    async def cookies_cmd(client: Client, m: Message) -> None:
        await ctx.send(m.chat.id, cookies_table(ctx.cookies.status()))

    @app.on_message(
        private_admin
        & filters.document
        & filters.create(
            lambda _, __, m: (m.caption or "").lstrip().lower().startswith("/cookies"), name="CookiesCaption"
        )
    )
    async def cookies_upload(client: Client, m: Message) -> None:
        name = m.document.file_name or "cookies.txt"
        try:
            size = int(m.document.file_size or 0)
            if size <= 0 or size > MAX_UPLOAD_BYTES:  # unknown size: never read it all into memory
                raise ValueError("file is too large" if size else "file size unknown")
            buf = await client.download_media(m, in_memory=True)
            data = buf.getvalue()
            if len(data) > MAX_UPLOAD_BYTES:
                raise ValueError("file is too large")
            summary = ctx.cookies.save_upload(name, data)
        except ValueError as exc:
            await ctx.send(m.chat.id, f"❌ Not saved: {esc(exc)}", None, m.id)
            return
        await ctx.send(m.chat.id, f"✅ {esc(summary)}\nYou can delete the message with the file now.", None, m.id)

    # ---- uncache -----------------------------------------------------------------------------------
    @app.on_message(private_admin & filters.command("uncache"))
    async def uncache_cmd(client: Client, m: Message) -> None:
        arg = " ".join(args_of(m)).strip()
        if not arg:
            await ctx.send(m.chat.id, "Usage: <code>/uncache &lt;url or key&gt;</code>")
            return
        prefix = arg
        if extract_urls(arg):
            url = normalize_url(extract_urls(arg)[0])
            prefix = ctx.downloader.quick_id(url) or await ctx.db.alias_get(url) or ""
            if not prefix:
                try:
                    prefix = (await asyncio.wait_for(ctx.downloader.extract(url), 120)).base_key
                except Exception:  # noqa: BLE001
                    log.info("uncache: cannot resolve the link", exc_info=True)
                    if not photos.key_for(url).startswith("photos:"):
                        await ctx.send(m.chat.id, "Couldn't resolve that URL to a cache key.")
                        return
            n = 0
            album_bases = {photos.key_for(url), await ctx.db.alias_get(url) or ""}
            for base in filter(lambda b: b.startswith("photos:"), album_bases):  # albums: bare key or key:doc
                n += await ctx.db.cache_delete_exact(base) + await ctx.db.cache_delete_exact(base + ":doc")
            if prefix:
                prefix += "|"
                n += await ctx.db.cache_delete(prefix)
            else:
                prefix = photos.key_for(url)
        else:
            n = await ctx.db.cache_delete(prefix)
        await ctx.send(m.chat.id, f"🗑 Removed <b>{n}</b> cache entries for <code>{esc(prefix)}</code>.")

    # ---- update / health / backup / logs -----------------------------------------------------------
    @app.on_message(private_admin & filters.command("update"))
    async def update_cmd(client: Client, m: Message) -> None:
        ctx.spawn(do_update(m.chat.id), "update")

    async def do_update(chat_id: int) -> None:
        old = ctx.downloader.version
        status = await ctx.send(chat_id, f"⬆️ Updating yt-dlp (current <code>{esc(old)}</code>)…")
        ok, tail = await pip_upgrade()
        sid = getattr(status, "id", None)
        if not ok:
            log.error("pip upgrade failed: %s", tail)
            if sid:
                await ctx.edit(chat_id, sid, "❌ Update failed. Details are in the log (/logs).")
            return
        new = await installed_ytdlp_version()
        if new == old and "Successfully installed" not in tail:
            if sid:
                await ctx.edit(chat_id, sid, f"✅ yt-dlp <code>{esc(old)}</code> is already the newest version.")
            return
        text = (
            f"✅ yt-dlp <code>{esc(old)}</code> → <code>{esc(new)}</code>\n"
            if new != old
            else "✅ Helper packages updated.\n"
        ) + "♻️ Restarting once running downloads are finished…"
        if sid:
            await ctx.edit(chat_id, sid, text)
        ctx.restart_requested.set()

    @app.on_message(private_admin & filters.command("health"))
    async def health_cmd(client: Client, m: Message) -> None:
        if ctx.health is None:
            await ctx.send(m.chat.id, "Health monitor is not running.")
            return
        await ctx.send(m.chat.id, await ctx.health.report())

    @app.on_message(private_admin & filters.command("backup"))
    async def backup_cmd(client: Client, m: Message) -> None:
        if ctx.health is None:
            await ctx.send(m.chat.id, "Health monitor is not running.")
            return
        try:
            await ctx.health.backup_once(m.chat.id)
        except Exception:  # noqa: BLE001
            log.exception("manual backup failed")
            await ctx.send(m.chat.id, "❌ Backup failed. Details are in the log (/logs).")

    @app.on_message(private_admin & filters.command("logs"))
    async def logs_cmd(client: Client, m: Message) -> None:
        data = tail_lines(ctx.cfg.data_dir / "logs" / "bot.log", 100)
        if not data:
            await ctx.send(m.chat.id, "Log is empty.")
            return
        buf = io.BytesIO(data.encode())
        buf.name = "bot-log-tail.txt"
        await client.send_document(m.chat.id, buf, caption="Last 100 log lines")
