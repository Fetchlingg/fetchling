"""Build yt-dlp options and choose formats."""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from yt_dlp.utils import download_range_func

from ..errors import UserFacingError
from ..netguard import guard_url
from .errors import _LOGGER
from .models import SB_CATEGORIES, VIDEO_EXTS, Choice, MediaInfo, section_bounds
from .sites import _chrome_impersonate_target, _is_reddit_host

log = logging.getLogger("bot.downloader")


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _fsize(f: dict, duration: float | None) -> int | None:
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return int(s)
    tbr = f.get("tbr") or ((f.get("vbr") or 0) + (f.get("abr") or 0))
    if tbr and duration:
        return int(tbr * 125 * duration)  # kbit/s -> bytes
    return None


_DIRECT_BAD_HEADERS = ("cookie", "authorization")


def direct_candidate(res: dict | None, limit: int) -> tuple[str | None, dict | None, str]:
    """Given yt-dlp's selected result, (url, format, reason) if Telegram could fetch the file as-is."""
    if not res:
        return None, None, "no result"
    if res.get("requested_formats"):
        return None, None, "needs merge"
    f = res
    u = f.get("url") or ""
    if f.get("protocol") not in ("http", "https") or not u.startswith("https://"):
        return None, None, f"protocol {f.get('protocol')}"
    if (f.get("ext") or "").lower() != "mp4":
        return None, None, f"ext {f.get('ext')}"
    if f.get("vcodec") == "none" or f.get("acodec") == "none":
        return None, None, "no audio or no video"
    vc = (f.get("vcodec") or "").lower()
    if vc and not vc.startswith(("avc", "h264", "hvc", "hev", "h265")):
        return None, None, f"codec {vc}"  # Telegram plays H.264 everywhere; others may not stream
    headers = {k.lower() for k in (f.get("http_headers") or {})}
    if any(h in headers for h in _DIRECT_BAD_HEADERS) or f.get("cookies"):
        return None, None, "needs cookies"
    size = int(f.get("filesize") or 0)  # an estimate (bitrate x duration) can be far off: exact sizes only
    if not size:
        return None, None, "size not exact"
    if size > limit:
        return None, None, f"too big ({size})"
    try:
        guard_url(u)
    except UserFacingError:
        return None, None, "non-public host"
    return u, f, "ok"


def _is_vfmt(f: dict) -> bool:
    if f.get("vcodec") == "none":
        return False
    return bool(f.get("height") or f.get("width") or f.get("vcodec") or f".{f.get('ext') or ''}".lower() in VIDEO_EXTS)


def _is_afmt_only(f: dict) -> bool:
    return f.get("vcodec") == "none" and f.get("acodec") != "none"


def _res(f: dict) -> int:
    """A format's resolution class: the SHORT side (what "1080p" means for a vertical 1080x1920 reel too).

    This matches yt-dlp's ``res`` sort field (min of width/height), which is what ``format_sort res:N`` caps.
    Using the raw height here made vertical videos offer "1440p"/"1080p" buttons that all resolved to the
    same file, so picking a quality appeared to do nothing."""
    h, w = f.get("height"), f.get("width")
    try:
        if h and w:
            return int(min(int(h), int(w)))
        return int(h or 0)
    except (TypeError, ValueError):
        return 0


def _heights_and_sizes(info: dict) -> tuple[list[int], bool, dict[int, int]]:
    """(resolutions, has_video, size estimates per resolution). Resolutions are short-side values (see _res)."""
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    duration = info.get("duration")
    vf = [f for f in formats if _is_vfmt(f) and _res(f)]
    heights = sorted({_res(f) for f in vf}, reverse=True)
    has_video = (
        bool(vf)
        or any(_is_vfmt(f) for f in formats)
        or (
            not formats
            and (
                info.get("vcodec") not in (None, "none")
                or bool(info.get("height"))
                or f".{info.get('ext', '')}" in VIDEO_EXTS
            )
        )
    )
    if not heights and _res(info):
        heights = [_res(info)]
    audio = [f for f in formats if _is_afmt_only(f)]
    best_a = None
    if audio:
        best_a = max(
            audio, key=lambda f: (str(f.get("acodec", "")).startswith("mp4a"), f.get("abr") or f.get("tbr") or 0)
        )
    a_size = (_fsize(best_a, duration) or 0) if best_a else 0
    est: dict[int, int] = {}
    for h in heights:
        cands = [f for f in vf if _res(f) == h]
        best = max(
            cands,
            key=lambda f: (
                str(f.get("vcodec", "")).startswith(("avc1", "h264")),
                f.get("ext") == "mp4",
                bool(f.get("filesize") or f.get("filesize_approx")),
                f.get("tbr") or 0,
            ),
        )
        v = _fsize(best, duration)
        if v is None:
            continue
        est[h] = v + (0 if best.get("acodec") not in (None, "none") else a_size)
    return heights, has_video, est


