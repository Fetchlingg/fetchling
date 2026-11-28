"""Bounded local-file toolbox. No Telegram or optional packages imported here."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .errors import UserFacingError

# Shared by every toolbox/recognition job in this process, including different users.
FFMPEG_SLOT = asyncio.Semaphore(1)
RECOGNITION_SLOT = asyncio.Semaphore(1)
# Lower CPU priority for helper processes (Windows has no `nice`).
NICE: list[str] = ["nice", "-n", "15"] if os.name != "nt" else []
MB = 1024 * 1024
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac", ".wma", ".aiff", ".aif", ".amr", ".mka", ".oga"}
VIDEO_EXTS = {
    ".mp4",
    ".mkv",
    ".mov",
    ".webm",
    ".avi",
    ".m4v",
    ".mpeg",
    ".mpg",
    ".gif",
    ".flv",
    ".ts",
    ".m2ts",
    ".3gp",
    ".wmv",
}
# Reject playlist/concat/network demuxers *before* they can open referenced local files.
DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,ogg,wav,flac,aac,avi,mpeg,mpegvideo,mpegts,gif,aiff,asf,flv,amr"
OPS = frozenset(
    {
        "extract",
        "c720",
        "c480",
        "fit10",
        "fit25",
        "fit50",
        "trim",
        "gif",
        "mp4",
        "webm",
        "mp3",
        "m4a",
        "ogg",
        "wav",
        "voice",
        "identify",
    }
)


@dataclass
class Media:
    file_id: str
    kind: str
    name: str
    size: int = 0
    duration: float = 0
    title: str = ""
    artist: str = ""


def media_from_message(message) -> Media | None:
    for kind in ("voice", "video_note", "audio", "video", "animation", "document", "photo"):
        obj = getattr(message, kind, None)
        if obj is None or not getattr(obj, "file_id", None):
            continue
        name = getattr(obj, "file_name", "") or kind
        if kind == "photo":
            return Media(obj.file_id, "file", "photo.jpg", int(getattr(obj, "file_size", 0) or 0))
        if kind == "document":
            ext = Path(name).suffix.lower()
            mime = (getattr(obj, "mime_type", "") or "").lower()
            # Unknown/application documents must have a recognized media extension.
            from .conversion import EXTENSIONS, extension

            if ext not in AUDIO_EXTS | VIDEO_EXTS and not mime.startswith(("audio/", "video/")):
                if extension(name) not in EXTENSIONS and not mime.startswith("image/"):
                    return None
                kind = "file"
            else:
                kind = "audio" if ext in AUDIO_EXTS or mime.startswith("audio/") else "video"
        return Media(
            obj.file_id,
            kind,
            Path(name.replace("\\", "/")).name[:100],
            int(getattr(obj, "file_size", 0) or 0),
            float(getattr(obj, "duration", 0) or 0),
            getattr(obj, "title", "") or "",
            getattr(obj, "performer", "") or "",
        )
    return None


def operations(kind: str) -> tuple[str, ...]:
    if kind == "file":
        return ("convert",)
    if kind == "animation":
        return ("compress", "trim", "gif", "convert")
    if kind in ("video", "video_note"):
        return ("identify", "extract", "compress", "trim", "gif", "convert")
    return ("identify", "trim", "convert")


def check_limits(size: int, duration: float, max_bytes: int, max_duration: float) -> None:
    if size <= 0 or size > max_bytes:
        raise UserFacingError("media_size")
    if not math.isfinite(duration) or duration <= 0 or duration > max_duration:
        raise UserFacingError("media_duration")


async def process(argv: list[str], timeout: float, *, capture: bool = False) -> bytes:
    """Bound both output streams while running; kill and reap on failure/cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )

    async def read(stream, keep):
        data, size = bytearray(), 0
        while chunk := await stream.read(65536):
            size += len(chunk)
            if size > 1_000_000:
                raise UserFacingError("media_failed")
            if keep:
                data.extend(chunk)
        return bytes(data)

    readers = [asyncio.create_task(read(proc.stdout, capture)), asyncio.create_task(read(proc.stderr, False))]
    try:
        result = await asyncio.wait_for(asyncio.gather(*readers, proc.wait()), timeout)
        if proc.returncode:
            raise UserFacingError("media_failed")
        return result[0]
    finally:
        if proc.returncode is None:
            proc.kill()
        for task in readers:
            task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        # Drain pipes after killing: wait() alone can deadlock on a full pipe buffer.
        await proc.communicate()


