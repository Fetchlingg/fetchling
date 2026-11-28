"""Chapters and transcripts: private, bounded jobs using the existing quota/job/scheduler gates."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import tempfile
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from .. import chapters as ch
from .. import media_tools as mt
from .. import speech
from .. import transcripts as tr
from ..downloader import ProgressState
from ..errors import UserFacingError
from . import keyboards as kb
from . import texts
from .i18n import _, _f
from .pipeline import Req, access_lost
from .util import BLOCKED_ERRORS, chat_action, with_flood_retry


class Features:
    def __init__(self, flow):
        self.flow, self.ctx, self.pipe = flow, flow.ctx, flow.pipe
        self._transcripts = deque()  # at most eight cleaned documents retained for the .srt buttons

    async def info(self, sess):
        if sess.info is None:
            sess.info = await self.ctx.run_extraction(lambda: self.ctx.downloader.extract(sess.url), 90)
        return sess.info

    @asynccontextmanager
    async def job(self, user, chat_id, reply_to):
        ctx = self.ctx
        async with self.pipe.user_job(
            user,
            chat_id,
            reply_to,
            check=lambda: self.flow.uploads.allowed(user, chat_id, reply_to),
            cancel_task=True,
            show_access=True,
        ) as job:
            if job is None:
                yield None
                return
            status = None
            entered = False
            try:
                status = await ctx.send(chat_id, _("⏳ Working…"), kb.cancel_kb(job.id), reply_to)
                from pyrogram import enums

                async with (
                    self.pipe.job_slot(user, job, cancel_task=True),
                    chat_action(ctx.client, chat_id, enums.ChatAction.TYPING),
                ):
                    self.check(job, user)
                    entered = True
                    yield (job, getattr(status, "id", None))
            except asyncio.CancelledError:
                job.cancel.set()
                if not ctx.drain_finished:
                    await ctx.send_error(
                        chat_id, "cancelled", reply_to=reply_to, edit_msg_id=getattr(status, "id", None)
                    )
                    status = None
                raise
            except BLOCKED_ERRORS:
                pass
            except Exception as exc:
                await ctx.send_error(
                    chat_id, ctx.error_code(exc, "features"), reply_to=reply_to, edit_msg_id=getattr(status, "id", None)
                )
                status = None
            finally:
                await ctx.delete(chat_id, getattr(status, "id", None))
            if not entered:
                yield None

    def check(self, job, user):
        if job.cancel.is_set() or self.ctx.drain_finished or access_lost(self.ctx, user):
            raise asyncio.CancelledError

    async def callback(self, user, sid, sess, msg, action, args):
        try:
            if sess.user_id != user.id or not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
                return
            if action == "ch":
                await self.chapter_menu(user, sid, sess, msg, int(args[0]))
            elif action == "ct":
                from ..chapters import chapters

                info = await self.info(sess)
                index = int(args[0])
                items = chapters(info.raw, info.duration)
                if not 0 <= index < len(items):
                    raise UserFacingError("no_chapters")
                await self.ctx.send(
                    msg.chat.id,
                    texts.title_header(items[index].title),
                    kb.Markup(
                        [
                            [
                                kb.Btn(_("🎬 Video"), callback_data=f"cd:{sid}:{index}:v"),
                                kb.Btn(_("🎵 Audio"), callback_data=f"cd:{sid}:{index}:a"),
                            ],
                            kb.close_row(),
                        ]
                    ),
                    msg.id,
                )
            elif action == "cd":
                await self.chapter(user, sess, msg, int(args[0]), "audio" if args[1] == "a" else "video")
            elif action == "cs":
                await self.split(user, sess, msg)
            else:
                await self.transcript(user, sid, sess, msg, action, args)
        except (IndexError, ValueError):
            await self.ctx.send_error(msg.chat.id, "no_chapters", reply_to=msg.id)
        except UserFacingError as exc:
            await self.ctx.send_error(msg.chat.id, exc.code, reply_to=msg.id)

    async def deliver_transcript(self, user, sid, sess, chat_id, cues, *, srt=False):
        content = tr.srt(cues) if srt else tr.plain(cues)
        if not content.strip():
            raise UserFacingError("no_captions")
        # Keep only the current language. Session expiry/restart frees the cleaned text.
        self._transcripts = deque((key, value) for key, value in self._transcripts if key != sid)
        while len(self._transcripts) >= 8:
            _key, previous = self._transcripts.popleft()
            previous.transcript = None
        sess.transcript = {"cues": cues}
        self._transcripts.append((sid, sess))
        text_sid, card = self.flow.translations.remember(user, content, srt=srt, source=sess)
        from .translations import card_kb

        markup = card_kb(text_sid)
        if not srt:
            markup.inline_keyboard.append([kb.Btn(_("📄 Download .srt"), callback_data=f"tx:{sid}")])
        chunks = tr.messages(content)
        if access_lost(self.ctx, user):
            raise asyncio.CancelledError
        if srt or len(chunks) > 1:
            file = io.BytesIO(content.encode("utf-8"))
            file.name = "transcript.srt" if srt else "transcript.txt"
            sent = await with_flood_retry(lambda: self.ctx.client.send_document(chat_id, file, reply_markup=markup))
            card.message_id, card.document = sent.id, True
            await self.pipe.consume(user, cached=False)
        else:
            counted = False
            for i, chunk in enumerate(chunks):
                if access_lost(self.ctx, user):
                    raise asyncio.CancelledError
                # Explicit plain parse mode avoids HTML/tag expansion and guarantees the 4096-unit cap.
                from pyrogram import enums

                sent = await with_flood_retry(
                    lambda: self.ctx.client.send_message(
                        chat_id,
                        chunk,
                        parse_mode=enums.ParseMode.DISABLED,
                        reply_markup=markup if i == len(chunks) - 1 else None,
                    )
                )
                card.message_id = sent.id
                if not counted:
                    await self.pipe.consume(user, cached=False)
                    counted = True

    async def transcript(self, user, sid, sess, msg, action="tr", args=()):
        ctx = self.ctx
        if sess.user_id != user.id or not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        if action == "tx":
            if not sess.transcript or "cues" not in sess.transcript:
                raise UserFacingError("no_captions")
            async with self.job(user, msg.chat.id, msg.id) as work:
                if work:
                    await self.deliver_transcript(user, sid, sess, msg.chat.id, sess.transcript["cues"], srt=True)
            return
        info = await self.info(sess)
        if info.is_live:
            raise UserFacingError("live")
        available = tr.languages(info.raw)
        code = tr.choose_language(info.raw, user.lang)
        if action == "tr" and len(available) > 1:
            # Show the preferred language, original language, and manual languages before auto-translations.
            original = tr.choose_language(info.raw, info.raw.get("language") or "")
            choices = list(dict.fromkeys([code, original] + list(info.raw.get("subtitles") or {}) + list(available)))
            choices = [c for c in choices if c in available]
            rows = [[kb.Btn(c[:35], callback_data=f"tl:{sid}:{i}")] for i, c in enumerate(choices[:6])]
            # Stable language indices, no provider language strings in callback_data.
            if sess.transcript is None:
                sess.transcript = {}
            sess.transcript["languages"] = choices[:6]
            await ctx.send(msg.chat.id, _("📜 Choose a caption language:"), kb.Markup(rows + [kb.close_row()]), msg.id)
            return
        if action == "tl":
            choices = (sess.transcript or {}).get("languages", [])
            index = int(args[0])
            if not 0 <= index < len(choices):
                raise UserFacingError("no_captions")
            code = choices[index]
        if not code and getattr(ctx.cfg, "stt_api_key", "") and action != "ts":
            await self.speech_consent(sid, msg, uploaded=False)
            return
        async with self.job(user, msg.chat.id, msg.id) as work:
            if work is None:
                return
            job, status = work
            if code:
                entry = tr.caption_format(available.get(code, []))
                if not entry:
                    raise UserFacingError("no_captions")
                data = await ctx.wait_for_worker(asyncio.to_thread(tr.fetch, entry["url"], info.webpage_url), 45)
                cues = tr.parse(data, entry["ext"])
            else:
                if not speech.enabled(ctx.cfg):
                    raise UserFacingError("no_captions")
                cues = await self.speech_url(user, sess, info, job, status, msg.chat.id)
            self.check(job, user)
            if getattr(sess, "translate", False):
                await self.flow.translations.from_cues(user, msg, cues, job, source=sess)
            else:
                await self.deliver_transcript(user, sid, sess, msg.chat.id, cues, srt=(action == "tx"))

    async def speech_consent(self, sid, msg, *, uploaded):
        await self.ctx.send(
            msg.chat.id,
            _("📜 To transcribe this media, its audio will be sent to an external speech service."),
            kb.Markup(
                [
                    [
                        kb.Btn(
                            _("Send audio & transcribe"), callback_data=f"uf:{sid}:sttgo" if uploaded else f"ts:{sid}"
                        )
                    ],
                    kb.close_row(),
                ]
            ),
            msg.id,
        )

    async def stt_alert(self, kind):
        admins = sorted(self.ctx.cfg.admin_ids)
        if admins:
            await self.ctx.send(
                admins[0],
                _("📜 Cloud speech paused: daily/monthly audio budget reached (UTC).")
                if kind == "budget"
                else _(
                    "📜 Cloud speech paused: API circuit breaker opened. Check credentials, balance or service availability."
                ),
            )

    async def speech_file(self, user, source, job, status, chat_id):
        cfg, ctx = self.ctx.cfg, self.ctx
        if getattr(cfg, "stt_api_key", ""):
            from ..stt_guard import Guard

            self.check(job, user)
            async with mt.FFMPEG_SLOT:
                info = await mt.probe(ctx.downloader._ffprobe, source)
            if not info["audio"]:
                raise UserFacingError("media_no_audio")
            guard = Guard(ctx.db, cfg, alert=self.stt_alert)
            return await speech.cloud(
                source,
                info["duration"],
                cfg,
                guard,
                user.id,
                ctx.downloader._ffmpeg,
                ctx.downloader._ffprobe,
                lambda: self.check(job, user),
            )
        if not cfg.whisper_model:
            raise UserFacingError("transcript_unavailable")
        async with mt.FFMPEG_SLOT:
            self.check(job, user)
            info = await mt.probe(ctx.downloader._ffprobe, source)
            if not info["audio"]:
                raise UserFacingError("media_no_audio")
            if not 0 < info["duration"] <= cfg.whisper_max_duration:
                raise UserFacingError("transcript_duration")
            minutes = max(1, round(info["duration"] / 60))
            await ctx.edit(
                chat_id,
                status,
                _f(
                    "📜 Speech transcription takes about {minutes} minute(s), plus a model download on first use.",
                    minutes=minutes,
                ),
                kb.cancel_kb(job.id),
            )
            wav = source.parent / "speech.wav"
            await mt.process(
                [
                    *mt.NICE,
                    ctx.downloader._ffmpeg,
                    "-v",
                    "error",
                    "-nostdin",
                    "-y",
                    "-threads",
                    "1",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-format_whitelist",
                    mt.DEMUXERS,
                    "-i",
                    str(source),
                    "-map",
                    "0:a:0",
                    "-t",
                    str(cfg.whisper_max_duration + 1),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "pcm_s16le",
                    str(wav),
                ],
                cfg.media_timeout,
            )
            self.check(job, user)
            return await speech.transcribe(wav, cfg)

    async def speech_url(self, user, sess, info, job, status, chat_id):
        ctx, cfg = self.ctx, self.ctx.cfg
        if info.is_live or info.is_playlist or not info.duration or info.duration > speech.max_duration(cfg):
            raise UserFacingError("transcript_duration")
        root = Path(tempfile.mkdtemp(prefix="speech-", dir=cfg.downloads_dir))
        ctx.working_dirs.add(root)
        cleanup_here = True

        def cleanup():
            ctx.downloader.cleanup(root)
            ctx.working_dirs.discard(root)

        try:
            choice = dataclasses.replace(self.pipe.make_choice(user, kind="audio", audio_fmt="m4a"), sponsorblock=False)

            async def download():
                async with mt.FFMPEG_SLOT:
                    self.check(job, user)
                    return await ctx.downloader.download(
                        sess.url,
                        choice,
                        info=info,
                        max_bytes=min(user.plan.max_bytes, cfg.media_max_input_mb * mt.MB),
                        max_height=user.plan.max_height,
                        extra_opts=None,
                        progress=ProgressState(),
                        cancel=job.cancel,
                        job_dir=root,
                    )

            try:
                result = await ctx.wait_for_worker(download(), 600, abandon=job.cancel.set, cleanup=cleanup)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                cleanup_here = False
                raise
            if len(result.files) != 1:
                raise UserFacingError("media_size")
            return await self.speech_file(user, result.files[0], job, status, chat_id)
        finally:
            if cleanup_here:
                cleanup()

    async def uploaded_transcript(self, user, sid, sess, msg, *, confirmed=False):
        ctx, cfg = self.ctx, self.ctx.cfg
        if sess.user_id != user.id or not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        if getattr(cfg, "stt_api_key", "") and not confirmed:
            await self.speech_consent(sid, msg, uploaded=True)
            return
        if not speech.enabled(cfg):
            await ctx.send_error(msg.chat.id, "transcript_unavailable", reply_to=msg.id)
            return
        async with self.job(user, msg.chat.id, msg.id) as work:
            if work is None:
                return
            job, status = work
            self.flow.uploads.metadata_limits(sess.media)
            if sess.media.duration > speech.max_duration(cfg):
                raise UserFacingError("transcript_duration")
            with tempfile.TemporaryDirectory(prefix="speech-upload-", dir=cfg.downloads_dir) as temp:
                root = Path(temp)
                ctx.working_dirs.add(root)
                try:
                    source = root / "source.media"

                    def progress(current, total):
                        if current > cfg.media_max_input_mb * mt.MB or job.cancel.is_set():
                            ctx.client.stop_transmission()

                    got = await asyncio.wait_for(
                        ctx.client.download_media(sess.media.file_id, file_name=str(source), progress=progress),
                        cfg.media_download_timeout,
                    )
                    if not got or not source.is_file() or source.stat().st_size > cfg.media_max_input_mb * mt.MB:
                        raise UserFacingError("media_size")
                    cues = await self.speech_file(user, source, job, status, msg.chat.id)
                    self.check(job, user)
                    # A separate normal session owns the SRT result button.
                    from .pipeline import Session

                    result = Session(user.id, "", kind="audio")
                    result_sid = ctx.sessions.put(result)
                    if getattr(sess, "translate", False):
                        await self.flow.translations.from_cues(user, msg, cues, job)
                    else:
                        await self.deliver_transcript(user, result_sid, result, msg.chat.id, cues)
                finally:
                    ctx.working_dirs.discard(root)

    async def chapter_menu(self, user, sid, sess, msg, page=0):
        if not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        info = await self.info(sess)
        chapters = ch.chapters(info.raw, info.duration)
        if not chapters:
            await self.ctx.send_error(msg.chat.id, "no_chapters", reply_to=msg.id)
            return
        await self.ctx.send(msg.chat.id, texts.title_header(info.title), kb.chapters_kb(sid, chapters, page), msg.id)

    async def chapter(self, user, sess, msg, index, kind):
        if not await self.flow.uploads.allowed(user, msg.chat.id, msg.id):
            return
        info = await self.info(sess)
        chapters = ch.chapters(info.raw, info.duration)
        if not 0 <= index < len(chapters):
            raise UserFacingError("no_chapters")
        choice = self.pipe.make_choice(user, kind=kind, section=chapters[index].section)
        await self.pipe.request(Req(user, msg.chat.id, sess.url, choice, msg.id, info))

    async def split(self, user, sess, msg):
        ctx = self.ctx
        async with self.job(user, msg.chat.id, msg.id) as work:
            if work is None:
                return
            job, status = work
            info = await self.info(sess)
            chapters = ch.chapters(info.raw, info.duration)
            if not chapters:
                raise UserFacingError("no_chapters")
            if len(chapters) > ctx.cfg.chapters_max:
                raise UserFacingError("chapters_limit")
            if info.is_live:
                raise UserFacingError("live")
            temp = tempfile.mkdtemp(prefix="tracks-", dir=ctx.cfg.downloads_dir)
            root = Path(temp)
            ctx.working_dirs.add(root)
            # Downloader threads can outlive cancellation. Give cleanup to wait_for_worker on abandonment.
            cleanup_here = True

            def cleanup():
                ctx.downloader.cleanup(root)
                ctx.working_dirs.discard(root)

            try:
                self.check(job, user)
                choice = self.pipe.make_choice(user, kind="audio", audio_fmt="m4a")
                # Disable SponsorBlock so chapter times still refer to the original timeline.
                choice = dataclasses.replace(choice, sponsorblock=False)
                try:

                    async def download():
                        async with mt.FFMPEG_SLOT:
                            self.check(job, user)
                            return await ctx.downloader.download(
                                sess.url,
                                choice,
                                info=info,
                                max_bytes=min(user.plan.max_bytes, ctx.cfg.media_max_input_mb * mt.MB),
                                max_height=user.plan.max_height,
                                extra_opts=None,
                                progress=ProgressState(),
                                cancel=job.cancel,
                                job_dir=root,
                            )

                    result = await ctx.wait_for_worker(download(), 7200, abandon=job.cancel.set, cleanup=cleanup)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    cleanup_here = False
                    raise
                if len(result.files) != 1:
                    raise UserFacingError("media_size")
                counted = False
                for i, chapter in enumerate(chapters, 1):
                    if ctx.draining:
                        break
                    self.check(job, user)
                    await ctx.edit(
                        msg.chat.id, status, _f("🎵 Track {n}/{total}", n=i, total=len(chapters)), kb.cancel_kb(job.id)
                    )
                    output = root / f"track-{i:03}.mp3"
                    async with mt.FFMPEG_SLOT:
                        self.check(job, user)
                        await ch.cut_track(
                            ctx.downloader._ffmpeg,
                            ctx.downloader._ffprobe,
                            result.files[0],
                            output,
                            chapter,
                            ctx.cfg.media_timeout,
                            album=info.title,
                            artist=info.uploader or "",
                            number=i,
                            total=len(chapters),
                            cover=result.thumb,
                            cap=user.plan.max_bytes,
                        )
                    self.check(job, user)
                    send = ctx.client.send_document if choice.as_document else ctx.client.send_audio
                    kwargs = (
                        {}
                        if choice.as_document
                        else {
                            "title": chapter.title,
                            "performer": info.uploader,
                            "thumb": str(result.thumb) if result.thumb else None,
                        }
                    )
                    await with_flood_retry(lambda: send(msg.chat.id, str(output), **kwargs))
                    if not counted:
                        await self.pipe.consume(user, cached=False)
                        counted = True
                    output.unlink(missing_ok=True)
            finally:
                if cleanup_here:
                    cleanup()
