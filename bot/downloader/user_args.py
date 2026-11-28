"""Parse and check user-supplied yt-dlp options."""

from __future__ import annotations

import contextlib
import io
import optparse
import re
import shlex
import threading
from typing import Any

import yt_dlp

from ..errors import UserFacingError

# =============================================================================== user args
_ALLOWED_DESTS = frozenset(
    {
        "format",
        "format_sort",
        "format_sort_force",
        "extractaudio",
        "audioformat",
        "audioquality",
        "remuxvideo",
        "merge_output_format",
        "download_ranges",
        "sponsorblock_remove",
        "sponsorblock_mark",
        "no_sponsorblock",
        "embedsubtitles",
        "writesubtitles",
        "writeautomaticsub",
        "subtitleslangs",
        "subtitlesformat",
        "addchapters",
        "embedthumbnail",
        "addmetadata",
        "playlist_items",
        "playliststart",
        "playlistend",
        "noplaylist",
        "writethumbnail",
        "convertthumbnails",
        "prefer_free_formats",
    }
)
# Never accepted, not even from admins: they are stripped (admin) / rejected (others)
_NEVER_DESTS = frozenset(
    {
        "outtmpl",
        "paths",
        "exec_cmd",
        "exec_before_dl_cmd",
        "config_locations",
        "ignoreconfig",
        "batchfile",
        "cookiefile",
        "cookiesfrombrowser",
        "plugin_dirs",
        "load_info_filename",
        "print_to_file",
        "cachedir",
        "rm_cachedir",
        "update_self",
        "print_help",
        "ffmpeg_location",
        "download_archive",
        "add_postprocessors",
        "external_downloader",
        "external_downloader_args",
        "netrc_cmd",
        "usenetrc",
        "netrc_location",
        "enable_file_urls",
        "load_pages",
        "write_pages",
        "dump_intermediate_pages",
        "dump_single_json",
        "dumpjson",
        "print_json",
        "forceprint",
        "simulate",
        "skip_download",
        "extract_flat",
        "test",
        "listformats",
        "listformats_table",
        "list_thumbnails",
        "listsubtitles",
        "list_extractors",
        "list_extractor_descriptions",
        "list_impersonate_targets",
        "ap_list_mso",
        "getdescription",
        "getduration",
        "getfilename",
        "getformat",
        "getid",
        "getthumbnail",
        "gettitle",
        "geturl",
        "consoletitle",
        "bidi_workaround",
        "quiet",
        "verbose",
        "progress_template",
        "progress_with_newline",
        "noprogress",
        "client_certificate",
        "client_certificate_key",
        "client_certificate_password",
        "username",
        "password",
        "twofactor",
        "videopassword",
        "ap_username",
        "ap_password",
        "ap_mso",
        "remote_components",
        "js_runtimes",
        "max_downloads",
        "break_on_existing",
        "break_per_url",
        "writeinfojson",
        "writedesktoplink",
        "writelink",
        "writeurllink",
        "writewebloclink",
        "xattrs",
        "debug_printtraffic",
        "color",
    }
)
_FORBIDDEN_KEYS = frozenset(
    {
        "outtmpl",
        "paths",
        "cookiefile",
        "cookiesfrombrowser",
        "ffmpeg_location",
        "plugin_dirs",
        "logger",
        "progress_hooks",
        "postprocessor_hooks",
        "load_info_filename",
        "batchfile",
        "download_archive",
        "cachedir",
        "external_downloader",
        "external_downloader_args",
        "netrc_cmd",
        "usenetrc",
        "netrc_location",
        "enable_file_urls",
        "forceprint",
        "print_to_file",
        "simulate",
        "skip_download",
        "listformats",
        "list_thumbnails",
        "listsubtitles",
        "dump_single_json",
        "dumpjson",
        "print_json",
        "js_runtimes",
        "remote_components",
        "exec_cmd",
        "exec_before_dl_cmd",
        "extract_flat",
        "quiet",
        "verbose",
        "noprogress",
        "writeinfojson",
        "color",
        "max_downloads",
        "break_on_existing",
    }
)
_FORBIDDEN_PP_KEYS = frozenset({"Exec", "ExecAfterDownload"})

_parser_lock = threading.Lock()
_parser_cache: dict[str, Any] = {}


def _get_parser():
    with _parser_lock:
        if "parser" not in _parser_cache:
            from yt_dlp.options import create_parser

            _parser_cache["parser"] = create_parser()
        return _parser_cache["parser"]


def _base_opts() -> dict:
    with _parser_lock:
        if "base" not in _parser_cache:
            _parser_cache["base"] = yt_dlp.parse_options([]).ydl_opts
        return _parser_cache["base"]


def _bad(detail: str) -> UserFacingError:
    return UserFacingError("bad_args", detail)


_SAFE_SECTION_RE = re.compile(r"\*?\d[\d:.]*-\d[\d:.]*")


