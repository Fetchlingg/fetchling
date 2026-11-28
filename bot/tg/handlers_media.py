"""Private uploaded-media menus; jobs reuse Pipeline quota and UserJobs cancellation."""

from __future__ import annotations

import asyncio
import io
import re
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from pyrogram import filters
from pyrogram.types import ReplyParameters

from .. import media_tools as mt
from .. import speech, spotify
from ..errors import UserFacingError
from ..music_http import allowed
from ..netguard import guard_url
from . import keyboards as kb
from . import texts
from .i18n import _, _f
from .pipeline import Req, Session, access_lost, spotify_meta
from .util import BLOCKED_ERRORS, esc, fmt_duration, fmt_size, parse_cut, trim, with_flood_retry

CALLBACK_RE = r"^uf:([A-Za-z0-9_-]{8}):(sttgo|transcript|identify|extract|compress|c720|c480|fit10|fit25|fit50|trim|gif|gif8|gifrange|convert|mp4|webm|mp3|m4a|ogg|wav|voice|back)$"


@dataclass
class UploadSession:
    user_id: int
    media: mt.Media
    message_id: int
    detected: str = ""
    album: tuple = ()


def menu(sid: str, kind: str, page: str = "", *, stt=False):
    if page == "compress":
        actions = [
            ("c720", _("Smaller (720p)")),
            ("c480", _("Much smaller (480p)")),
            ("fit10", _("Under 10 MB")),
            ("fit25", _("Under 25 MB")),
            ("fit50", _("Under 50 MB")),
        ]
    elif page == "convert":
        fmts = (
            ("mp4", "webm") if kind in ("video", "video_note", "animation") else ("mp3", "m4a", "ogg", "wav", "voice")
        )
        actions = [
            (f, _("Voice message") if f == "voice" else ("OGG (Opus)" if f == "ogg" else f.upper())) for f in fmts
        ]
    elif page == "gif":
        actions = [("gif8", _("First 8 seconds")), ("gifrange", _("Choose range (up to 15 s)"))]
    else:
        labels = {
            "identify": _("🎧 Identify song"),
            "extract": _("🎵 Extract audio"),
            "compress": _("📦 Compress"),
            "trim": _("✂️ Clip"),
            "gif": _("🎞 To GIF"),
            "convert": _("🔄 Convert"),
        }
        operations = mt.operations(kind)
        actions = [
            (op, labels[op]) for op in ("convert", "compress", "trim", "extract", "gif", "identify") if op in operations
        ]
    buttons = [kb.Btn(label, callback_data=f"uf:{sid}:{op}") for op, label in actions]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    if page:
        rows.append([kb.Btn(_("« Back"), callback_data=f"uf:{sid}:back")])
    elif stt and kind in ("audio", "voice", "video", "video_note"):
        rows.append([kb.Btn(_("📜 Transcript"), callback_data=f"uf:{sid}:transcript")])
    if not page:
        rows.append([kb.Btn(_("« Back"), callback_data="ui:home")])
    rows.append(kb.close_row())
    return kb.Markup(rows)


def header(media: mt.Media) -> str:
    duration = f" · {fmt_duration(media.duration)}" if media.kind != "file" and media.duration else ""
    return f"<b>{esc(trim(media.name, 80))}</b> · {fmt_size(media.size)}{duration}\n" + _(
        "What would you like to do?\nEach finished result counts as one download."
    )


def safe_track_url(url: str) -> str:
    return url if allowed(url, {"www.shazam.com", "shazam.com", "music.apple.com"}) else ""


def cover_bytes(url: str) -> bytes | None:
    if not allowed(url, {f"is{i}-ssl.mzstatic.com" for i in range(1, 6)}):
        return None
    guard_url(url)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    with urllib.request.build_opener(NoRedirect).open(url, timeout=4) as response:
        if response.headers.get_content_type() not in ("image/jpeg", "image/png"):
            return None
        data = response.read(500_001)
        return data if 0 < len(data) <= 500_000 else None