async def probe(ffprobe: str, source: Path) -> dict:
    raw = await process(
        [
            ffprobe,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            DEMUXERS,
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(source),
        ],
        20,
        capture=True,
    )
    try:
        data = json.loads(raw)
        streams = data.get("streams", [])
        # Includes attached artwork: compressed byte/duration caps do not bound decoded frames.
        for stream in streams:
            if stream.get("codec_type") == "video":
                width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
                if width > 8192 or height > 8192 or width * height > 33_554_432:
                    raise UserFacingError("media_size")
        audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
        video = next(
            (s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
            {},
        )
        tags = {k.lower(): v for k, v in data.get("format", {}).get("tags", {}).items()}
        cover = next(
            (
                s
                for s in streams
                if s.get("disposition", {}).get("attached_pic") and s.get("codec_name") in ("mjpeg", "png")
            ),
            {},
        )
        return {
            "duration": float(
                data.get("format", {}).get("duration") or video.get("duration") or audio.get("duration") or 0
            ),
            "container": data.get("format", {}).get("format_name", ""),
            "audio": audio.get("codec_name"),
            "video": video.get("codec_name"),
            "title": tags.get("title", ""),
            "artist": tags.get("artist", ""),
            "cover": bool(cover),
            "cover_index": cover.get("index"),
        }
    except (ValueError, TypeError, AttributeError):
        raise UserFacingError("media_failed") from None


def output_type(op: str, info: dict) -> tuple[str, str]:
    if op == "identify":
        return "wav", "sample"
    if op == "extract":
        return ("m4a" if info.get("audio") == "aac" else "mp3"), "audio"
    if op in ("mp3", "m4a", "ogg", "wav", "voice"):
        return ("ogg" if op == "voice" else op), ("voice" if op == "voice" else "audio")
    if op == "trim" and not info.get("video"):
        return ("m4a" if info.get("audio") == "aac" else "mp3"), "audio"
    return ("gif", "animation") if op == "gif" else ("webm" if op == "webm" else "mp4", "video")


def commands(
    ffmpeg: str,
    source: Path,
    output: Path,
    op: str,
    info: dict,
    cap: int,
    window: tuple[float, float] | None = None,
    *,
    width: int = 480,
    fps: int = 12,
) -> list[list[str]]:
    """Pure argv builder; validated operations only, generated local paths, no shell."""
    if op not in OPS:
        raise ValueError("unknown operation")
    duration = info["duration"]
    if window is not None:
        start, end = window
        if start < 0 or end <= start or end > duration + 0.05:
            raise UserFacingError("media_range")
    elif op == "identify":
        start, end = max(0, (duration - 12) / 2), min(duration, max(0, (duration - 12) / 2) + 12)
    else:
        start, end = 0, min(duration, 8) if op == "gif" else duration
    if op == "gif" and end - start > 15:
        raise UserFacingError("media_range")
    if op in ("identify", "extract", "mp3", "m4a", "ogg", "wav", "voice") and not info.get("audio"):
        raise UserFacingError("media_no_audio")
    if (op.startswith(("c", "fit")) or op in ("mp4", "webm", "gif")) and not info.get("video"):
        raise UserFacingError("unsupported")
    prefix = (["nice", "-n", "15"] if os.name != "nt" else []) + [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-filter_complex_threads",
        "1",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        DEMUXERS,
        "-i",
        str(source),
        "-ss",
        str(start),
        "-t",
        str(end - start),
        "-map_metadata",
        "0",
    ]
    ext, kind = output_type(op, info)
    args: list[str]
    if op == "identify":
        args = ["-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"]
    elif op == "trim" and start == 0 and info.get("video") == "h264" and info.get("audio") in ("aac", None):
        # Zero begins at the first keyframe: MP4-compatible streams can be copied safely.
        args = ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart"]
    elif kind in ("audio", "voice"):
        codec = {
            "m4a": ["-c:a", "aac", "-b:a", "192k"],
            "mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
            "ogg": ["-c:a", "libopus", "-b:a", "64k"],
            "wav": ["-c:a", "pcm_s16le"],
        }[ext]
        if (op == "extract" or (op == "trim" and start == 0)) and ext == "m4a":
            codec = ["-c:a", "copy"]
        args = ["-map", "0:a:0", "-vn", *codec]
        if kind == "voice":
            args += ["-ac", "1", "-ar", "48000"]
        # Retain JPEG/PNG attached artwork, never accidentally map the movie as its cover.
        if info.get("cover") and info.get("cover_index") is not None and ext in ("mp3", "m4a"):
            args = [x for x in args if x != "-vn"] + [
                "-map",
                f"0:{info['cover_index']}",
                "-c:v",
                "copy",
                "-disposition:v",
                "attached_pic",
            ]
            if ext == "mp3":
                args += ["-id3v2_version", "3"]
    elif op == "gif":
        filt = (
            f"fps={fps},scale={width}:{width}:force_original_aspect_ratio=decrease:flags=lanczos,split[s0][s1];"
            "[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer"
        )
        args = ["-an", "-filter_complex", filt, "-loop", "0"]
    else:
        height = 480 if op == "c480" else 720
        scale = f"scale=w=min(iw\\,{height * 16 // 9}):h=min(ih\\,{height}):force_original_aspect_ratio=decrease:force_divisible_by=2"
        args = [
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            scale,
            "-c:v",
            "libvpx-vp9" if op == "webm" else "libx264",
            "-threads",
            "1",
        ]
        args += (
            ["-deadline", "realtime", "-cpu-used", "6", "-crf", "36", "-b:v", "0"]
            if op == "webm"
            else ["-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p"]
        )
        args += ["-c:a", "libopus" if op == "webm" else "aac", "-b:a", "96k"]
        if op != "webm":
            args += ["-movflags", "+faststart"]
        if op.startswith("fit"):
            target = min(int(op[3:]) * MB, cap)
            rate = int(target * 0.94 * 8 / (end - start)) - 96_000
            if rate < 80_000:
                raise UserFacingError("media_size")
            crf = args.index("-crf")
            args[crf : crf + 2] = ["-b:v", str(rate)]
            log = str(output.parent / "pass")
            first = prefix + args + ["-pass", "1", "-passlogfile", log, "-an", "-f", "null", os.devnull]
            second = prefix + args + ["-pass", "2", "-passlogfile", log, "-fs", str(target), str(output)]
            return [first, second]
    return [prefix + args + ["-fs", str(cap), str(output)]]


async def transform(
    ffmpeg: str,
    source: Path,
    output: Path,
    op: str,
    info: dict,
    cap: int,
    timeout: float,
    window: tuple[float, float] | None = None,
) -> None:
    async with asyncio.timeout(timeout):
        if op.startswith("fit"):
            cap = min(cap, int(op[3:]) * MB)
        variants = [(480, 12), (360, 10), (240, 8)] if op == "gif" else [(480, 12)]
        for width, fps in variants:
            for cmd in commands(ffmpeg, source, output, op, info, cap, window, width=width, fps=fps):
                await process(cmd, timeout)
            if 0 < output.stat().st_size < cap:
                return
        raise UserFacingError("media_size")


async def recognize(sample: Path, timeout: float) -> dict | None:
    async with RECOGNITION_SLOT:
        try:
            raw = await process(
                (["nice", "-n", "15"] if os.name != "nt" else [])
                + [sys.executable, "-m", "bot.recognize_worker", str(sample)],
                timeout,
                capture=True,
            )
            result = json.loads(raw)
        except (UserFacingError, ValueError):
            raise UserFacingError("recognition_unavailable") from None
        if result.get("unavailable"):
            raise UserFacingError("recognition_unavailable")
        return result or None
