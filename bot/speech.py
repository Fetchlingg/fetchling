"""Opt-in speech recognition: no import or model download when disabled."""

from __future__ import annotations

import asyncio
import json
import os
import sys

from . import media_tools as mt
from . import stt_api
from .errors import UserFacingError
from .stt_guard import BreakerOpen, Guard
from .transcripts import Cue

SPEECH_SLOT = asyncio.Semaphore(1)


def enabled(cfg):
    return bool(getattr(cfg, "stt_api_key", "") or getattr(cfg, "whisper_model", ""))


def max_duration(cfg):
    return cfg.stt_max_seconds if getattr(cfg, "stt_api_key", "") else cfg.whisper_max_duration


async def cloud(source, duration, cfg, guard: Guard, uid, ffmpeg, ffprobe, check):
    """One billable attempt; cancellation retains its lease until the HTTP thread really exits."""
    if not stt_api.configured(cfg):
        raise UserFacingError("stt_unavailable")
    rid = await guard.reserve(uid, duration)
    not_uploaded = False
    try:
        if (await guard.snapshot())[2]:
            check()
            return await local_fallback(source, duration, cfg, ffmpeg)
        output = source.parent / "speech.mp3"
        async with mt.FFMPEG_SLOT:
            check()
            await mt.process(
                [
                    *mt.NICE,
                    ffmpeg,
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
                    str(cfg.stt_max_seconds + 1),
                    "-vn",
                    "-map_metadata",
                    "-1",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "32k",
                    "-threads",
                    "1",
                    "-fs",
                    str(stt_api.MAX_UPLOAD - 4096),
                    str(output),
                ],
                cfg.media_timeout,
            )
        # Refuse a size-limited/truncated conversion instead of silently transcribing a prefix.
        if not output.is_file() or not 0 < output.stat().st_size < stt_api.MAX_UPLOAD - 4096:
            raise UserFacingError("media_size")
        encoded = await mt.probe(ffprobe, output)
        if not encoded["audio"] or not abs(encoded["duration"] - duration) <= 1:
            raise UserFacingError("media_failed")
        try:
            body, content_type = stt_api.request_body(cfg, output)
        except stt_api.APIError:
            raise UserFacingError("media_size") from None
        check()
        await guard.uploading(rid)
        task = asyncio.create_task(asyncio.to_thread(stt_api.upload, cfg, body, content_type))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # A Python thread cannot be cancelled. Keep accounting/concurrency until it finishes.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                error = task.exception()
                not_uploaded = isinstance(error, stt_api.APIError) and not error.uploaded
                await guard.result(error.status if isinstance(error, stt_api.APIError) else None)
            raise
        except stt_api.APIError as exc:
            not_uploaded = not exc.uploaded
            await guard.result(exc.status)
            if not cfg.whisper_model:
                raise UserFacingError("stt_unavailable") from None
            check()
            return await local_fallback(source, duration, cfg, ffmpeg)
        await guard.result()
        return [Cue(0, duration, result["text"])]
    except BreakerOpen:
        if cfg.whisper_model:
            check()
            return await local_fallback(source, duration, cfg, ffmpeg)
        raise
    finally:
        await asyncio.shield(guard.settle(rid, not_uploaded=not_uploaded))
        await asyncio.shield(guard.budget_alert())


async def local_fallback(source, duration, cfg, ffmpeg):
    if not 0 < duration <= cfg.whisper_max_duration:
        raise UserFacingError("transcript_duration")
    async with mt.FFMPEG_SLOT:
        wav = source.parent / "speech.wav"
        await mt.process(
            [
                *mt.NICE,
                ffmpeg,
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
        return await transcribe(wav, cfg)


async def transcribe(source, cfg):
    if not cfg.whisper_model:
        raise UserFacingError("transcript_unavailable")
    if cfg.whisper_model not in ("tiny", "base", "tiny.en", "base.en"):
        raise UserFacingError("transcript_unavailable")
    # A one-shot child unloads immediately after the job (idle retention = zero seconds).
    async with SPEECH_SLOT:
        try:
            raw = await mt.process(
                (["nice", "-n", "15"] if os.name != "nt" else [])
                + [
                    sys.executable,
                    "-m",
                    "bot.whisper_worker",
                    str(source),
                    cfg.whisper_model,
                    str(cfg.data_dir / "whisper-models"),
                ],
                cfg.whisper_timeout,
                capture=True,
            )
            result = json.loads(raw)
            if not isinstance(result, list):
                raise ValueError("unavailable")
            return [Cue(float(s["start"]), float(s["end"]), s["text"]) for s in result]
        except (ValueError, KeyError, TypeError, UserFacingError):
            raise UserFacingError("transcript_unavailable") from None