def _reject_regex_dos(toks: list[str]) -> None:
    """Non-admin guard: block regex-match format filters (``~=``) and chapter-name regexes in
    ``--download-sections``. Both feed user text straight into ``re`` inside yt-dlp, where a crafted
    pattern causes catastrophic backtracking that pins a CPU core (Python's ``re`` holds the GIL).
    Time ranges (what /cut and normal clipping use) stay allowed."""
    i = 0
    while i < len(toks):
        t = toks[i]
        if "~=" in t:
            raise _bad("regex filters (~=) are not allowed")
        name, eq, val = t.partition("=")
        if name == "--download-sections":
            value = (val if eq else (toks[i + 1] if i + 1 < len(toks) else "")).strip()
            if not _SAFE_SECTION_RE.fullmatch(value):
                raise _bad("only time ranges like *1:30-2:45 are allowed for --download-sections")
        i += 1


def _filter_argv(toks: list[str], admin: bool) -> list[str]:
    """Walk the tokens with the real optparse parser: classify each option by its dest, enforce allowlist."""
    parser = _get_parser()
    kept: list[str] = []
    i, n = 0, len(toks)

    def check(opt, flag: str) -> bool:
        """True -> keep, False -> strip. Raises on rejected."""
        dest = opt.dest
        if admin:
            return dest not in _NEVER_DESTS
        if dest in _ALLOWED_DESTS:
            return True
        raise _bad(f"option not allowed: {flag}")

    def nvals(opt) -> int:
        return (opt.nargs if opt.nargs is not None else 1) if opt.takes_value() else 0

    while i < n:
        tok = toks[i]
        if tok == "--" or not tok.startswith("-") or tok == "-":
            raise _bad(f"unexpected argument: {tok}")
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            opt = parser.get_option(name)
            if opt is None:
                raise _bad(f"unknown option: {name}")
            k = nvals(opt)
            if eq:
                if k != 1:
                    raise _bad(f"option {name} does not take a single value")
                vals, j = [val], i + 1
            else:
                vals, j = toks[i + 1 : i + 1 + k], i + 1 + k
                if len(vals) < k:
                    raise _bad(f"option {name} needs {k} value(s)")
            if check(opt, name):
                kept.append(tok if eq else name)
                kept.extend([] if eq else vals)
            i = j
            continue
        # short option cluster, e.g. -x or -xf bestaudio or -fbestaudio
        pos, cluster, j = 1, tok, i + 1
        while pos < len(cluster):
            flag = "-" + cluster[pos]
            opt = parser.get_option(flag)
            if opt is None:
                raise _bad(f"unknown option: {flag}")
            k = nvals(opt)
            if k == 0:
                if check(opt, flag):
                    kept.append(flag)
                pos += 1
                continue
            rest = cluster[pos + 1 :]
            if k == 1 and rest:
                vals = [rest]
            else:
                vals = ([rest] if rest else []) + toks[j : j + k - (1 if rest else 0)]
                j += k - (1 if rest else 0)
                if len(vals) < k:
                    raise _bad(f"option {flag} needs {k} value(s)")
            if check(opt, flag):
                kept.append(flag)
                kept.extend(vals)
            break
        i = j
    return kept


def parse_user_args(argstr: str, admin: bool) -> tuple[dict, str]:
    """Parse yt-dlp CLI-style flags into a ydl_opts delta (only what the user specified).

    Non-admins: allowlist (see _ALLOWED_DESTS). Admins: everything except path/exec/config/batch/cookie/plugin
    and other dangerous or informational options, which are silently stripped.
    Returns (ydl_opts_delta, normalized_string). Raises UserFacingError('bad_args').
    """
    argstr = (argstr or "").strip()
    if not argstr:
        return {}, ""
    try:
        toks = shlex.split(argstr, posix=True)
    except ValueError as e:
        raise _bad(f"cannot parse arguments: {e}") from None
    if len(toks) > 60:
        raise _bad("too many arguments")
    if not admin:
        _reject_regex_dos(toks)
    kept = _filter_argv(toks, admin)
    if not kept:
        return {}, ""
    errbuf = io.StringIO()
    try:
        with contextlib.redirect_stderr(errbuf), contextlib.redirect_stdout(io.StringIO()):
            parsed = yt_dlp.parse_options(kept)
    except (SystemExit, optparse.OptParseError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise _bad(f"{type(e).__name__}: {errbuf.getvalue().strip() or e}") from None
    except Exception as e:  # noqa: BLE001
        raise _bad(f"{type(e).__name__}: {e}") from None
    base = _base_opts()
    delta: dict[str, Any] = {}
    for k, v in parsed.ydl_opts.items():
        if k in _FORBIDDEN_KEYS:
            continue
        if k not in base or base[k] != v:
            if k == "postprocessors":
                pps = [
                    p for p in v if p not in base.get("postprocessors", []) and p.get("key") not in _FORBIDDEN_PP_KEYS
                ]
                if pps:
                    delta[k] = pps
            else:
                delta[k] = v
    if parsed.urls:
        raise _bad("unexpected URL in arguments")
    return delta, shlex.join(kept)
