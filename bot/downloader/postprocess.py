"""Check, prepare and split downloaded files."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from yt_dlp.utils import DownloadCancelled

from ..errors import UserFacingError
from ..netguard import guard_url
from .models import (
    _NO_WINDOW,
    AUDIO_EXTS,
    MP4_OK_EXTS,
    THUMB_DEMUXERS,
    THUMB_MAX_BYTES,
    THUMB_MAX_PX,
    VIDEO_EXTS,
    Choice,
    DownloadResult,
    MediaInfo,
    ProgressState,
)

log = logging.getLogger("bot.downloader")

LOCAL_DEMUXERS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,ogg,wav,flac,aac,avi,mpeg,mpegvideo,mpegts,gif,"
    "aiff,asf,flv,amr,image2,jpeg_pipe,png_pipe,webp_pipe,gif_pipe,bmp_pipe,tiff_pipe"
)


# yt-dlp's own steps also read subtitle files (embedding) next to the media
PP_DEMUXERS = LOCAL_DEMUXERS + ",srt,webvtt,ass,lrc,ffmetadata"
# steps that feed ffmpeg a concat list yt-dlp wrote itself; the files in that list are still checked
_PP_CONCAT = frozenset({"concat", "modifychapters"})


def pp_hardening_args() -> dict[str, list[str]]:
    """postprocessor_args for every yt-dlp ffmpeg step: inputs must be local media files. yt-dlp only reads
    "<step>+ffmpeg_i" keys (a bare "ffmpeg_i" never reaches the merger), so name every step."""
    from yt_dlp import postprocessor as ppmod
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

    out: dict[str, list[str]] = {}
    for name in dir(ppmod):
        cls = getattr(ppmod, name)
        if not (isinstance(cls, type) and issubclass(cls, FFmpegPostProcessor)) or cls is FFmpegPostProcessor:
            continue
        key = cls.pp_key().lower()
        if key in _PP_CONCAT:
            prot = ["-protocol_whitelist", "file"]
            out[f"{key}+ffmpeg_i"] = prot
        else:
            out[f"{key}+ffmpeg_i"] = ["-protocol_whitelist", "file", "-format_whitelist", PP_DEMUXERS]
        out[f"{key}+ffprobe_i"] = ["-protocol_whitelist", "file", "-format_whitelist", PP_DEMUXERS]
    return out


def harden_ytdlp_command(cmd: list) -> list:
    """Every ffmpeg / ffprobe command yt-dlp's post-processing runs (merges, audio extraction, its own codec
    and metadata probes): inputs may only be local media files. Concat lists yt-dlp wrote itself keep the
    concat demuxer but still read local files only."""
    if not cmd:
        return cmd
    exe = os.path.basename(str(cmd[0])).lower()
    if exe.startswith("ffprobe"):
        if "-protocol_whitelist" in cmd:
            return cmd
        return [cmd[0], "-protocol_whitelist", "file", "-format_whitelist", PP_DEMUXERS, *cmd[1:]]
    if not exe.startswith("ffmpeg"):
        return cmd
    out: list = []
    for i, arg in enumerate(cmd):
        if arg == "-i" and i > 0 and "-protocol_whitelist" not in cmd[max(0, i - 6) : i]:
            concat = "concat" in cmd[max(0, i - 6) : i]  # "-f concat" before this input
            out += ["-protocol_whitelist", "file"] + ([] if concat else ["-format_whitelist", PP_DEMUXERS])
        out.append(arg)
    return out


_YTDLP_GUARDED = False


def guard_ytdlp_postprocessing() -> None:
    """Route yt-dlp's ffmpeg/ffprobe calls through harden_ytdlp_command (they build some commands themselves
    and ignore postprocessor_args, e.g. the audio codec probe)."""
    global _YTDLP_GUARDED
    if _YTDLP_GUARDED:
        return
    import yt_dlp.postprocessor.ffmpeg as ffm

    base = ffm.Popen

    class GuardedPopen(base):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **k):
            if isinstance(args, (list, tuple)):
                args = harden_ytdlp_command(list(args))
            super().__init__(args, *a, **k)

    ffm.Popen = GuardedPopen
    _YTDLP_GUARDED = True


def harden_inputs(cmd: list[str], demuxers: str = LOCAL_DEMUXERS) -> list[str]:
    """Downloaded files are untrusted: every ffmpeg input may only be a local media file, never a playlist,
    concat list or network address that would make ffmpeg open other files or hosts."""
    out: list[str] = []
    for i, arg in enumerate(cmd):
        if arg == "-i" and i > 0 and "-protocol_whitelist" not in cmd[max(0, i - 4) : i]:
            out += ["-protocol_whitelist", "file", "-format_whitelist", demuxers]
        out.append(arg)
    return out


def _run_ffmpeg(cmd: list[str], cancel: threading.Event | None, timeout: float = 3600) -> tuple[int, str]:
    """Run a subprocess polling for cancellation. Returns (returncode, stderr tail)."""
    cmd = harden_inputs(cmd)
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, creationflags=_NO_WINDOW
        )
        t0 = time.monotonic()
        try:
            while True:
                try:
                    p.wait(timeout=0.15)
                    break
                except subprocess.TimeoutExpired:
                    if cancel is not None and cancel.is_set():
                        p.kill()
                        p.wait()
                        raise DownloadCancelled() from None
                    if time.monotonic() - t0 > timeout:
                        p.kill()
                        p.wait()
                        raise UserFacingError("timeout", f"{cmd[0]} timed out") from None
        except BaseException:
            if p.poll() is None:
                p.kill()
            raise
        err.seek(0)
        tail = err.read()[-2000:].decode("utf-8", "replace")
        return p.returncode, tail


def _moov_first(path: Path) -> bool:
    """True if the mp4/mov 'moov' atom precedes 'mdat' (streamable); cheap: walks only the top-level boxes."""
    try:
        with open(path, "rb") as f:
            pos = 0
            for _ in range(64):
                hdr = f.read(8)
                if len(hdr) < 8:
                    return True
                size, typ = int.from_bytes(hdr[:4], "big"), hdr[4:8]
                if typ == b"moov":
                    return True
                if typ == b"mdat":
                    return False
                if size == 1:
                    size = int.from_bytes(f.read(8), "big")
                elif size == 0:
                    return True
                if size < 8:
                    return True
                pos += size
                f.seek(pos)
    except OSError:
        pass
    return True


# =============================================================================== thumbnail fetcher
class _ThumbFetcher:
    """Fetches the thumbnail in a side thread as soon as the first progress hook shows its URL."""

    def __init__(self, dest: Path):
        self.dest = dest
        self._started = False
        self._thread: threading.Thread | None = None
        self.ydl = None

    def kick(self, info: dict | None):
        if self._started or not info or self.ydl is None:
            return
        url = info.get("thumbnail")
        if not url:
            th = info.get("thumbnails") or []
            url = th[-1].get("url") if th and isinstance(th[-1], dict) else None
        if not url:
            return
        self._started = True
        self._thread = threading.Thread(target=self._run, args=(url,), daemon=True, name="thumb-fetch")
        self._thread.start()

    def _run(self, url: str):
        try:
            guard_url(url)  # SSRF: the thumbnail URL comes from the (untrusted) page
            resp = self.ydl.urlopen(url)
            data = resp.read(3 * 1024 * 1024)
            if data:
                self.dest.write_bytes(data)
        except Exception as e:  # noqa: BLE001
            log.debug("thumbnail fetch failed: %s", e)

    def result(self, timeout: float = 8.0) -> Path | None:
        if self._thread is not None:
            self._thread.join(timeout)
        return self.dest if self.dest.exists() and self.dest.stat().st_size > 0 else None


class PostprocessMixin:
    @classmethod
    def _walk_results(cls, res: dict) -> list[dict]:
        out = []
        if res.get("entries"):
            for e in res["entries"]:
                if isinstance(e, dict):
                    out.extend(cls._walk_results(e))
        elif res.get("requested_downloads") or res.get("filepath"):
            out.append(res)
        return out

    def _collect_files(self, result: dict, job_dir: Path) -> tuple[list[Path], dict]:
        paths: list[Path] = []
        main: dict = {}
        for r in self._walk_results(result):
            for rd in r.get("requested_downloads") or [r]:
                fp = rd.get("filepath") or rd.get("_filename") or r.get("filepath")
                if fp and Path(fp).exists() and Path(fp) not in paths:
                    paths.append(Path(fp))
                    if not main:
                        main = {**r, **rd}
        if not paths:  # fallback: biggest media file in job_dir
            cands = [
                p
                for p in job_dir.iterdir()
                if p.is_file() and not p.name.startswith("_") and p.suffix.lower() in (AUDIO_EXTS | VIDEO_EXTS)
            ]
            if cands:
                paths = [max(cands, key=lambda p: p.stat().st_size)]
                main = main or result
        return paths, main

    def _probe(self, path: Path) -> dict:
        try:
            cp = subprocess.run(
                [
                    self._ffprobe,
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file",
                    "-format_whitelist",
                    LOCAL_DEMUXERS,
                    "-print_format",
                    "json",
                    "-show_streams",
                    "-show_format",
                    str(path),
                ],
                capture_output=True,
                timeout=60,
                creationflags=_NO_WINDOW,
            )
            data = json.loads(cp.stdout.decode("utf-8", "replace") or "{}")
        except Exception as e:  # noqa: BLE001
            log.debug("ffprobe failed: %s", e)
            return {}
        out: dict[str, Any] = {}
        for s in data.get("streams", []):
            if (
                s.get("codec_type") == "video"
                and "width" not in out
                and not s.get("disposition", {}).get("attached_pic")
            ):
                out["width"], out["height"] = s.get("width"), s.get("height")
                rot = (s.get("side_data_list") or [{}])[0].get("rotation") if s.get("side_data_list") else None
                if rot in (90, -90, 270, -270):
                    out["width"], out["height"] = out["height"], out["width"]
        dur = (data.get("format") or {}).get("duration")
        if dur:
            with contextlib.suppress(ValueError):
                out["duration"] = float(dur)
        return out

    def _make_thumb(self, src: Path, dst: Path, cancel) -> Path | None:
        for q in (4, 8, 14, 22):
            # untrusted input: local file only, and only image/video demuxers (no playlists, no concat lists)
            cmd = [
                self._ffmpeg,
                "-y",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                THUMB_DEMUXERS,
                "-i",
                str(src),
                "-frames:v",
                "1",
                "-vf",
                f"scale={THUMB_MAX_PX}:{THUMB_MAX_PX}:force_original_aspect_ratio=decrease",
                "-q:v",
                str(q),
                str(dst),
            ]
            try:
                rc, tail = _run_ffmpeg(cmd, cancel, timeout=30)
            except DownloadCancelled:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("thumb ffmpeg failed: %s", e)
                return None
            if rc != 0 or not dst.exists():
                log.debug("thumb ffmpeg rc=%s %s", rc, tail)
                return None
            if dst.stat().st_size <= THUMB_MAX_BYTES:
                return dst
        with contextlib.suppress(OSError):
            dst.unlink()
        return None

    def _remux_mp4(self, path: Path, cancel) -> Path:
        out = path.with_suffix(".mp4")
        tmp = path.with_name(path.stem + ".remux.mp4")
        for audio_args in (["-c", "copy"], ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]):
            cmd = [
                self._ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                *audio_args,
                "-movflags",
                "+faststart",
                str(tmp),
            ]
            rc, tail = _run_ffmpeg(cmd, cancel)
            if rc == 0 and tmp.exists():
                with contextlib.suppress(OSError):
                    path.unlink()
                os.replace(tmp, out)
                return out
            log.info("remux to mp4 failed (%s): %s", audio_args[:2], tail[-300:])
            with contextlib.suppress(OSError):
                tmp.unlink()
        return path

    def _ensure_faststart(self, path: Path, cancel) -> None:
        """Merged/segmented outputs already carry +faststart (yt-dlp adds it to every ffmpeg output); progressive
        mp4 files copied as-is from some sites may not -> stream-copy remux, only when the moov atom is at the end."""
        if path.suffix.lower() not in MP4_OK_EXTS or _moov_first(path):
            return
        tmp = path.with_name(path.stem + ".fs" + path.suffix)
        try:
            rc, tail = _run_ffmpeg(
                [
                    self._ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(path),
                    "-map",
                    "0:v?",
                    "-map",
                    "0:a?",
                    "-map",
                    "0:s?",
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(tmp),
                ],
                cancel,
            )
        except DownloadCancelled:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        if rc == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, path)
        else:
            log.info("faststart remux failed: %s", tail[-200:])
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _split_video(
        self, path: Path, max_bytes: int, duration: float | None, progress: ProgressState, cancel
    ) -> list[Path]:
        size = path.stat().st_size
        if size <= max_bytes:
            return [path]
        if not duration:
            duration = self._probe(path).get("duration")
        if not duration:
            raise UserFacingError("too_large", "cannot split: unknown duration")
        seg = max(2.0, duration * max_bytes / size * 0.9)
        progress.phase = "processing"
        for attempt in range(6):
            pattern = path.with_name(f"{path.stem}.part%03d.mp4")
            for old in path.parent.glob(f"{path.stem}.part*.mp4"):
                with contextlib.suppress(OSError):
                    old.unlink()
            cmd = [
                self._ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                "0",
                "-c",
                "copy",
                "-f",
                "segment",
                "-segment_time",
                f"{seg:.2f}",
                "-reset_timestamps",
                "1",
                "-segment_format_options",
                "movflags=+faststart",
                str(pattern),
            ]
            rc, tail = _run_ffmpeg(cmd, cancel)
            parts = sorted(path.parent.glob(f"{path.stem}.part*.mp4"))
            if rc != 0 or not parts:
                raise UserFacingError("generic", f"ffmpeg split failed: {tail[-300:]}")
            biggest = max(p.stat().st_size for p in parts)
            log.info(
                "split attempt %d: seg=%.1fs -> %d parts, biggest %d / limit %d",
                attempt,
                seg,
                len(parts),
                biggest,
                max_bytes,
            )
            if biggest <= max_bytes:
                with contextlib.suppress(OSError):
                    path.unlink()
                progress.item_count = len(parts)
                return parts
            if len(parts) > 400 or seg < 1.0:
                break
            seg = max(1.0, seg * max_bytes / biggest * 0.85)
        for old in path.parent.glob(f"{path.stem}.part*.mp4"):
            with contextlib.suppress(OSError):
                old.unlink()
        raise UserFacingError("too_large", f"cannot split {size} bytes under {max_bytes}")

    def _tag_audio(self, path: Path, title: str, artist: str | None, cover: Path | None, cancel) -> None:
        ext = path.suffix.lower()
        tmp = path.with_name(path.stem + ".tag" + ext)
        cmd = [self._ffmpeg, "-y", "-v", "error", "-i", str(path)]
        use_cover = bool(cover) and ext in (".m4a", ".mp3", ".flac")
        if use_cover:
            cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-c", "copy", "-disposition:v:0", "attached_pic"]
            if ext == ".mp3":
                cmd += ["-id3v2_version", "3", "-metadata:s:v", "title=Album cover"]
        else:
            cmd += ["-map", "0:a", "-c", "copy"]
        cmd += ["-metadata", f"title={title}"]
        if artist:
            cmd += ["-metadata", f"artist={artist}"]
        cmd += [str(tmp)]
        try:
            rc, tail = _run_ffmpeg(cmd, cancel, timeout=120)
        except DownloadCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log.debug("audio tagging skipped: %s", e)
            return
        if rc == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, path)
        else:
            log.debug("audio tagging failed rc=%s: %s", rc, tail[-200:])
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _finalize(
        self,
        result: dict,
        choice: Choice,
        info: MediaInfo | None,
        max_bytes: int,
        progress: ProgressState,
        cancel,
        job_dir: Path,
        thumb: _ThumbFetcher,
    ) -> DownloadResult:
        progress.phase = "processing"
        files, main = self._collect_files(result, job_dir)
        if not files:
            raise UserFacingError("generic", "no output file produced")
        title = main.get("title") or (info.title if info else None) or files[0].stem
        w, h = main.get("width"), main.get("height")
        duration = main.get("duration")
        ext0 = files[0].suffix.lower()
        is_audio = ext0 in AUDIO_EXTS
        kind = "audio" if is_audio else "video"

        # ---- thumbnail (fetched in parallel with the download)
        thumb.kick(main or result)
        src = thumb.result()
        tg_thumb: Path | None = None
        if src is not None:
            tg_thumb = self._make_thumb(src, job_dir / "_tgthumb.jpg", cancel)

        performer = None
        if is_audio:
            title = main.get("track") or title
            performer = (
                main.get("artist")
                or (", ".join(main["artists"]) if main.get("artists") else None)
                or main.get("creator")
                or main.get("uploader")
                or main.get("channel")
            )
            if performer:
                performer = re.sub(r" - Topic$", "", performer)
            if len(files) == 1:
                cover = tg_thumb
                self._tag_audio(files[0], title, performer, cover, cancel)
            if max_bytes and any(f.stat().st_size > max_bytes for f in files):
                raise UserFacingError("too_large", f"audio {files[0].stat().st_size} > {max_bytes}")
            if duration is None or choice.section or choice.sponsorblock:
                duration = self._probe(files[0]).get("duration") or duration
        else:
            # video: keep mp4 (stream copy only), split if still too large
            files = [
                self._remux_mp4(f, cancel)
                if f.suffix.lower() not in MP4_OK_EXTS and f.suffix.lower() in VIDEO_EXTS
                else f
                for f in files
            ]
            for f in files:
                self._ensure_faststart(f, cancel)
            if w is None or h is None or duration is None or choice.section or choice.sponsorblock:
                pr = self._probe(files[0])
                w, h = pr.get("width") or w, pr.get("height") or h
                duration = pr.get("duration") or duration
            if max_bytes and len(files) == 1 and files[0].stat().st_size > max_bytes:
                files = self._split_video(files[0], max_bytes, duration, progress, cancel)
            elif max_bytes and any(f.stat().st_size > max_bytes for f in files):
                raise UserFacingError("too_large", "multiple files exceed limit")
        if cancel.is_set():
            raise DownloadCancelled()
        total = sum(f.stat().st_size for f in files)
        out_kind = "document" if choice.as_document else kind
        return DownloadResult(
            files=files,
            kind=out_kind,
            title=str(title),
            duration=int(round(duration)) if duration else None,
            width=int(w) if w else None,
            height=int(h) if h else None,
            performer=performer if is_audio else None,
            thumb=tg_thumb,
            total_size=total,
        )
