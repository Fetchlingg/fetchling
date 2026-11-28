"""Conversion menus and jobs through the established toolbox gates."""

from __future__ import annotations

import asyncio
import importlib.util
import shutil
import tempfile
import time
from pathlib import Path

from pyrogram import filters
from pyrogram.types import ReplyParameters

from .. import conversion as cv
from .. import media_tools as mt
from ..errors import UserFacingError
from . import keyboards as kb
from .i18n import _, _f
from .util import with_flood_retry

CALLBACK_RE = r"^cf:([A-Za-z0-9_-]{8}):(mp4|mkv|webm|mov|avi|webpa|gif|jpg1|png1|jpgs|pngs|mp3|m4a|aac|opus|ogg|flac|wav|alac|aiff|jpg|png|webp|avif|heic|bmp|tiff|ico|pdf|txt|md|html|rst|docx|odt|epub|rtf|xlsx|ods|csv|pptx|odp)$"


def label(target):
    if target in ("jpg1", "png1"):
        text = _f("{format} · first frame", format=target[:3].upper())
        return text
    if target in ("jpgs", "pngs"):
        text = _f("{format} · pages/frames ZIP", format=target[:3].upper())
        return text
    if target == "csv":
        return _("CSV · first sheet")
    if target in ("webpa", "gif"):
        return _("WebP · animated") if target == "webpa" else _("GIF")
    name = {"alac": "ALAC (M4A)"}.get(target, target.upper())
    return name


def format_menu(sid, fmt, *, office=False, pillow=True, pdfium=True, pandoc=True, has_audio=True):
    buttons = [
        kb.Btn(label(t), callback_data=f"cf:{sid}:{t}")
        for t in cv.targets(fmt, office=office, pillow=pillow, pdfium=pdfium, pandoc=pandoc, has_audio=has_audio)
    ]
    rows = []
    for button in buttons:
        if rows and len(rows[-1]) == 1 and len(rows[-1][0].text) <= 18 and len(button.text) <= 18:
            rows[-1].append(button)
        else:
            rows.append([button])
    return kb.Markup(rows + [[kb.Btn(_("« Back"), callback_data=f"uf:{sid}:back")], kb.close_row()])