class UploadFlow:
    def __init__(self, flow):
        self.flow, self.ctx, self.pipe = flow, flow.ctx, flow.pipe
        from .conversions import Conversions

        self.conversions = Conversions(self)

    async def allowed(self, user, chat_id, reply_to=None) -> bool:
        if chat_id != user.id:
            return False
        if access_lost(self.ctx, user):
            await self.ctx.send(chat_id, texts.no_access(), None, reply_to)
            return False
        if self.ctx.draining:
            await self.ctx.send_error(chat_id, "restarting", reply_to=reply_to)
            return False
        return True

    def metadata_limits(self, media):
        cfg = self.ctx.cfg
        limit = cfg.convert_max_input_mb if media.kind == "file" else cfg.media_max_input_mb
        if media.size <= 0 or media.size > limit * mt.MB:
            raise UserFacingError("media_size")
        if media.duration > cfg.media_max_duration:
            raise UserFacingError("media_duration")

    async def received(self, user, message):
        media = mt.media_from_message(message)
        if media is None or not await self.allowed(user, message.chat.id, message.id):
            return
        try:
            self.metadata_limits(media)
        except UserFacingError as exc:
            await self.ctx.send_error(message.chat.id, exc.code, reply_to=message.id)
            return
        from ..conversion import IMAGES, extension

        if getattr(message, "media_group_id", None) and extension(media.name) in IMAGES:
            try:
                await self.conversions.album_card(user, message)
            except Exception as exc:
                await self.ctx.send_error(message.chat.id, self.ctx.error_code(exc, "image album"), reply_to=message.id)
            return
        sid = self.ctx.sessions.put(UploadSession(user.id, media, message.id))
        await self.ctx.send(
            message.chat.id, header(media), menu(sid, media.kind, stt=speech.enabled(self.ctx.cfg)), message.id
        )

    async def identify_delivered(self, user, sess, message):
        if sess.user_id != user.id or message.chat.id != user.id:
            return
        media = mt.media_from_message(message)
        if media is None:
            await self.ctx.send_error(message.chat.id, "media_failed", reply_to=message.id)
            return
        # Use the actual Telegram file_id, never refetch the source URL or guess a local path.
        await self.run(user, UploadSession(user.id, media, message.id), message.chat.id, "identify")

    async def ask_range(self, user, sid, sess, message, op):
        if not await self.allowed(user, message.chat.id, message.id):
            return
        pending = self.ctx.set_cut_wait(user.id, f"upload:{sid}", op, 0)
        prompt = None
        try:
            prompt = await self.ctx.send(
                message.chat.id,
                _(texts.CUT_ASK),
                kb.Markup([[kb.Btn(_("« Back"), callback_data=f"uf:{sid}:back")]]),
                message.id,
            )
        finally:
            self.ctx.bind_cut_prompt(user.id, pending, getattr(prompt, "id", None))

    async def cut_reply(self, user, chat_id, cut, text, reply_to):
        if self.ctx.get_cut_wait(user.id) != cut:
            return
        if not await self.allowed(user, chat_id, reply_to):
            return
        sid = cut[0].partition(":")[2]
        sess = self.ctx.sessions.get(sid)
        if not isinstance(sess, UploadSession) or sess.user_id != user.id:
            self.ctx.clear_cut_wait(user.id)
            await self.ctx.send(chat_id, _("This file menu expired. Please upload the file again."), None, reply_to)
            return
        rng = re.sub(r"\s*(?:–|—|to)\s*", "-", text.strip(), flags=re.I)
        try:
            # Exactly the same parser/3-hour ceiling as URL Clip; dummy URL is never fetched.
            _url, section = parse_cut(f"https://telegram.org/ {rng}")
            start, end = map(float, section.split("-"))
            if cut[1] == "gif" and end - start > 15:
                raise ValueError("GIF range")
        except ValueError:
            await self.ctx.send_error(chat_id, "media_range", reply_to=reply_to)
            return
        self.ctx.clear_cut_wait(user.id)
        await self.run(user, sess, chat_id, cut[1], (start, end))

    async def run(self, user, sess, chat_id, op, window=None):
        if sess.user_id != user.id or op not in mt.OPS:
            return
        async with self.pipe.user_job(
            user,
            chat_id,
            sess.message_id,
            check=lambda: self.allowed(user, chat_id, sess.message_id),
            cancel_task=True,
        ) as job:
            if job is None:
                return
            status_id = None
            try:
                self.metadata_limits(sess.media)
                if op == "identify" and not self.ctx.cfg.recognition_enabled:
                    raise UserFacingError("recognition_unavailable")
                status = await self.ctx.send(
                    chat_id, _("⏳ Working on your file…"), kb.cancel_kb(job.id), sess.message_id
                )
                status_id = getattr(status, "id", None)
                # Scheduler makes toolbox work visible in the same global job queue as downloads.
                async with self.pipe.job_slot(user, job):
                    async with asyncio.timeout(self.ctx.cfg.media_download_timeout + self.ctx.cfg.media_timeout):
                        await self._work(user, sess, chat_id, op, window, job, status_id)
            except asyncio.CancelledError:
                await self.ctx.send_error(chat_id, "cancelled", edit_msg_id=status_id)
                raise
            except BLOCKED_ERRORS:
                return
            except Exception as exc:
                code = self.ctx.error_code(exc, "uploaded media")
                await self.ctx.send_error(chat_id, code, reply_to=sess.message_id, edit_msg_id=status_id)
            else:
                await self.ctx.delete(chat_id, status_id)
            finally:
                job.on_cancel = None

    async def _work(self, user, sess, chat_id, op, window, job, status_id):
        ctx, media = self.ctx, sess.media
        with tempfile.TemporaryDirectory(prefix="upload-", dir=ctx.cfg.downloads_dir) as temp:
            root = Path(temp)
            ctx.working_dirs.add(root)
            try:
                source = root / "source.media"
                await ctx.edit(chat_id, status_id, _("📥 Receiving your file…"), kb.cancel_kb(job.id))

                def progress(current, total):
                    if current > ctx.cfg.media_max_input_mb * mt.MB or job.cancel.is_set():
                        ctx.client.stop_transmission()

                if access_lost(ctx, user):
                    raise asyncio.CancelledError
                got = await asyncio.wait_for(
                    ctx.client.download_media(media.file_id, file_name=str(source), progress=progress),
                    ctx.cfg.media_download_timeout,
                )
                if not got or not source.is_file():
                    raise UserFacingError("media_failed")
                # Don't trust the extension, MIME type, Telegram duration or sender-supplied tags.
                if source.stat().st_size > ctx.cfg.media_max_input_mb * mt.MB:
                    raise UserFacingError("media_size")
                await ctx.edit(chat_id, status_id, _("⏳ Waiting for the file toolbox…"), kb.cancel_kb(job.id))
                async with mt.FFMPEG_SLOT:
                    if job.cancel.is_set() or ctx.drain_finished or access_lost(ctx, user):
                        raise asyncio.CancelledError
                    await ctx.edit(chat_id, status_id, _("⏳ Working on your file…"), kb.cancel_kb(job.id))
                    async with asyncio.timeout(ctx.cfg.media_timeout):
                        info = await mt.probe(ctx.downloader._ffprobe, source)
                        mt.check_limits(
                            source.stat().st_size,
                            info["duration"],
                            ctx.cfg.media_max_input_mb * mt.MB,
                            ctx.cfg.media_max_duration,
                        )
                        if not info["audio"] and not info["video"]:
                            raise UserFacingError("media_failed")
                        ext, kind = mt.output_type(op, info)
                        output = root / ("result." + ext)
                        cap = min(
                            user.plan.max_bytes,
                            ctx.cfg.media_max_output_mb * mt.MB,
                            ctx.cfg.media_gif_max_mb * mt.MB if op == "gif" else 2000 * mt.MB,
                        )
                        if op == "identify":
                            cap = 2 * mt.MB
                        await mt.transform(
                            ctx.downloader._ffmpeg, source, output, op, info, cap, ctx.cfg.media_timeout, window
                        )
                        if op == "identify":
                            result = await mt.recognize(output, ctx.cfg.recognition_timeout)
                        else:
                            # An ffmpeg -fs stop must never silently deliver a truncated conversion.
                            actual = await mt.probe(ctx.downloader._ffprobe, output)
                            expected = (
                                (window[1] - window[0])
                                if window
                                else (min(8, info["duration"]) if op == "gif" else info["duration"])
                            )
                            if abs(actual["duration"] - expected) > 0.25:
                                raise UserFacingError("media_size")
                            result = None
                if job.cancel.is_set() or ctx.drain_finished:
                    raise asyncio.CancelledError
                if access_lost(ctx, user):
                    raise UserFacingError("cancelled", "access ended")
                if op == "identify":
                    if result:
                        await self.result_card(user, chat_id, sess.message_id, result)
                        await self.pipe.consume(user, cached=False)
                    else:
                        await ctx.send(
                            chat_id,
                            _("🎧 I couldn't identify this song. Try a longer, cleaner clip with less talking."),
                            None,
                            sess.message_id,
                        )
                    return
                # Exact output and target caps were checked by transform; never split an oversized toolbox file.
                await ctx.edit(chat_id, status_id, _("📤 Sending your file…"), kb.cancel_kb(job.id))
                send = {
                    "audio": ctx.client.send_audio,
                    "video": ctx.client.send_video,
                    "animation": ctx.client.send_animation,
                    "voice": ctx.client.send_voice,
                }[kind]
                kwargs = {"reply_parameters": ReplyParameters(message_id=sess.message_id)}
                if ext in ("wav", "ogg", "webm") and kind != "voice":
                    send = ctx.client.send_document
                elif kind == "audio":
                    kwargs.update(
                        title=(media.title or info["title"] or media.name)[:100],
                        performer=(media.artist or info["artist"])[:100] or None,
                    )
                elif kind == "video" and ext == "mp4":
                    kwargs["supports_streaming"] = True
                if access_lost(ctx, user):
                    raise asyncio.CancelledError
                await with_flood_retry(lambda: send(chat_id, str(output), **kwargs))
                await self.pipe.consume(user, cached=False)
            finally:
                ctx.working_dirs.discard(root)

    async def result_card(self, user, chat_id, reply_to, result):
        meta = {k: result.get(k) for k in ("title", "artist", "album")}
        track = spotify.Track(meta["title"], [meta["artist"]], album=meta["album"], id=result.get("id"), src="shazam")
        sid = self.ctx.sessions.put(Session(user.id, "", extra=track, music=meta, kind="audio"))
        rows = [
            [
                kb.Btn(_("🎵 Download song"), callback_data=f"sd:{sid}"),
                kb.Btn(_("📝 Lyrics"), callback_data=f"ly:{sid}"),
            ]
        ]
        url = safe_track_url(result.get("url", ""))
        if url:
            rows.append([kb.Btn(_("🔗 Track page"), url=url)])
        markup = kb.Markup(rows)
        caption = f"🎧 <b>{esc(meta['title'])} - {esc(meta['artist'])}</b>"
        if meta["album"]:
            caption += "\n" + esc(meta["album"])
        art = None
        try:
            art = await self.ctx.wait_for_worker(asyncio.to_thread(cover_bytes, result.get("cover", "")), 5)
        except Exception:
            pass
        if art:
            file = io.BytesIO(art)
            file.name = "cover.jpg"
            try:
                await with_flood_retry(
                    lambda: self.ctx.client.send_photo(
                        chat_id,
                        file,
                        caption=caption,
                        reply_markup=markup,
                        reply_parameters=ReplyParameters(message_id=reply_to),
                    )
                )
                return
            except BLOCKED_ERRORS:
                raise
            except Exception:
                pass
        await self.ctx.send(chat_id, caption, markup, reply_to)

    async def download_song(self, user, sess, message):
        if (
            sess.user_id != user.id
            or not isinstance(sess.extra, spotify.Track)
            or not await self.allowed(user, message.chat.id, message.id)
        ):
            return
        # Match using WP1, then the exact same tagged/cache-aware Pipeline request as a music link.
        async with self.pipe.user_job(user, message.chat.id, message.id, cancel_task=True) as job:
            if job is None:
                return
            status_id = None
            try:
                status = await self.ctx.send(
                    message.chat.id,
                    _f("🔎 Finding <b>{track}</b>…", track=esc(sess.extra.label)),
                    kb.cancel_kb(job.id),
                    message.id,
                )
                status_id = getattr(status, "id", None)
                if access_lost(self.ctx, user):
                    return
                url = await self.pipe.spotify_match(sess.extra)
            except Exception as exc:
                await self.ctx.send_error(
                    message.chat.id, self.ctx.error_code(exc, "recognized song"), reply_to=message.id
                )
                return
            finally:
                await self.ctx.delete(message.chat.id, status_id)
        if not url:
            await self.ctx.send_error(message.chat.id, "not_found", reply_to=message.id)
            return
        await self.pipe.request(
            Req(
                user,
                message.chat.id,
                url,
                self.pipe.spotify_choice(user, sess.extra),
                message.id,
                meta=spotify_meta(sess.extra),
            )
        )


