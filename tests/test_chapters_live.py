"""Offline contracts: chapter jobs, durable live waits, captions, and disabled/lazy speech."""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import SID, URL, info, message, setup

from bot import chapters as ch
from bot import media_tools as mt
from bot import speech
from bot import transcripts as tr
from bot.db import Database
from bot.downloader import Choice
from bot.errors import UserFacingError
from bot.tg import keyboards as kb
from bot.tg.handlers_media import UploadSession, menu
from bot.tg.live import LiveWaits, next_delay
from bot.tg.pipeline import Req, Session

AUTO = b"""WEBVTT
Kind: captions
Language: en

00:00:00.000 --> 00:00:02.000 align:start position:0%
<c>Hello</c><00:00:00.500> everyone

00:00:01.900 --> 00:00:04.000
Hello everyone
welcome to this talk

00:00:03.900 --> 00:00:06.000
welcome to this talk
about &amp; science.

00:00:06.000 --> 00:00:08.000
about &amp; science.

00:01:01.000 --> 00:01:03.000
Another paragraph.
"""


def chapter_info():
    return info(
        {
            "chapters": [
                {"title": "First", "start_time": 0},
                {"title": "Second", "start_time": 10},
                {"title": "Third", "start_time": 20},
            ]
        }
    )


def test_chapter_normalization_and_safe_fallback():
    items = ch.chapters(chapter_info().raw, 30)
    assert [(c.start, c.end) for c in items] == [(0, 10), (10, 20), (20, 30)]
    assert items[1].section == "10.0-20.0"
    raw = {"description": "00:00 Artist - First\n00:10 Artist - Second\n00:20 Artist - Third"}
    assert len(ch.chapters(raw, 30)) == 3
    assert not ch.chapters({"description": "00:00 First\n00:10 Second"}, 30)
    assert not ch.chapters({"description": "00:20 First\n00:10 Second\n00:25 Third"}, 30)
    assert not ch.chapters({"description": "00:00 First\n00:99 Second\n02:00 Third"}, 300)


@pytest.mark.parametrize(
    "entries,duration",
    [
        ([], 30),
        ([{"start_time": 0}], 30),
        ([{"start_time": 0}, {"start_time": 0}], 30),
        ([{"start_time": -1}, {"start_time": 5}], 30),
        ([{"start_time": 0}, {"start_time": float("nan")}], 30),
        ([{"start_time": 0}, {"start_time": 31}], 30),
        ([{"start_time": 0, "end_time": 15}, {"start_time": 10}], 30),
        ([{}, {}], 30),
        ([{}, {}], float("inf")),
    ],
)
def test_invalid_chapters_hidden(entries, duration):
    assert ch.chapters({"chapters": entries}, duration) == []


def test_chapter_command_tags_and_shared_semaphore():
    cmd = ch.track_command(
        "ffmpeg",
        Path("/source.m4a"),
        Path("/out.mp3"),
        ch.Chapter("Title; $(bad)", 1, 10),
        album="Mix",
        artist="Artist",
        number=3,
        total=24,
        cover=Path("/cover.jpg"),
        cap=100000,
    )
    assert "title=Title; $(bad)" in cmd and "album=Mix" in cmd and "track=3/24" in cmd
    assert cmd[cmd.index("-threads") + 1] == "1" and "libmp3lame" in cmd
    assert "-protocol_whitelist" in cmd and "-nostdin" in cmd and "attached_pic" in cmd
    from bot.tg import features

    assert features.mt.FFMPEG_SLOT is mt.FFMPEG_SLOT