def _pick_height(heights: list[int], est: dict[int, int], cap: int, max_bytes: int) -> int | None:
    """Largest height <= cap whose estimated size fits max_bytes (unknown size counts as fitting); the lowest
    available one when nothing fits. None = no opinion (no limit / no heights / everything is above the cap)."""
    if not max_bytes or not heights:
        return None
    cands = [h for h in sorted(heights, reverse=True) if h <= cap]
    if not cands:
        return None
    for h in cands:
        e = est.get(h)
        if e is None or e <= max_bytes * 0.95:
            return h
    return cands[-1]


class OptionsMixin:
    def _user_json(self) -> dict:
        p = Path(self.cfg.base_dir) / "ytdlp.json"
        try:
            mt = p.stat().st_mtime
        except OSError:
            return {}
        with self._json_lock:
            if mt != self._json_cache[0]:
                try:
                    data = json.loads(p.read_text(encoding="utf-8-sig"))
                    if not isinstance(data, dict):
                        raise ValueError("top level must be an object")
                except Exception as e:  # noqa: BLE001
                    log.warning("ytdlp.json ignored: %s", e)
                    data = {}
                self._json_cache = (mt, data)
                log.info("ytdlp.json (re)loaded: %d key(s)", len(data))
            return copy.deepcopy(self._json_cache[1])

    def _js_runtimes(self) -> dict:
        deno = Path(self.cfg.bin_dir) / ("deno.exe" if os.name == "nt" else "deno")
        if deno.exists():
            return {"deno": {"path": str(deno)}}
        deno_path = shutil.which("deno") or str(Path.home() / ".deno" / "bin" / "deno")
        if Path(deno_path).exists():
            return {"deno": {"path": deno_path}}
        node = shutil.which("node")
        if node:
            return {"node": {"path": node}}
        return {"deno": {}}

    def _proxy_for(self, youtube: bool) -> str | None:
        if youtube and self.cfg.youtube_proxy:
            return self.cfg.youtube_proxy
        pool = tuple(getattr(self.cfg, "proxy_pool", ()) or ())
        if pool:  # each download takes the next proxy (a different address)
            self._pool_i = (getattr(self, "_pool_i", -1) + 1) % len(pool)
            return pool[self._pool_i]
        return self.cfg.proxy

    def _common_opts(
        self, *, youtube: bool, proxy: str | None, cookiefile: Path | None, url: str | None = None
    ) -> dict:
        cfg = self.cfg
        opts: dict[str, Any] = {
            "concurrent_fragment_downloads": cfg.concurrent_fragments,
            "retries": 5,
            "fragment_retries": 10,
            "file_access_retries": 3,
            "socket_timeout": 20,
            "noprogress": True,
            "quiet": True,
            "no_warnings": True,
            "overwrites": True,
            "windowsfilenames": True,
            "restrictfilenames": True,
            "updatetime": False,
            "color": {"stdout": "never", "stderr": "never"},
            "cachedir": str(Path(cfg.data_dir) / "yt-dlp-cache"),
        }
        if youtube:
            opts["http_chunk_size"] = 10485760
        opts = _deep_merge(opts, self._user_json())
        # forced
        opts["logger"] = _LOGGER
        opts["js_runtimes"] = opts.get("js_runtimes") or self._js_runtimes()
        if self._ffmpeg_loc:
            opts["ffmpeg_location"] = self._ffmpeg_loc
        if proxy:
            opts["proxy"] = proxy
        else:
            opts.pop("proxy", None)
        if cookiefile:
            opts["cookiefile"] = str(cookiefile)
        else:
            opts.pop("cookiefile", None)
        opts.pop("cookiesfrombrowser", None)
        opts.pop("plugin_dirs", None)
        if url and _is_reddit_host(url) and "impersonate" not in opts:
            target = _chrome_impersonate_target()
            if (
                target is not None
            ):  # reddit answers 403 to datacenter IPs unless the TLS fingerprint looks like a browser
                opts["impersonate"] = target
        if youtube:
            ea = dict(opts.get("extractor_args") or {})
            if cfg.pot_provider_url:
                ea["youtubepot-bgutilhttp"] = {
                    **ea.get("youtubepot-bgutilhttp", {}),
                    "base_url": [cfg.pot_provider_url],
                }
            else:
                # no PO-token provider configured: the installed bgutil plugin would still ping 127.0.0.1:4416 and a
                # refused localhost connect costs ~2 s on Windows. Tell the extractor not to ask for PO tokens at all.
                yt = dict(ea.get("youtube") or {})
                yt.setdefault("fetch_pot", ["never"])
                ea["youtube"] = yt
            opts["extractor_args"] = ea
        return opts

    def _install_size_selector(
        self, ydl, cap: int, max_bytes: int, duration_hint: float | None, job: dict, section: tuple[float, float] | None
    ) -> None:
        """Replace yt-dlp's format selector by a wrapper that first drops every video format taller than the
        height that fits ``max_bytes`` (estimated from filesize / filesize_approx / tbr*duration - m3u8 formats
        have no size, which defeats ``[filesize<?N]`` filters), then lets the stock "bv*+ba/b" selector (with our
        format_sort) pick among the rest."""
        inner = ydl.build_format_selector("bv*+ba/b")

        def selector(ctx):
            formats = ctx["formats"]
            dur = job.get("duration") or duration_hint
            scale = 1.0
            eff_dur = dur
            if section and dur:
                eff_dur = max(1.0, min(section[1], dur) - section[0])
                scale = eff_dur / dur
            heights, _, est = _heights_and_sizes({"formats": formats, "duration": eff_dur})
            if scale != 1.0:  # known file sizes are for the whole video
                whole = _heights_and_sizes({"formats": formats, "duration": dur})[2]
                est = {h: int(whole[h] * scale) for h in whole}
            chosen = _pick_height(heights, est, cap, max_bytes)
            if chosen is not None and heights and chosen != min(cap, heights[0]):
                log.info(
                    "size cap: height %s -> %s (limit %d bytes, est %s)",
                    min(cap, heights[0]),
                    chosen,
                    max_bytes,
                    est.get(chosen),
                )
            if chosen is not None:
                formats = [f for f in formats if not (_is_vfmt(f) and _res(f) > chosen)]
            return inner({**ctx, "formats": formats})

        ydl.format_selector = selector

    def _sub_langs(self, info: MediaInfo | None) -> list[str]:
        langs = ["en"]
        lang = (info.raw.get("language") if info is not None else None) or None
        if lang and lang != "en":
            langs += [lang, f"{lang}-orig"]
        elif info is None:
            langs.append(".*-orig")
        return langs

    def _build_format_opts(
        self, choice: Choice, info: MediaInfo | None, max_bytes: int, max_height: int, youtube: bool
    ) -> dict:
        o: dict[str, Any] = {}
        pps: list[dict] = []
        sb = choice.sponsorblock and youtube and not choice.section
        if choice.kind == "audio":
            codec = choice.audio_fmt
            # m4a source for everything but opus: AAC copies straight into m4a, decodes fast for mp3/flac, and
            # (unlike webm/opus) ffmpeg section cuts of DASH m4a keep correct durations.
            o["format"] = (
                "bestaudio[acodec=opus]/bestaudio/best" if codec == "opus" else "bestaudio[ext=m4a]/bestaudio/best"
            )
            if choice.alang:  # a dubbed track: that language first, the usual pick otherwise
                o["format"] = f"ba[language={choice.alang}]/" + o["format"]
            o["fixup"] = "never"
            ep = {"key": "FFmpegExtractAudio", "preferredcodec": codec, "nopostoverwrites": False}
            if codec == "mp3":
                ep["preferredquality"] = "192"
            pps.append(ep)
        else:
            cap = min(choice.height or 99999, max_height or 99999)
            vsort = {"av1": "vcodec:av01", "vp9": "vcodec:vp9"}.get(choice.codec, "vcodec:h264")
            sort = [f"res:{cap}" if cap < 99999 else "res", vsort, "acodec:aac", "ext:mp4:m4a"]
            from .. import formats

            if choice.mkv:  # every audio language (up to 4) and the chosen subtitles in one MKV
                langs = [a["code"] for a in formats.audio_languages(info.raw if info else {})][:4]
                o["format"] = formats.multi_audio_selector(cap if cap < 99999 else 0, langs, choice.codec)
                o["allow_multiple_audio_streams"] = True
                o["merge_output_format"] = "mkv"
            elif choice.alang or choice.codec:
                o["format"] = formats.video_selector(cap if cap < 99999 else 0, choice.codec, choice.alang)
                o["merge_output_format"] = "mkv" if choice.codec in ("av1", "vp9") else "mp4"
            else:
                o["format"] = "bv*+ba/b"
                o["merge_output_format"] = "mp4"
            o["format_sort"] = sort
            if choice.subs or choice.mkv:
                langs = choice.slangs.split("+") if choice.slangs else self._sub_langs(info)
                o.update(
                    writesubtitles=True, writeautomaticsub=True, subtitleslangs=langs, subtitlesformat="srt/vtt/best"
                )
                pps.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
            if choice.mkv:  # name every audio track's language, so players show "Deutsch" instead of "Track 3"
                pps.append(
                    {"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": False, "add_infojson": False}
                )
        if sb:
            pps.insert(
                0,
                {
                    "key": "SponsorBlock",
                    "categories": set(SB_CATEGORIES),
                    "api": "https://sponsor.ajay.app",
                    "when": "after_filter",
                },
            )
            pps.append(
                {
                    "key": "ModifyChapters",
                    "remove_chapters_patterns": [],
                    "remove_sponsor_segments": set(SB_CATEGORIES),
                    "remove_ranges": [],
                    "sponsorblock_chapter_title": "[SponsorBlock]: %(category_names)l",
                    "force_keyframes": False,
                }
            )
        if choice.section:
            a, b = section_bounds(choice.section)  # type: ignore[misc]
            o["download_ranges"] = download_range_func([], [(a, b)])
            o["force_keyframes_at_cuts"] = False
        if pps:
            o["postprocessors"] = pps
        return o