def register_media_handlers(app, ctx, flow):
    uploads = flow.uploads

    @app.on_message(
        filters.private
        & (
            filters.voice
            | filters.video_note
            | filters.audio
            | filters.video
            | filters.animation
            | filters.document
            | filters.photo
        )
    )
    async def uploaded(client, message):
        if mt.media_from_message(message) is None and not (
            getattr(message, "document", None) and (message.document.file_name or "").lower().endswith((".txt", ".srt"))
        ):
            return
        user = await ctx.gate(message.from_user)
        if user is not None:

            async def dispatch():
                if not await flow.nav.media(user, message):
                    await uploads.received(user, message)

            ctx.spawn(dispatch(), "upload-menu")

    @app.on_callback_query(filters.regex(CALLBACK_RE))
    async def upload_action(client, query):
        user = await ctx.gate(query.from_user, query)
        if user is None:
            return
        _prefix, sid, op = query.data.split(":")
        sess = ctx.sessions.get(sid)
        message = query.message
        if (
            not isinstance(sess, UploadSession)
            or sess.user_id != user.id
            or message is None
            or message.chat.id != user.id
        ):
            await query.answer(_("This file menu expired. Please upload the file again."), show_alert=True)
            return
        await query.answer()
        if not await uploads.allowed(user, message.chat.id, message.id):
            return
        if op == "convert":
            ctx.spawn(uploads.conversions.show(user, sid, sess, message.chat.id, edit_id=message.id), "convert-menu")
        elif op in ("compress", "back") or op == "gif":
            ctx.clear_cut_wait(user.id)
            await ctx.edit(
                message.chat.id,
                message.id,
                header(sess.media),
                menu(sid, sess.media.kind, "" if op == "back" else op, stt=speech.enabled(ctx.cfg)),
            )
        elif op in ("transcript", "sttgo"):
            ctx.spawn(
                flow.features.uploaded_transcript(user, sid, sess, message, confirmed=(op == "sttgo")),
                "upload-transcript",
            )
        elif op in ("trim", "gifrange"):
            await uploads.ask_range(user, sid, sess, message, "gif" if op == "gifrange" else "trim")
        else:
            ctx.spawn(uploads.run(user, sess, message.chat.id, "gif" if op == "gif8" else op), "upload-tool")

    from .conversions import register

    register(app, ctx, flow)