def test_feature_callbacks_length_and_handler_grammar():
    data = kb.all_callback_data(kb.chapters_kb(SID, ch.chapters(chapter_info().raw, 30)))
    data += kb.all_callback_data(kb.delivered_kb(SID, chapters=True, transcript=True))
    data += kb.all_callback_data(kb.quality_kb(SID, [], chapters=True, transcript=True))
    data += [f"cd:{SID}:499:v", f"tl:{SID}:5", f"tx:{SID}", f"lw:{SID}", "wd:999999999999999999"]
    pattern = r"^(v|m|a|q|b|k|ly|id|sd|r|rf|pl|ps|pt|pa|pg|pf|pk|s|ch|ct|cd|cs|tr|tl|tx|lw|mo|ln|fl|fi|al|sa|mk):"
    assert all(
        len(d.encode()) <= 64 and (re.match(pattern, d) or re.fullmatch(r"wd:\d+", d) or d in ("xx", "ls"))
        for d in data
    )
    assert not info().feature_flags["chapters"]
    assert chapter_info().feature_flags["chapters"]
    assert not any("transcript" in d for d in kb.all_callback_data(menu(SID, "voice")))
    assert f"uf:{SID}:transcript" in kb.all_callback_data(menu(SID, "voice", stt=True))
    assert f"uf:{SID}:transcript" not in kb.all_callback_data(menu(SID, "animation", stt=True))


