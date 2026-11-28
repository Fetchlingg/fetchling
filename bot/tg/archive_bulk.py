"""Files people send that aren't media: archives (📦 Unzip) and .txt lists of links (download them all).

Runs before the toolbox handler; anything that isn't an archive or a link list goes on to the toolbox.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import archives, bulk
from ..errors import UserFacingError
from .ctx import access_lost
from .i18n import _, _f
from .util import BLOCKED_ERRORS, fmt_size, with_flood_retry

log = logging.getLogger(__name__)

ARCHIVE_EXTS = (".zip", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz", ".7z", ".rar", ".001")
MAX_ARCHIVE_FILES = 50
LINKS_SHARE = 0.8  # a .txt counts as a link list when at least 80% of its lines are links


def _is_archive_name(name: str) -> bool:
    n = name.lower()
    return n.endswith(ARCHIVE_EXTS) and archives.is_archive(Path(n))


def _doc_name(m: Message) -> str:
    return getattr(getattr(m, "document", None), "file_name", "") or ""


def register_archive_bulk(app: Client, ctx: Any, flow: Any) -> None:
    pending: dict[str, Message] = {}  # session id -> the message with the archive

    def _matches(_f: Any, _c: Client, m: Message) -> bool:
        name = _doc_name(m).lower()
        return bool(getattr(m, "document", None)) and (name.endswith(".txt") or _is_archive_name(name))

    @app.on_message(filters.private & filters.document & filters.create(_matches, name="ArchiveOrList"), group=0)
    async def on_doc(client: Client, m: Message) -> None:
        user = await ctx.gate(m.from_user)
        if user is None or access_lost(ctx, user):
            return
        name = _doc_name(m)
        size = int(m.document.file_size or 0)
        if name.lower().endswith(".txt"):
            if not 0 < size <= 512 * 1024:
                m.continue_propagation()
            buf = await client.download_media(m, in_memory=True)
            data = buf.getvalue()[: 512 * 1024]
            lines = [ln.strip() for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
            links = bulk.links_from_file(data, limit=int(getattr(ctx.cfg, "bulk_max_links", 20)))
            if not links or len(links) < LINKS_SHARE * len(lines):
                m.continue_propagation()  # an ordinary text file: the toolbox handles it
            await ctx.send(
                m.chat.id, _f("📋 Found {n} link(s). Downloading them one by one…", n=len(links)), None, m.id
            )
            ctx.spawn(flow.handle_text_urls(user, m.chat.id, "\n".join(links), m.id), "bulk-file")
            m.stop_propagation()
        cap = user.plan.max_bytes or 2 * 1024**3
        if size <= 0 or size > cap:
            await ctx.send(m.chat.id, _("📦 This archive is too big for me."), None, m.id)
            m.stop_propagation()
        sid = ctx.sessions.put(type("ArchiveSession", (), {"user_id": user.id})())
        pending[sid] = m
        if len(pending) > 200:
            pending.pop(next(iter(pending)))
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(_("📦 Unzip and send the files"), callback_data=f"uz:{sid}")]]
        )
        await ctx.send(m.chat.id, _f("📦 <b>{name}</b> · {size}", name=name[:80], size=fmt_size(size)), markup, m.id)
        m.stop_propagation()

    @app.on_callback_query(filters.regex(r"^uz:[A-Za-z0-9_-]{1,32}$"))
    async def unzip_cb(client: Client, q: CallbackQuery) -> None:
        user = await ctx.gate(q.from_user, q)
        if user is None:
            return
        sid = q.data.split(":", 1)[1]
        m = pending.get(sid)
        sess = ctx.sessions.get(sid)
        if m is None or sess is None or getattr(sess, "user_id", None) != user.id or access_lost(ctx, user):
            await q.answer(_("This menu expired. Send the file again."), show_alert=True)
            return
        pending.pop(sid, None)
        await q.answer(_("⏳ Unpacking…"))
        ctx.spawn(_unzip(user, m, q.message), "unzip")

    async def _unzip(user: Any, m: Message, card: Any) -> None:
        async with flow.pipe.user_job(user, m.chat.id, m.id) as job:  # refuses when the daily limit is used up
            if job is None:
                return
            work = ctx.cfg.downloads_dir / f"{job.id}-zip"
            ctx.working_dirs.add(work)
            try:
                work.mkdir(parents=True, exist_ok=True)
                async with flow.pipe.job_slot(user, job):
                    src = Path(
                        await ctx.client.download_media(
                            m, file_name=str(work / "in" / "archive") + Path(_doc_name(m)).suffix.lower()
                        )
                    )
                    cap = int(getattr(ctx.cfg, "download_hard_cap_mb", 0) or 0) * 1024 * 1024 or 4 * 1024**3
                    try:
                        files = await asyncio.to_thread(
                            archives.extract, src, work / "out", max_files=MAX_ARCHIVE_FILES, max_total_bytes=cap
                        )
                    except archives.ArchiveError as exc:
                        msg = {
                            "too_many": _("📦 Too many files in this archive (max 50)."),
                            "too_large": _("📦 Unpacked, this archive would be too big."),
                            "password": _("📦 This archive has a password. I can't open it."),
                            "unsafe": _("📦 This archive has unsafe paths, so I won't open it."),
                            "unsupported": _("📦 I can't open this kind of archive here."),
                        }.get(exc.code, _("📦 This archive looks damaged."))
                        await ctx.send(m.chat.id, msg, None, m.id)
                        return
                limit = user.plan.max_bytes or 2 * 1024**3
                sent = 0

                async def still_allowed() -> None:
                    if access_lost(ctx, user) or job.cancel.is_set():
                        raise UserFacingError("cancelled", "access ended or job cancelled")

                for f in files:
                    if access_lost(ctx, user) or job.cancel.is_set():
                        break
                    if f.stat().st_size > limit:
                        continue
                    try:
                        await with_flood_retry(
                            lambda f=f: ctx.client.send_document(m.chat.id, str(f), file_name=f.name),
                            before=still_allowed,
                        )
                        sent += 1
                    except BLOCKED_ERRORS:
                        return
                if sent:
                    await flow.pipe.consume(user, cached=False)
                await ctx.send(m.chat.id, _f("📦 Sent {n} of {total} file(s).", n=sent, total=len(files)), None, m.id)
            except BLOCKED_ERRORS + (UserFacingError,):
                return
            except Exception:  # noqa: BLE001
                log.warning("unzip failed", exc_info=True)
                await ctx.send_error(m.chat.id, "generic", reply_to=m.id)
            finally:
                shutil.rmtree(work, ignore_errors=True)
                ctx.working_dirs.discard(work)
                await ctx.delete(m.chat.id, getattr(card, "id", None))
