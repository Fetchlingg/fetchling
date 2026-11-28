"""Validated chapters and bounded local audio splitting (no network)."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import media_tools as mt
from .errors import UserFacingError


@dataclass(frozen=True)
class Chapter:
    title: str
    start: float
    end: float

    @property
    def section(self) -> str:
        return f"{self.start:.1f}-{self.end:.1f}"


def chapters(raw: dict, duration: float | None) -> list[Chapter]:
    """Trust neither extractor numbers nor description text. Reject ambiguous tracklists."""
    try:
        duration = float(duration or 0)
        if not math.isfinite(duration) or duration <= 0:
            return []
        entries = raw.get("chapters") or []
        fallback = not entries
        if fallback:
            entries = []
            for line in str(raw.get("description") or "")[:100_000].splitlines():
                m = re.fullmatch(r"\s*(\d{1,3}:\d{2}(?::\d{2})?)\s+(.{1,200})\s*", line)
                if m:
                    bits = list(map(int, m[1].split(":")))
                    if any(n >= 60 for n in bits[1:]):
                        return []
                    seconds = 0
                    for n in bits:
                        seconds = seconds * 60 + n
                    entries.append({"start_time": seconds, "title": m[2]})
        if not isinstance(entries, list) or not (3 if fallback else 2) <= len(entries) <= 500:
            return []
        starts = [float(e["start_time"]) for e in entries]
        if any(not math.isfinite(s) or s < 0 or s >= duration for s in starts):
            return []
        if any(b <= a for a, b in zip(starts, starts[1:])):
            return []
        result = []
        for i, entry in enumerate(entries):
            end = float(entry.get("end_time") or (starts[i + 1] if i + 1 < len(starts) else duration))
            if not math.isfinite(end) or end <= starts[i] or end > duration + 0.1:
                return []
            if i + 1 < len(starts) and end > starts[i + 1] + 0.1:
                return []
            title = re.sub(r"\s+", " ", str(entry.get("title") or f"{i + 1}")).strip()[:180]
            result.append(Chapter(title, starts[i], min(end, duration)))
        return result
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return []


def track_command(
    ffmpeg: str,
    source: Path,
    output: Path,
    chapter: Chapter,
    *,
    album: str,
    artist: str,
    number: int,
    total: int,
    cover: Path | None,
    cap: int,
) -> list[str]:
    cmd = (["nice", "-n", "15"] if os.name != "nt" else []) + [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-threads",
        "1",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        mt.DEMUXERS,
        "-ss",
        str(chapter.start),
        "-i",
        str(source),
    ]
    if cover:
        cmd += ["-protocol_whitelist", "file,pipe", "-format_whitelist", "image2,jpeg_pipe,png_pipe", "-i", str(cover)]
    # Accurate arbitrary chapter boundaries; one decode/encode per track from a single downloaded source.
    # Input seek + re-encode keeps accurate_seek enabled and leaves the cover's timestamp at zero.
    cmd += [
        "-t",
        str(chapter.end - chapter.start),
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "192k",
        "-threads",
        "1",
    ]
    if cover:
        cmd += ["-map", "1:v:0", "-c:v", "copy", "-disposition:v", "attached_pic"]
    cmd += [
        "-id3v2_version",
        "3",
        "-metadata",
        f"title={chapter.title}",
        "-metadata",
        f"album={album}",
        "-metadata",
        f"artist={artist}",
        "-metadata",
        f"track={number}/{total}",
        "-fs",
        str(cap),
        str(output),
    ]
    return cmd


async def cut_track(ffmpeg, ffprobe, source, output, chapter, timeout, **kwargs):
    # Caller holds WP2's FFMPEG_SLOT, including download postprocessing.
    await mt.process(track_command(ffmpeg, source, output, chapter, **kwargs), timeout)
    actual = await mt.probe(ffprobe, output)
    if not 0 < output.stat().st_size < kwargs["cap"] or abs(actual["duration"] - (chapter.end - chapter.start)) > 0.3:
        raise UserFacingError("media_size")
