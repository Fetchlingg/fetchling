"""Checks for the third review's fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import netguard
from bot.db import _dec_extra, _enc_extra
from bot.downloader import direct_candidate, parse_user_args, pp_hardening_args
from bot.tg.util import normalize_url


def test_tracking_params_kept_on_unknown_sites():
    assert (
        normalize_url("https://cdn.example.com/v.mp4?feature=preview&sig=a%2Fb")
        == "https://cdn.example.com/v.mp4?feature=preview&sig=a%2Fb"
    )
    assert normalize_url("https://youtu.be/abc?si=xx&t=3") == "https://youtu.be/abc?t=3"


def test_clip_options_survive_json():
    extra, _ = parse_user_args("--download-sections *1:00-1:30", False)
    back = _dec_extra(json.loads(json.dumps(_enc_extra(extra))))
    assert back["download_ranges"].ranges == [(60, 90)]


def test_every_ytdlp_ffmpeg_step_is_restricted():
    args = pp_hardening_args()
    assert "-format_whitelist" in args["merger+ffmpeg_i"]
    assert "-protocol_whitelist" in args["extractaudio+ffmpeg_i"]
    assert "ffmpeg_i" not in args  # a bare key never reaches yt-dlp's steps


def test_direct_send_needs_an_exact_size():
    f = {
        "url": "https://example.com/v.mp4",
        "ext": "mp4",
        "vcodec": "avc1",
        "acodec": "mp4a",
        "protocol": "https",
        "filesize_approx": 3 * 1024 * 1024,
    }
    u, _f, why = direct_candidate({**f, "duration": 10}, 5 * 1024 * 1024)
    assert u is None and "exact" in why


def test_connect_guard_blocks_internal_but_allows_configured(monkeypatch):
    calls = []
    monkeypatch.setattr(netguard, "_ALLOWED", set())
    netguard.allow_endpoint("socks5://127.0.0.1:9050")
    netguard._check_addr(("127.0.0.1", 9050))  # the owner's proxy: allowed
    for addr in (("127.0.0.1", 22), ("10.0.0.5", 80), ("169.254.169.254", 80), ("::ffff:192.168.1.1", 80)):
        with pytest.raises(ConnectionRefusedError):
            netguard._check_addr(addr)
        calls.append(addr)
    assert len(calls) == 4


def test_album_keeps_post_order():
    from bot.tg.pipeline import Pipeline

    sent: list[str] = []

    class Msg:
        def __init__(self, i, kind):
            self.id, self.kind = i, kind

    class Client:
        n = 0

        async def _one(self, kind, arg):
            Client.n += 1
            sent.append(Path(arg).name)
            return Msg(Client.n, kind)

        async def send_photo(self, chat, arg, **kw):
            return await self._one("photo", arg)

        async def send_animation(self, chat, arg, **kw):
            return await self._one("animation", arg)

        async def send_video(self, chat, arg, **kw):
            return await self._one("video", arg)

        async def send_document(self, chat, arg, **kw):
            return await self._one("document", arg)

        async def send_media_group(self, chat, media, **kw):
            out = []
            for m in media:
                out.append(await self._one("photo", m.media))
            return out

    import bot.tg.pipeline as pl

    orig = pl.media_of
    pl.media_of = lambda m: ("fid%d" % m.id, m.kind)
    try:
        pipe = Pipeline.__new__(Pipeline)
        pipe.ctx = SimpleNamespace(client=Client())
        items = [(Path("a.jpg"), "photo"), (Path("b.gif"), "animation"), (Path("c.jpg"), "photo")]
        ids, entries = asyncio.run(pipe._send_album(1, items, "cap", None))
    finally:
        pl.media_of = orig
    assert sent == ["a.jpg", "b.gif", "c.jpg"]
    assert [e["ext"] for e in entries] == [".jpg", ".gif", ".jpg"]


def test_ytdlp_logs_lose_ids_and_paths():
    from bot.downloader import _LOGGER

    assert _LOGGER._clean("ERROR: [youtube] dQw4w9WgXcQ: Sign in") == "ERROR: [youtube] Sign in"
    assert "Song" not in _LOGGER._clean("WARNING: [generic] wrote /srv/f/downloads/1-2/My Song.mp4")
    assert _LOGGER._clean("[download] Got 3/4 fragments") == "[download] Got 3/4 fragments"


def test_every_ytdlp_ffmpeg_and_ffprobe_command_is_limited():
    from bot.downloader import harden_ytdlp_command

    probe = harden_ytdlp_command(["/usr/bin/ffprobe", "-show_streams", "file:a.mp4"])
    assert probe[1:3] == ["-protocol_whitelist", "file"] and "-format_whitelist" in probe
    merge = harden_ytdlp_command(["ffmpeg", "-y", "-i", "file:v.mp4", "-i", "file:a.m4a", "out.mp4"])
    assert merge.count("-protocol_whitelist") == 2
    concat = harden_ytdlp_command(["ffmpeg", "-f", "concat", "-safe", "0", "-i", "file:list.txt", "o.mp4"])
    assert "-protocol_whitelist" in concat and "-format_whitelist" not in concat


def test_reddit_cookies_follow_browser_rules():
    from http.cookiejar import Cookie

    from bot.photos import PhotoFetcher

    def ck(name, domain, secure=True, expires=None):
        return Cookie(
            0,
            name,
            "v",
            None,
            False,
            domain,
            True,
            domain.startswith("."),
            "/",
            True,
            secure,
            expires,
            False,
            None,
            None,
            {},
        )

    sess = SimpleNamespace(
        fl_cookies=[ck("host", "www.reddit.com"), ck("dom", ".reddit.com"), ck("old", ".reddit.com", expires=1)]
    )
    www = PhotoFetcher._cookie_header(sess, "https://www.reddit.com/x")["Cookie"]
    old = PhotoFetcher._cookie_header(sess, "https://old.reddit.com/")["Cookie"]
    assert "host=v" in www and "dom=v" in www and "old=" not in www
    assert "host=" not in old and "dom=v" in old
    assert PhotoFetcher._cookie_header(sess, "http://www.reddit.com/") == {}