def test_individual_chapter_uses_pipeline_section(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        flow.pipe.request = AsyncMock()
        await flow.features.chapter(user, Session(1, URL, chapter_info()), message("video"), 1, "audio")
        req = flow.pipe.request.await_args.args[0]
        assert req.choice.kind == "audio" and req.choice.section == "10-20" and req.info.title == "Mix"

    asyncio.run(go())


@pytest.mark.parametrize("stop", ["none", "cancel", "drain", "upload", "encode", "limit", "quota", "noaccess"])
def test_split_one_download_order_quota_cleanup(tmp_path, monkeypatch, stop):
    async def go():
        ctx, flow, user = setup(tmp_path)

        async def download(*args, **kw):
            import inspect

            from bot.downloader import Downloader

            inspect.signature(Downloader.download).bind(ctx.downloader, *args, **kw)
            p = kw["job_dir"] / "source.m4a"
            p.write_bytes(b"audio")
            assert mt.FFMPEG_SLOT.locked()
            return NS(files=[p], thumb=None)

        ctx.downloader.download.side_effect = download

        async def cut(*args, **kw):
            assert mt.FFMPEG_SLOT.locked()
            if stop == "encode":
                raise UserFacingError("media_failed")
            args[3].write_bytes(b"track")

        monkeypatch.setattr(ch, "cut_track", AsyncMock(side_effect=cut))
        delivered = []

        async def send(chat, path, **kw):
            if stop == "upload":
                raise UserFacingError("media_failed")
            delivered.append(kw["title"])
            if len(delivered) == 1 and stop == "drain":
                ctx.draining = True
            if len(delivered) == 1 and stop == "cancel":
                ctx.user_jobs.all()[0].cancel.set()

        ctx.client.send_audio.side_effect = send
        if stop == "limit":
            ctx.cfg.chapters_max = 2
        if stop == "quota":
            flow.pipe.quota_blocked.return_value = True
        if stop == "noaccess":
            user.plan.has_access = False
        try:
            await flow.features.split(user, Session(1, URL, chapter_info()), message("video"))
        except asyncio.CancelledError:
            assert stop == "cancel"
        assert not ctx.working_dirs and not list(tmp_path.iterdir()) and ctx.user_jobs.count() == 0
        assert ctx.downloader.download.await_count == (0 if stop in ("limit", "quota", "noaccess") else 1)
        assert flow.pipe.consume.await_count == (1 if stop in ("none", "cancel", "drain") else 0)
        assert delivered == (
            ["First", "Second", "Third"] if stop == "none" else ["First"] if stop in ("cancel", "drain") else []
        )

    asyncio.run(go())


def test_vtt_rolling_lines_cleaned():
    cues = tr.parse(AUTO, "vtt")
    assert [c.text for c in cues] == [
        "Hello everyone",
        "welcome to this talk",
        "about & science.",
        "Another paragraph.",
    ]
    assert tr.plain(cues) == "Hello everyone welcome to this talk about & science.\n\nAnother paragraph."
    assert "00:00:01,900 --> 00:00:04,000" in tr.srt(cues)
    assert "<c>" not in tr.plain(cues)


@pytest.mark.parametrize(
    "ext,data",
    [
        ("json3", b'{"events":[{"tStartMs":1000,"dDurationMs":2000,"segs":[{"utf8":"Hello "},{"utf8":"world"}]}]}'),
        ("srv1", b'<transcript><text start="1" dur="2">Hello &lt;b&gt;world&lt;/b&gt;</text></transcript>'),
        ("srv3", b'<timedtext><body><p t="1000" d="2000"><s>Hello </s><s>world</s></p></body></timedtext>'),
        ("ttml", b'<tt><body><p begin="1s" end="3s">Hello world</p></body></tt>'),
        ("srt", b"1\n00:00:01,000 --> 00:00:03,000\nHello world\n"),
    ],
)
def test_caption_formats(ext, data):
    assert tr.parse(data, ext) == [tr.Cue(1, 3, "Hello world")]


def test_caption_repeated_phrase_after_pause_is_retained():
    data = b"00:00:01.000 --> 00:00:02.000\nHello\n\n00:00:10.000 --> 00:00:11.000\nHello"
    assert len(tr.parse(data, "vtt")) == 2


def test_languages_prefer_user_original_manual():
    raw = {
        "language": "de",
        "subtitles": {"de": [{"url": "manual"}], "en": [{"url": "manual-en"}]},
        "automatic_captions": {"en": [{"url": "auto-en"}], "nl": [{"url": "auto-nl"}], "live_chat": [{}]},
    }
    assert tr.choose_language(raw, "nl") == "nl"
    assert tr.choose_language(raw, "fr") == "de"
    assert tr.languages(raw)["en"][0]["url"] == "manual-en"
    assert tr.choose_language({"subtitles": {"en-US": [{}]}}, "en") == "en-US"
    assert tr.choose_language({"automatic_captions": {"fr": [{}]}, "subtitles": {"de": [{}]}}, "it") == "de"
    assert tr.choose_language({}, "en") is None


def test_message_splitting_preserves_unicode_units():
    text = "hello 😀 & <caption>\n" * 1500
    chunks = tr.messages(text)
    assert "".join(chunks) == text and len(chunks) > 3
    assert all(len(c.encode("utf-16-le")) // 2 <= 3800 for c in chunks)


@pytest.mark.parametrize(
    "url",
    [
        "http://www.youtube.com/sub",
        "https://user@www.youtube.com/sub",
        "https://127.0.0.1/sub",
        "https://www.youtube.com.evil.org/sub",
        "https://www.youtube.com:444/sub",
    ],
)
def test_caption_url_allowlist(url):
    with pytest.raises(UserFacingError):
        tr.fetch(url, URL, http=lambda *_: b"no")


@pytest.mark.parametrize("bad", ["host", "key", "nested", "long", "live"])
def test_caption_manifest_safety(bad):
    manifest = "#EXTM3U\n#EXT-X-ENDLIST\nhttps://www.youtube.com/part\n"
    if bad == "host":
        manifest = manifest.replace("https://www.youtube.com/part", "https://vimeo.com/part")
    if bad == "key":
        manifest += "#EXT-X-KEY:METHOD=AES-128\n"
    if bad == "live":
        manifest = manifest.replace("#EXT-X-ENDLIST\n", "")
    if bad == "long":
        manifest += "https://www.youtube.com/part\n" * 21

    def http(url, timeout):
        return manifest.encode() if url.endswith("manifest") else b"#EXTM3U" if bad == "nested" else AUTO

    with pytest.raises(UserFacingError):
        tr.fetch("https://www.youtube.com/manifest", URL, http=http)


def test_caption_manifest_fragments_clean_once():
    calls = []

    def http(url, timeout):
        calls.append(url)
        return b"#EXTM3U\n#EXT-X-ENDLIST\n/part1\n/part2" if url.endswith("manifest") else AUTO

    cues = tr.parse(tr.fetch("https://www.youtube.com/manifest", URL, http=http), "vtt")
    assert len(calls) == 3 and cues
    with pytest.raises(ValueError):
        tr.parse(b"<!DOCTYPE foo><transcript/>", "srv1")


def test_disabled_speech_does_not_spawn_or_download(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = setup(tmp_path)
        monkeypatch.setattr(mt, "process", AsyncMock())
        with pytest.raises(UserFacingError) as err:
            await speech.transcribe(tmp_path / "anything", ctx.cfg)
        assert err.value.code == "transcript_unavailable"
        mt.process.assert_not_awaited()
        await flow.features.transcript(user, SID, Session(1, URL, info()), message("video"))
        assert ctx.send_error.await_args.args[1] == "no_captions"
        ctx.downloader.download.assert_not_awaited()
        mt.process.assert_not_awaited()
        assert flow.pipe.consume.await_count == 0

    asyncio.run(go())


@pytest.mark.parametrize("long,srt", [(False, False), (True, False), (False, True)])
def test_transcript_delivery_counts_once(tmp_path, long, srt):
    async def go():
        ctx, flow, user = setup(tmp_path)
        sess = Session(1, URL, info())
        cues = [tr.Cue(0, 2, "Hello " * (2500 if long else 20))]
        await flow.features.deliver_transcript(user, SID, sess, 1, cues, srt=srt)
        assert flow.pipe.consume.await_count == 1
        if long or srt:
            assert ctx.client.send_document.await_count == 1
            file = ctx.client.send_document.await_args.args[1]
            assert file.name == ("transcript.srt" if srt else "transcript.txt")
        else:
            assert ctx.client.send_message.await_count == 1
        assert sess.transcript["cues"] == cues

    asyncio.run(go())


async def live_context(tmp_path):
    ctx, flow, user = setup(tmp_path)
    db = Database()
    await db.connect(tmp_path / "live.sqlite")
    ctx.db = db
    ctx.user_by_id = AsyncMock(return_value=user)
    ctx.downloader.probe_live = AsyncMock(return_value=info({"live_status": "is_live"}, live=True))
    flow.pipe.request = AsyncMock(return_value=True)
    now = [1000]
    live = LiveWaits(flow, lambda: now[0])
    return ctx, flow, user, live, now


async def add_wait(ctx, user, now, url=URL):
    return await ctx.db.live_add(
        user.id,
        user.id,
        url,
        Choice(kind="audio", section="1-3").token(),
        10,
        {"foo": "bar"},
        {"title": "saved"},
        "Stream",
        now,
        ctx.cfg.live_wait_limit,
    )


def test_wait_live_ended_started_options_and_restart(tmp_path):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            assert await add_wait(ctx, user, now[0])
            now[0] += 120
            await live.check_once()
            rows = await ctx.db.live_list(user_id=1)
            assert rows[0]["next_check"] == now[0] + 120
            flow.pipe.request.assert_not_awaited()
            await ctx.db.close()
            await ctx.db.connect(tmp_path / "live.sqlite")  # on-disk wait and original options survive a restart
            now[0] += 120
            ctx.downloader.probe_live.return_value = info({"live_status": "was_live", "formats": [{}]})
            await live.check_once()
            await live.check_once()  # claimed rows cannot dispatch again
            await asyncio.gather(*ctx.tasks)
            assert flow.pipe.request.await_count == 1
            req = flow.pipe.request.await_args.args[0]
            assert req.url == URL and req.choice.kind == "audio" and req.choice.section == "1-3"
            assert req.extra_opts == {"foo": "bar"} and req.meta == {"title": "saved"}
            assert not await ctx.db.live_list(user_id=1)
            assert any("Starting your download" in call.args[1] for call in ctx.send.await_args_list)
        finally:
            await ctx.db.close()

    asyncio.run(go())


@pytest.mark.parametrize("case", ["expired", "unknown_user", "access", "drain", "busy", "processing", "extract_error"])
def test_wait_gates_expiry_and_vod_retry(tmp_path, case):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            await add_wait(ctx, user, now[0])
            now[0] += 120
            ctx.downloader.probe_live.return_value = info({"live_status": "not_live", "formats": [{}]})
            if case == "expired":
                now[0] += 86400
            if case == "unknown_user":
                ctx.user_by_id.return_value = None
            if case == "access":
                user.plan.has_access = False
            if case == "drain":
                ctx.draining = True
            if case == "busy":
                ctx.user_jobs.start(1, 1, 1)
            if case == "processing":
                ctx.downloader.probe_live.return_value = info({"live_status": "post_live", "formats": [{}]})
            if case == "extract_error":
                ctx.downloader.probe_live.side_effect = ValueError("unavailable")
            await live.check_once()
            flow.pipe.request.assert_not_awaited()
            rows = await ctx.db.live_list(user_id=1)
            assert bool(rows) == (case in ("drain", "busy", "processing", "extract_error"))
            if case in ("processing", "extract_error"):
                assert rows[0]["attempts"] == 1
                for _ in range(5):
                    now[0] += 3600
                    await live.check_once()
                assert not await ctx.db.live_list(user_id=1)
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_wait_limit_atomic_cancel_ownership_and_claim(tmp_path):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            ctx.cfg.live_wait_limit = 2
            results = await asyncio.gather(*(add_wait(ctx, user, now[0], URL + str(i)) for i in range(5)))
            assert sum(results) == 2
            rows = await ctx.db.live_list(user_id=1)
            assert await ctx.db.live_remove(2, rows[0]["id"]) == 0
            assert await ctx.db.live_claim(rows[0]["id"])
            assert not await ctx.db.live_claim(rows[0]["id"])
            pending = await ctx.db.pending_take()
            assert len(pending) == 1 and pending[0]["url"] == rows[0]["url"]
            assert len(await ctx.db.live_list(user_id=1)) == 1
            assert await ctx.db.live_remove(1) == 1
            assert not await ctx.db.live_claim(rows[1]["id"])
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_upcoming_backoff():
    assert next_delay(info({"live_status": "is_upcoming", "release_timestamp": 100000}), 1000) == 3600
    assert next_delay(info({"live_status": "is_upcoming", "release_timestamp": 1100}), 1000) == 120
    assert next_delay(info({"live_status": "is_live"}), 1000) == 120


@pytest.mark.parametrize("mode", ["ask", "quick"])
def test_live_offer_never_downloads_in_foreground(tmp_path, mode):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.db = NS(alias_get=AsyncMock(), cache_get=AsyncMock(return_value=None))
        flow.pipe.resolve_base = AsyncMock(return_value=None)
        flow.pipe._serve_cached_album = AsyncMock(return_value=None)
        ctx.downloader.extract = AsyncMock(
            return_value=info({"live_status": "is_upcoming", "release_timestamp": 2000000000}, live=True)
        )
        if mode == "ask":
            await flow.ask_card(user, 1, URL, 10)
        else:
            await flow.pipe.request(Req(user, 1, URL, Choice(kind="audio"), 10, extra_opts={"a": "b"}))
        ctx.downloader.download.assert_not_awaited()
        offers = [c for c in ctx.send.await_args_list if "I can wait" in c.args[1]]
        assert len(offers) == 1
        callback = kb.all_callback_data(offers[0].args[2])[0]
        sess = ctx.sessions.get(callback.split(":")[1])
        assert sess.extra.choice.kind == ("video" if mode == "ask" else "audio")
        assert sess.extra.extra_opts == ({"a": "b"} if mode == "quick" else None)
        assert flow.pipe.consume.await_count == 0 and ctx.user_jobs.count() == 0

    asyncio.run(go())


def test_metadata_probe_accepts_upcoming_without_formats(tmp_path, monkeypatch):
    from bot import downloader
    from bot.downloader import Downloader

    dl = Downloader.__new__(Downloader)
    dl.cfg = NS(downloads_dir=tmp_path, playlist_max_items=50, fallback_proxy=None)
    dl.cookies = NS(job_cookiefile=lambda root: None)
    dl._proxy_for = lambda youtube: None
    dl._common_opts = lambda **kw: {}
    dl._mirror_first = {}
    monkeypatch.setattr(downloader, "guard_url", lambda url: None)
    seen = []

    class YDL:
        def __init__(self, opts):
            seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            assert download is False
            return {"id": "abcdefghijk", "title": "Premiere", "live_status": "is_upcoming"}

    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", YDL)
    result = dl._extract_sync(URL, False, True)
    assert result.is_live
    assert seen[0]["ignore_no_formats_error"] and seen[0]["skip_download"]
    assert seen[0]["socket_timeout"] == 15 and seen[0]["retries"] == 0


@pytest.mark.parametrize("change", ["cancel", "ban", "expiry"])
def test_wait_changes_while_extractor_is_running(tmp_path, change):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            await add_wait(ctx, user, now[0])
            now[0] += 120

            async def extract(url):
                if change == "cancel":
                    await ctx.db.live_remove(user.id)
                elif change == "ban":
                    ctx.user_by_id.return_value = None
                else:
                    now[0] += 86400
                return info({"live_status": "was_live", "formats": [{}]})

            ctx.downloader.probe_live.side_effect = extract
            await live.check_once()
            assert not ctx.tasks and not await ctx.db.live_list(user_id=1)
            assert not await ctx.db.pending_take()
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_premiere_schedule_never_exceeds_wait_deadline(tmp_path):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            ctx.cfg.live_wait_hours = 1
            await add_wait(ctx, user, now[0])
            now[0] += 3500
            ctx.downloader.probe_live.return_value = info(
                {"live_status": "is_upcoming", "release_timestamp": 20000}, live=True
            )
            await live.check_once()
            rows = await ctx.db.live_list(user_id=1)
            assert rows[0]["next_check"] == 4600
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_ready_wait_transfer_rolls_back_and_survives_reopen(tmp_path):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            await add_wait(ctx, user, now[0])
            row = (await ctx.db.live_list(user_id=1))[0]
            await ctx.db._c.execute(
                "CREATE TRIGGER reject_pending BEFORE INSERT ON pending_requests BEGIN SELECT RAISE(ABORT,'fail'); END"
            )
            await ctx.db._c.commit()
            with pytest.raises(Exception):
                await ctx.db.live_claim(row["id"])
            assert len(await ctx.db.live_list(user_id=1)) == 1
            await ctx.db._c.execute("DROP TRIGGER reject_pending")
            await ctx.db._c.commit()
            pending_id = await ctx.db.live_claim(row["id"])
            assert pending_id
            await ctx.db.close()
            await ctx.db.connect(tmp_path / "live.sqlite")
            assert not await ctx.db.live_list(user_id=1)
            recovered = await ctx.db.pending_take()
            assert len(recovered) == 1 and recovered[0]["url"] == URL and recovered[0]["choice"].startswith("a.")
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_transcript_language_menu_fetch_and_srt_use_same_cues(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = setup(tmp_path)
        raw = {
            "language": "de",
            "subtitles": {"en": [{"url": URL + "/subs", "ext": "vtt"}], "de": [{"url": URL + "/de", "ext": "vtt"}]},
        }
        sess = Session(1, URL, info(raw))
        monkeypatch.setattr(tr, "fetch", lambda url, page: AUTO)
        await flow.features.transcript(user, SID, sess, message("video"))
        assert sess.transcript["languages"] == ["en", "de"]
        assert flow.pipe.consume.await_count == 0
        await flow.features.transcript(user, SID, sess, message("video"), "tl", ["0"])
        assert flow.pipe.consume.await_count == 1
        cues = sess.transcript["cues"]
        await flow.features.transcript(user, SID, sess, message("video"), "tx")
        assert flow.pipe.consume.await_count == 2 and sess.transcript["cues"] == cues
        assert ctx.client.send_document.await_args.args[1].name == "transcript.srt"

    asyncio.run(go())


@pytest.mark.parametrize("duration", [10, 601])
def test_uploaded_speech_enabled_caps_cleanup_and_quota(tmp_path, monkeypatch, duration):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.cfg.whisper_model = "tiny"
        monkeypatch.setattr(mt, "probe", AsyncMock(return_value={"duration": duration, "audio": "aac"}))
        monkeypatch.setattr(mt, "process", AsyncMock(return_value=b""))
        monkeypatch.setattr(speech, "transcribe", AsyncMock(return_value=[tr.Cue(0, 2, "Hello world")]))
        sess = UploadSession(1, mt.media_from_message(message("voice")), 10)
        await flow.features.uploaded_transcript(user, SID, sess, message("voice"))
        assert speech.transcribe.await_count == (1 if duration == 10 else 0)
        assert flow.pipe.consume.await_count == (1 if duration == 10 else 0)
        assert not ctx.working_dirs and not list(tmp_path.iterdir()) and ctx.user_jobs.count() == 0
        if duration > 600:
            assert ctx.send_error.await_args.args[1] == "transcript_duration"

    asyncio.run(go())


def test_split_cancel_transfers_cleanup_to_worker(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = setup(tmp_path)
        monkeypatch.setattr(mt, "FFMPEG_SLOT", asyncio.Semaphore(1))
        started, release = asyncio.Event(), asyncio.Event()

        async def download(*args, **kw):
            (kw["job_dir"] / "incomplete").write_bytes(b"partial")
            started.set()
            await release.wait()
            raise UserFacingError("cancelled")

        ctx.downloader.download.side_effect = download
        task = asyncio.create_task(flow.features.split(user, Session(1, URL, chapter_info()), message("video")))
        await started.wait()
        ctx.user_jobs.all()[0].request_cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ctx.working_dirs and mt.FFMPEG_SLOT.locked()
        release.set()
        await asyncio.gather(*ctx._workers, return_exceptions=True)
        await asyncio.sleep(0)
        assert not ctx.working_dirs and not list(tmp_path.iterdir()) and not mt.FFMPEG_SLOT.locked()
        assert flow.pipe.consume.await_count == 0

    asyncio.run(go())


def test_url_speech_uses_real_downloader_signature_and_cleans_source(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.cfg.whisper_model = "tiny"

        async def download(url, choice, *, info, max_bytes, max_height, extra_opts, progress, cancel, job_dir):
            assert extra_opts is None and progress.phase == "starting" and mt.FFMPEG_SLOT.locked()
            source = job_dir / "source.m4a"
            source.write_bytes(b"audio")
            return NS(files=[source])

        ctx.downloader.download.side_effect = download
        flow.features.speech_file = AsyncMock(return_value=[tr.Cue(0, 2, "text")])
        job = ctx.user_jobs.start(user.id, 1, 1)
        try:
            result = await flow.features.speech_url(user, Session(1, URL, info()), info(), job, 10, 1)
            assert result[0].text == "text" and not ctx.working_dirs and not list(tmp_path.iterdir())
        finally:
            ctx.user_jobs.finish(job)

    asyncio.run(go())


@pytest.mark.parametrize("height,cap,expected", [(0, 99999, 0), (0, 720, 720), (2160, 720, 720)])
def test_live_video_preserves_best_and_clamps_to_current_plan(tmp_path, height, cap, expected):
    async def go():
        ctx, flow, user, live, now = await live_context(tmp_path)
        try:
            user.plan.max_height = cap
            choice = Choice(kind="video", height=height, as_document=True, subs=True, sponsorblock=True)
            await ctx.db.live_add(1, 1, URL, choice.token(), None, None, None, "Stream", now[0], 5)
            now[0] += 120
            ctx.downloader.probe_live.return_value = info({"live_status": "not_live", "formats": [{}]})
            await live.check_once()
            await asyncio.gather(*ctx.tasks)
            result = flow.pipe.request.await_args.args[0].choice
            assert result.height == expected and result.as_document and result.subs and result.sponsorblock
        finally:
            await ctx.db.close()

    asyncio.run(go())


@pytest.mark.parametrize("section", ["", "1-3"])
def test_normal_pipeline_sections_share_the_media_cpu_gate(tmp_path, monkeypatch, section):
    async def go():
        ctx, flow, user = setup(tmp_path)
        monkeypatch.setattr(mt, "FFMPEG_SLOT", asyncio.Semaphore(1))
        choice = Choice(kind="audio", section=section)
        req = Req(user, 1, URL, choice)
        job = ctx.user_jobs.start(1, 1, 1)
        run = await flow.pipe._open_run(req, job)
        flow.pipe._try_direct = AsyncMock(return_value=None)
        flow.pipe._deliver = AsyncMock(return_value=[{"file_id": "sent"}])

        async def download(*args, **kw):
            assert mt.FFMPEG_SLOT.locked() == bool(section)
            return NS(total_size=3)

        ctx.downloader.download.side_effect = download
        try:
            result = await flow.pipe._download_and_send(run, URL, info(), "key", choice)
            assert result[0]["file_id"] == "sent" and not mt.FFMPEG_SLOT.locked()
        finally:
            await run.reporter.stop()
            ctx.user_jobs.finish(job)

    asyncio.run(go())