class Conversions:
    def __init__(self, uploads):
        self.uploads, self.flow, self.ctx = uploads, uploads.flow, uploads.ctx
        self.groups = {}

    async def album_card(self, user, message):
        from .handlers_media import UploadSession

        key = (user.id, message.media_group_id)
        self.groups = {k: v for k, v in self.groups.items() if v > time.monotonic() - 60}
        if key in self.groups:
            return
        self.groups[key] = time.monotonic()
        if len(self.groups) > 256:
            self.groups.pop(next(iter(self.groups)))
        if not await self.uploads.allowed(user, message.chat.id, message.id):
            return
        group = await self.ctx.client.get_media_group(message.chat.id, message.id)
        media = tuple(mt.media_from_message(msg) for msg in group)
        if not 1 < len(media) <= 10 or any(m is None for m in media):
            raise UserFacingError("convert_type")
        if sum(m.size for m in media) > self.ctx.cfg.convert_max_input_mb * mt.MB:
            raise UserFacingError("convert_limit")
        sess = UploadSession(user.id, media[0], message.id, album=media)
        sid = self.ctx.sessions.put(sess)
        # show() validates magic, page count and aggregate pixels before offering PDF.
        await self.show(user, sid, sess, message.chat.id)

    async def receive(self, sess, root, job):
        cfg = self.ctx.cfg
        if not 0 < sess.media.size <= cfg.convert_max_input_mb * mt.MB:
            raise UserFacingError("convert_limit")
        source = root / "input.bin"

        def progress(current, total):
            if current > cfg.convert_max_input_mb * mt.MB or job.cancel.is_set():
                self.ctx.client.stop_transmission()

        got = await asyncio.wait_for(
            self.ctx.client.download_media(sess.media.file_id, file_name=str(source), progress=progress),
            cfg.media_download_timeout,
        )
        if not got or not source.is_file() or not 0 < source.stat().st_size <= cfg.convert_max_input_mb * mt.MB:
            raise UserFacingError("convert_limit")
        return source

    async def receive_album(self, sess, root, job):
        from .handlers_media import UploadSession

        paths = []
        for i, media in enumerate(sess.album):
            directory = root / str(i)
            directory.mkdir()
            path = await self.receive(UploadSession(sess.user_id, media, sess.message_id), directory, job)
            dest = root / f"image-{i}.bin"
            path.rename(dest)
            paths.append(dest)
            if sum(p.stat().st_size for p in paths) > self.ctx.cfg.convert_max_input_mb * mt.MB:
                raise UserFacingError("convert_limit")
        return paths

    async def inspect(self, source, sess, root):
        result = await cv.local(source, sess.media.name, root / "unused", "inspect", self.ctx.cfg)
        fmt = result["format"]
        info = {}
        if fmt == "media":
            info = await mt.probe(self.ctx.downloader._ffprobe, source)
            # Only the container families exercised by the real Linux test matrix are offered.
            if not set(info.get("container", "").split(",")).intersection(
                {"mov", "matroska", "webm", "avi", "mp3", "ogg", "flac", "wav", "aac", "aiff"}
            ):
                raise UserFacingError("convert_type")
            mt.check_limits(
                source.stat().st_size,
                info["duration"],
                self.ctx.cfg.convert_max_input_mb * mt.MB,
                self.ctx.cfg.media_max_duration,
            )
            fmt = "video" if info.get("video") else "audio" if info.get("audio") else ""
        return fmt, info

    async def show(self, user, sid, sess, chat_id, *, edit_id=None):
        async with self.flow.features.job(user, chat_id, sess.message_id) as work:
            if not work:
                return
            job, status = work
            with tempfile.TemporaryDirectory(prefix="convert-menu-", dir=self.ctx.cfg.downloads_dir) as temp:
                root = Path(temp)
                async with mt.FFMPEG_SLOT:
                    self.flow.features.check(job, user)
                    if sess.album:
                        sources = await self.receive_album(sess, root, job)
                        await cv.album(sources, root / "unused", "inspect", self.ctx.cfg)
                        fmt, info = "album", {}
                    else:
                        source = await self.receive(sess, root, job)
                        fmt, info = await self.inspect(source, sess, root)
                self.flow.features.check(job, user)
                office = fmt in cv.OFFICE and await cv.office_available(self.ctx.cfg)
                sess.detected = fmt
                markup = format_menu(
                    sid,
                    fmt,
                    office=office,
                    pillow=importlib.util.find_spec("PIL") is not None,
                    pdfium=importlib.util.find_spec("pypdfium2") is not None,
                    pandoc=shutil.which("pandoc") is not None,
                    has_audio=bool(info.get("audio")),
                )
                text = _("Choose a format.\nQuality and layout may change. Image metadata is removed.")
                if fmt == "video":
                    text += "\n" + _("GIF/WebP animations use up to 8 seconds; still images use the first frame.")
                if fmt in cv.OFFICE and not office:
                    text += "\n" + _("Some document formats are unavailable right now. Try again later.")
                if fmt in ("video", "pdf"):
                    text += "\n" + _f(
                        "Pages: up to {pages}. Frames: up to {frames}, every {seconds} seconds.",
                        pages=self.ctx.cfg.convert_max_pages,
                        frames=self.ctx.cfg.convert_max_frames,
                        seconds=self.ctx.cfg.convert_frame_seconds,
                    )
                if len(markup.inline_keyboard) == 2 and not (fmt in cv.OFFICE and not office):
                    raise UserFacingError("convert_unavailable")
                if not edit_id or not await self.ctx.edit(chat_id, edit_id, text, markup):
                    await self.ctx.send(chat_id, text, markup, sess.message_id)

    async def run(self, user, sess, chat_id, target):
        async with self.flow.features.job(user, chat_id, sess.message_id) as work:
            if not work:
                return
            job, status = work
            cfg = self.ctx.cfg
            with tempfile.TemporaryDirectory(prefix="convert-", dir=cfg.downloads_dir) as temp:
                root = Path(temp)
                self.ctx.working_dirs.add(root)
                try:
                    async with mt.FFMPEG_SLOT:
                        self.flow.features.check(job, user)
                        if sess.album:
                            sources = await self.receive_album(sess, root, job)
                            fmt, info = "album", {}
                        else:
                            source = await self.receive(sess, root, job)
                            fmt, info = await self.inspect(source, sess, root)
                        office = await cv.office_available(cfg)
                        if target not in cv.targets(fmt, office=office):
                            raise UserFacingError("convert_unavailable" if fmt in cv.OFFICE else "convert_type")
                        cap = min(user.plan.max_bytes, cfg.convert_max_output_mb * mt.MB)
                        output = root / ("converted." + cv.output_ext(target))
                        if fmt == "album":
                            await cv.album(sources, output, target, cfg)
                        elif fmt in ("audio", "video"):
                            await cv.media_transform(
                                self.ctx.downloader._ffmpeg, source, output, target, info, cap, cfg
                            )
                            if target not in ("jpg1", "png1", "jpgs", "pngs", "webpa"):
                                actual = await mt.probe(self.ctx.downloader._ffprobe, output)
                                expected = min(8, info["duration"]) if target == "gif" else info["duration"]
                                # AAC ADTS duration is an estimate; one-second tolerance at most.
                                if abs(actual["duration"] - expected) > (1 if target == "aac" else 0.3):
                                    raise UserFacingError("convert_limit")
                        elif office and target in cv.OFFICE.get(fmt, ()):
                            await cv.office_call(
                                cfg.converter_socket, source, output, fmt, target, cap=cap, timeout=cfg.convert_timeout
                            )
                        else:
                            await cv.local(source, sess.media.name, output, target, cfg)
                        if not output.is_file() or not 0 < output.stat().st_size <= cap:
                            raise UserFacingError("convert_limit")
                    self.flow.features.check(job, user)
                    await with_flood_retry(
                        lambda: self.ctx.client.send_document(
                            chat_id, str(output), reply_parameters=ReplyParameters(message_id=sess.message_id)
                        )
                    )
                    await self.uploads.pipe.consume(user, cached=False)
                finally:
                    self.ctx.working_dirs.discard(root)


def register(app, ctx, flow):
    from .handlers_media import UploadSession

    @app.on_callback_query(filters.regex(CALLBACK_RE))
    async def conversion_action(client, q):
        user = await ctx.gate(q.from_user, q)
        if user is None:
            return
        _, sid, target = q.data.split(":")
        sess = ctx.sessions.get(sid)
        if (
            not isinstance(sess, UploadSession)
            or sess.user_id != user.id
            or q.message is None
            or q.message.chat.id != user.id
        ):
            await q.answer(_("This file menu expired. Please upload the file again."), show_alert=True)
            return
        await q.answer()
        ctx.spawn(flow.uploads.conversions.run(user, sess, user.id, target), "convert-file")
