"""Tested conversion registry, content detection and bounded worker/socket clients.

Optional parsers run in disposable, nice'd processes. Only Office uses the isolated
service. User filenames never become options, service paths or output filenames.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import struct
import sys
import zipfile
from pathlib import Path

from . import media_tools as mt
from .errors import UserFacingError

IMAGES = frozenset("jpg png webp avif heic heif gif bmp tiff ico".split())
TEXT = frozenset("md html txt rst".split())
OFFICE = {
    "docx": ("pdf", "odt"),
    "doc": ("pdf",),
    "odt": ("pdf", "docx"),
    "rtf": ("pdf",),
    "xlsx": ("pdf", "ods", "csv"),
    "xls": ("pdf",),
    "ods": ("pdf", "xlsx"),
    "pptx": ("pdf", "odp"),
    "ppt": ("pdf",),
    "odp": ("pdf", "pptx"),
}
# Filled only with pairs proved on a real Linux server (LibreOffice, ffmpeg, Pillow).
PANDOC_INPUT = {
    "md": "markdown",
    "html": "html",
    "txt": "markdown",
    "rst": "rst",
    "docx": "docx",
    "odt": "odt",
    "epub": "epub",
}
# Ubuntu's non-embedded pandoc data build cannot write DOCX/ODT/EPUB with
# --sandbox (even a reference-doc fails). Keep those untested writers hidden.
PANDOC_OUTPUT = {"md": "markdown", "html": "html5", "txt": "plain", "rst": "rst", "rtf": "rtf"}
VIDEO_TARGETS = ("mp4", "mkv", "webm", "mov", "avi", "webpa", "gif", "jpg1", "png1", "jpgs", "pngs")
AUDIO_TARGETS = ("mp3", "m4a", "aac", "opus", "ogg", "flac", "wav", "alac", "aiff")
ALIASES = {"jpeg": "jpg", "tif": "tiff", "htm": "html", "markdown": "md", "aif": "aiff"}
EXTENSIONS = IMAGES | TEXT | set(OFFICE) | {"pdf", "epub"}


def extension(name):
    ext = Path(name.replace("\\", "/")).suffix.lower().lstrip(".")
    return ALIASES.get(ext, ext)


def checked_zip(source: Path, cap=100 * mt.MB):
    """Never extract archives. Bound advertised expansion, entries and individual reads."""
    archive = zipfile.ZipFile(source)
    entries = archive.infolist()
    if (
        len(entries) > 2048
        or sum(i.file_size for i in entries) > cap
        or any(
            i.flag_bits & 1
            or i.file_size > 40 * mt.MB
            or (i.file_size > mt.MB and i.file_size > max(1, i.compress_size) * 200)
            for i in entries
        )
    ):
        archive.close()
        raise UserFacingError("convert_limit")
    return archive


def detect(source: Path, name: str) -> str:
    """Signature wins over the name; plaintext requires both UTF-8 and a text extension."""
    with source.open("rb") as f:
        head = f.read(8192)
    ext = extension(name)
    for magic, fmt in [
        (b"%PDF-", "pdf"),
        (b"\xff\xd8\xff", "jpg"),
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"GIF87a", "gif"),
        (b"GIF89a", "gif"),
        (b"BM", "bmp"),
        (b"II*\x00", "tiff"),
        (b"MM\x00*", "tiff"),
        (b"\x00\x00\x01\x00", "ico"),
        (b"{\\rtf", "rtf"),
    ]:
        if head.startswith(magic):
            return fmt
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brands = head[8:64]
        if any(x in brands for x in (b"avif", b"avis")):
            return "avif"
        if any(x in brands for x in (b"heic", b"heix", b"hevc", b"mif1", b"msf1")):
            return "heic"
        return "media"
    if head.startswith(b"PK\x03\x04"):
        with checked_zip(source) as z:
            names = set(z.namelist())
            for entry, fmt in [
                ("word/document.xml", "docx"),
                ("xl/workbook.xml", "xlsx"),
                ("ppt/presentation.xml", "pptx"),
            ]:
                if entry in names and "[Content_Types].xml" in names:
                    return fmt
            if "mimetype" in names:
                mime = z.read("mimetype")[:200]
                for tail, fmt in [(b"text", "odt"), (b"spreadsheet", "ods"), (b"presentation", "odp")]:
                    if mime == b"application/vnd.oasis.opendocument." + tail:
                        return fmt
                if mime == b"application/epub+zip":
                    return "epub"
        raise UserFacingError("convert_type")
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") and ext in ("doc", "xls", "ppt"):
        # Legacy CFB containers need the stream name as well as extension.
        with source.open("rb") as f:
            data = f.read(4 * mt.MB)
        stream = {"doc": "WordDocument", "xls": "Workbook", "ppt": "PowerPoint Document"}[ext]
        if stream.encode("utf-16le") in data:
            return ext
        raise UserFacingError("convert_type")
    if (
        head.startswith(
            (b"ID3", b"OggS", b"fLaC", b"RIFF", b"\x1aE\xdf\xa3", b"\x30\x26\xb2\x75", b"FORM", b"FLV", b"#!AMR")
        )
        or (len(head) >= 4 and head[0] == 255 and head[1] & 224 == 224)
        or (ext in {"ts", "mpeg", "mpg", "m2ts"} and head[:1] in (b"G", b"\x00"))
    ):
        return "media"  # restricted ffprobe validates streams before any media menu
    if ext in TEXT:
        try:
            text = head.decode("utf-8-sig")
        except UnicodeError:
            raise UserFacingError("convert_type") from None
        if not text.strip() or any(ord(c) < 32 and c not in "\n\r\t" for c in text):
            raise UserFacingError("convert_type")
        if re.search(r"<(?:!doctype\s+html|html|head|body|p|h[1-6])\b", text, re.I):
            return "html"
        return ext
    raise UserFacingError("convert_type")


def targets(fmt: str, *, office=False, pillow=True, pdfium=True, pandoc=True, has_audio=True):
    if fmt == "album":
        return ("pdf",) if pillow else ()
    if fmt == "video":
        return VIDEO_TARGETS + (AUDIO_TARGETS if has_audio else ())
    if fmt == "audio":
        return AUDIO_TARGETS
    if fmt in IMAGES:
        return (
            tuple(x for x in ("jpg", "png", "webp", "avif", "heic", "gif", "bmp", "tiff", "ico", "pdf") if x != fmt)
            if pillow
            else ()
        )
    if fmt == "pdf":
        return (("pngs", "jpgs", "txt") if pillow else ("txt",)) if pdfium else ()
    result = list(OFFICE.get(fmt, ())) if office else []
    if pandoc and fmt in PANDOC_INPUT:
        result += [x for x in PANDOC_OUTPUT if x != fmt and x not in result]
    return tuple(result)


def output_ext(target):
    return {"webpa": "webp", "alac": "m4a", "jpg1": "jpg", "png1": "png", "jpgs": "zip", "pngs": "zip"}.get(
        target, target
    )


def pandoc_argv(source, output, fmt, target):
    return [
        "pandoc",
        "--sandbox",
        "--from",
        PANDOC_INPUT[fmt],
        "--to",
        PANDOC_OUTPUT[target],
        "--output",
        str(output.resolve()),
        str(source.resolve()),
    ]


async def worker(argv, timeout):
    """Kill/reap the whole worker tree, including pandoc children, on every exit."""
    proc = await asyncio.create_subprocess_exec(
        *mt.NICE,
        *argv,
        start_new_session=os.name != "nt",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(timeout):
            raw = await proc.stdout.read(65537)
            if len(raw) > 65536 or await proc.wait():
                raise UserFacingError("convert_failed")
            result = json.loads(raw)
            if result.get("error"):
                raise UserFacingError(
                    result["error"]
                    if result["error"] in ("convert_unavailable", "convert_limit", "convert_type")
                    else "convert_failed"
                )
            return result
    finally:
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.communicate()


def limits(cfg):
    return {
        "pixels": cfg.convert_max_pixels,
        "pages": cfg.convert_max_pages,
        "input": cfg.convert_max_input_mb * mt.MB,
        "output": cfg.convert_max_output_mb * mt.MB,
        "frames": cfg.convert_max_frames,
        "interval": cfg.convert_frame_seconds,
    }


async def local(source, name, output, target, cfg):
    return await worker(
        [sys.executable, "-m", "bot.convert_worker", str(source), name, str(output), target, json.dumps(limits(cfg))],
        cfg.convert_timeout,
    )


async def album(sources, output, target, cfg):
    caps = limits(cfg) | {"album": [str(p) for p in sources]}
    return await worker(
        [sys.executable, "-m", "bot.convert_worker", str(sources[0]), "album", str(output), target, json.dumps(caps)],
        cfg.convert_timeout,
    )


async def read_header(reader):
    size = struct.unpack("!I", await reader.readexactly(4))[0]
    if not 0 < size <= 4096:
        raise ValueError("header size")
    obj = json.loads(await reader.readexactly(size))
    if not isinstance(obj, dict):
        raise ValueError("header type")
    return obj


async def write_header(writer, obj):
    raw = json.dumps(obj).encode()
    writer.write(struct.pack("!I", len(raw)) + raw)
    await writer.drain()


async def office_call(socket, source=None, output=None, fmt="", target="", *, cap=100 * mt.MB, timeout=100):
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(socket, limit=8192)
            if source is None:
                await write_header(writer, {"v": 1, "op": "ping"})
            else:
                await write_header(
                    writer, {"v": 1, "op": "convert", "format": fmt, "target": target, "size": source.stat().st_size}
                )
                with source.open("rb") as f:
                    while chunk := f.read(65536):
                        writer.write(chunk)
                        await writer.drain()
            response = await read_header(reader)
            if response.get("ok") is not True or response.get("v") != 1:
                raise UserFacingError("convert_failed")
            if source is not None:
                size = response.get("size")
                if type(size) is not int or not 0 < size <= cap:
                    raise UserFacingError("convert_limit")
                with output.open("wb") as f:
                    while size:
                        chunk = await reader.readexactly(min(size, 65536))
                        f.write(chunk)
                        size -= len(chunk)
            return True
    except (OSError, asyncio.IncompleteReadError, ValueError, TimeoutError):
        raise UserFacingError("convert_unavailable") from None
    finally:
        if writer:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def office_available(cfg):
    # Windows has no Unix sockets (and no sandboxed converter): Office formats are simply hidden there.
    if not cfg.converter_socket or not hasattr(asyncio, "open_unix_connection"):
        return False
    try:
        return await office_call(cfg.converter_socket, timeout=1)
    except (UserFacingError, OSError, AttributeError, TimeoutError):
        return False


def media_argv(ffmpeg, source, output, target, info, cap, *, second=0):
    if target not in targets("video" if info.get("video") else "audio"):
        raise UserFacingError("convert_type")
    prefix = [
        *mt.NICE,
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
        mt.DEMUXERS,
        "-i",
        str(source),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]
    if target in AUDIO_TARGETS:
        if not info.get("audio"):
            raise UserFacingError("media_no_audio")
        codec = {
            "mp3": ["libmp3lame", "-b:a", "192k"],
            "m4a": ["aac", "-b:a", "192k"],
            "aac": ["aac", "-b:a", "192k"],
            "opus": ["libopus", "-b:a", "96k"],
            "ogg": ["libvorbis", "-q:a", "4"],
            "flac": ["flac"],
            "wav": ["pcm_s16le"],
            "alac": ["alac"],
            "aiff": ["pcm_s16be"],
        }[target]
        args = ["-map", "0:a:0", "-vn", "-c:a", *codec, "-threads", "1"]
    elif target in ("jpg1", "png1", "jpgs", "pngs"):
        args = [
            "-ss",
            str(second),
            "-map",
            "0:v:0",
            "-an",
            "-frames:v",
            "1",
            "-vf",
            r"scale=w=min(iw\,1280):h=min(ih\,1280):force_original_aspect_ratio=decrease",
            "-c:v",
            "png" if target.startswith("png") else "mjpeg",
            "-threads",
            "1",
            "-update",
            "1",
        ]
    elif target == "webpa":
        args = [
            "-map",
            "0:v:0",
            "-an",
            "-t",
            "8",
            "-vf",
            "fps=12,scale=480:480:force_original_aspect_ratio=decrease",
            "-c:v",
            "libwebp_anim",
            "-quality",
            "70",
            "-loop",
            "0",
            "-threads",
            "1",
        ]
    elif target == "gif":
        argv = mt.commands(ffmpeg, source, output, "gif", info, cap)[0]
        argv[argv.index("-map_metadata") + 1] = "-1"
        return argv
    else:
        codec = "libvpx-vp9" if target == "webm" else "mpeg4" if target == "avi" else "libx264"
        args = [
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            r"scale=w=min(iw\,1280):h=min(ih\,720):force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v",
            codec,
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
        ]
        args += (
            ["-deadline", "realtime", "-cpu-used", "6", "-crf", "36", "-b:v", "0"]
            if target == "webm"
            else ["-q:v", "5"]
            if target == "avi"
            else ["-preset", "veryfast", "-crf", "28"]
        )
        args += ["-c:a", "libopus" if target == "webm" else "libmp3lame" if target == "avi" else "aac", "-b:a", "96k"]
        if target in ("mp4", "mov"):
            args += ["-movflags", "+faststart"]
    return prefix + args + ["-fs", str(cap), str(output)]


async def media_transform(ffmpeg, source, output, target, info, cap, cfg):
    async with asyncio.timeout(cfg.convert_timeout):
        if target in ("jpgs", "pngs"):
            total = 0
            with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as z:
                for i in range(min(cfg.convert_max_frames, math.ceil(info["duration"] / cfg.convert_frame_seconds))):
                    frame = output.parent / f"frame-{i + 1:03}.{target[:3]}"
                    await mt.process(
                        media_argv(
                            ffmpeg,
                            source,
                            frame,
                            target,
                            info,
                            cap - total - 65536,
                            second=i * cfg.convert_frame_seconds,
                        ),
                        cfg.convert_timeout,
                    )
                    if not frame.is_file():
                        raise UserFacingError("convert_failed")
                    total += frame.stat().st_size
                    if total >= cap - 65536:
                        raise UserFacingError("convert_limit")
                    z.write(frame, frame.name)
                    frame.unlink()
        else:
            await mt.process(media_argv(ffmpeg, source, output, target, info, cap), cfg.convert_timeout)
        if not output.is_file() or not 0 < output.stat().st_size < cap:
            raise UserFacingError("convert_limit")
