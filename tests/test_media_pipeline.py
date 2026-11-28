"""Download pipeline: albums and photos, cache, restarts, uploads, search (offline)."""

import asyncio
import gzip
import sqlite3
import subprocess
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import mirrors, photos, spotify
from bot.db import Database
from bot.downloader import Choice, MediaInfo
from bot.errors import UserFacingError
from bot.tg import texts
from bot.tg.ctx import Ctx, UserSettings
from bot.tg.handlers_download import CUT_RANGE_RE, DownloadFlow
from bot.tg.health import Health
from bot.tg.i18n import use_lang
from bot.tg.pipeline import Pipeline, Req

INSTAGRAM_CODE = "ABCde_123"
INSTAGRAM_REEL = f"https://www.instagram.com/reel/{INSTAGRAM_CODE}/"
INSTAGRAM_VIDEO = "https://scontent.cdninstagram.com/reel.mp4?signature=test"


class FakeHttp:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        return self.responses[url]


def page(body):
    return 200, {}, body


def redirect(location, **headers):
    return 302, {"location": location, **headers}, ""


def test_mirror_meta_tags():
    assert mirrors.meta_tags("""
        <META CONTENT=' A &amp; B ' PROPERTY='OG:TITLE'>
        <meta property="og:title" content="Later title">
        <meta name="twitter:player:stream" content="/video?a=1&amp;b=2">
        <meta property="og:description">
        <meta content="missing property and name">
        <meta property="og:site_name" content="">
    """) == {
        "og:title": "A & B",
        "twitter:player:stream": "/video?a=1&b=2",
        "og:site_name": "",
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (INSTAGRAM_REEL, ("reel", INSTAGRAM_CODE)),
        (f"https://instagram.com/example.user/reel/{INSTAGRAM_CODE}/?igsh=abc", ("reel", INSTAGRAM_CODE)),
        (f"https://instagram.com/reels/{INSTAGRAM_CODE}", ("reel", INSTAGRAM_CODE)),
        (f"https://instagram.com/p/{INSTAGRAM_CODE}/", ("p", INSTAGRAM_CODE)),
        (f"https://instagram.com/tv/{INSTAGRAM_CODE}/", ("reel", INSTAGRAM_CODE)),
        (f"https://instagram.com.example.org/reel/{INSTAGRAM_CODE}/", None),
        (f"https://example.org/reel/{INSTAGRAM_CODE}/", None),
        ("https://www.instagram.com/example.user/", None),
    ],
)
def test_instagram_code(url, expected):
    assert mirrors.instagram_code(url) == expected


def test_instagram_video_uses_vxinstagram():
    preview = f"https://vxinstagram.com/reel/{INSTAGRAM_CODE}/"
    offload = f"https://vxinstagram.com/offload/{INSTAGRAM_CODE}/0.mp4"
    http = FakeHttp(
        {
            preview: page(f"""
            <meta property="og:video" content="{offload}">
            <meta property="og:video:width" content="1080">
            <meta property="og:video:height" content="1920">
            <meta property="og:title" content="Example User (@example)">
            <meta property="og:description" content="A &amp; B">
        """),
            offload: redirect(INSTAGRAM_VIDEO),
        }
    )

    info = mirrors.find_video(INSTAGRAM_REEL, http)

    assert http.calls == [preview, offload]
    assert info["extractor_key"] == "Instagram"
    assert info["id"] == INSTAGRAM_CODE
    assert info["title"] == "Example User - A & B"
    assert info["_mirror"] == "vxinstagram.com"
    assert info["formats"][0]["url"] == INSTAGRAM_VIDEO
    assert info["formats"][0]["width"] == 1080
    assert info["formats"][0]["height"] == 1920


def test_instagram_video_falls_back_to_eeinstagram():
    vx = f"https://vxinstagram.com/reel/{INSTAGRAM_CODE}/"
    ee = f"https://eeinstagram.com/reel/{INSTAGRAM_CODE}/"
    offload_path = f"/videos/{INSTAGRAM_CODE}/1?audio=1"
    offload = f"https://eeinstagram.com{offload_path}"
    http = FakeHttp(
        {
            vx: (404, {}, ""),
            ee: page(f'<meta property="og:video" content="{offload_path}">'),
            offload: redirect(INSTAGRAM_VIDEO, **{"x-video-width": "720", "x-video-height": "1280"}),
        }
    )

    info = mirrors.instagram_video(INSTAGRAM_REEL, http)

    assert http.calls == [vx, ee, offload]
    assert info["_mirror"] == "eeinstagram.com"
    assert info["url"] == INSTAGRAM_VIDEO
    assert info["formats"][0]["width"] == 720
    assert info["formats"][0]["height"] == 1280


@pytest.mark.parametrize(
    "location",
    [
        "https://cdninstagram.com.example.org/reel.mp4",
        "http://scontent.cdninstagram.com/reel.mp4",
    ],
)
def test_instagram_video_rejects_unsafe_redirects(location):
    preview = f"https://vxinstagram.com/reel/{INSTAGRAM_CODE}/"
    offload = f"https://vxinstagram.com/offload/{INSTAGRAM_CODE}/0.mp4"
    fallback_previews = [
        f"https://{host}/reel/{INSTAGRAM_CODE}/" for host in ("eeinstagram.com", "uuinstagram.com", "kkinstagram.com")
    ]
    http = FakeHttp(
        {
            preview: page(f'<meta property="og:video" content="{offload}">'),
            offload: redirect(location),
            **dict.fromkeys(fallback_previews, (404, {}, "")),
        }
    )

    assert mirrors.instagram_video(INSTAGRAM_REEL, http) is None
    assert http.calls == [preview, offload, *fallback_previews]


def test_instagram_album_returns_mixed_items_and_stops_at_empty_item():
    base = "https://eeinstagram.com"
    preview = f"{base}/p/{INSTAGRAM_CODE}/"
    video_path = f"{base}/videos/{INSTAGRAM_CODE}"
    image_path = f"{base}/images/{INSTAGRAM_CODE}"
    photo = "https://scontent.fbcdn.net/photo.jpg"
    empty = 200, {"content-length": "0"}, ""
    http = FakeHttp(
        {
            preview: page('<meta name="twitter:title" content="@example">'),
            f"{video_path}/1": empty,
            f"{image_path}/1": redirect(photo),
            f"{video_path}/2": redirect(INSTAGRAM_VIDEO),
            f"{video_path}/3": empty,
            f"{image_path}/3": empty,
        }
    )

    assert mirrors.instagram_album(f"https://instagram.com/p/{INSTAGRAM_CODE}/", http) == (
        INSTAGRAM_CODE,
        "example",
        [(photo, "photo"), (INSTAGRAM_VIDEO, "video")],
    )
    assert http.calls == list(http.responses)


@pytest.mark.parametrize("second_item", [False, True])
def test_instagram_post_video_defers_to_album_when_there_is_a_second_item(second_item):
    base = "https://eeinstagram.com"
    preview = f"{base}/p/{INSTAGRAM_CODE}/"
    offload = f"/videos/{INSTAGRAM_CODE}/1"
    http = FakeHttp(
        {
            f"https://vxinstagram.com/p/{INSTAGRAM_CODE}/": (404, {}, ""),
            preview: page(f'<meta property="og:video" content="{offload}">'),
            base + offload: redirect(INSTAGRAM_VIDEO),
            f"{base}/videos/{INSTAGRAM_CODE}/2": (200, {}, ""),
            f"{base}/images/{INSTAGRAM_CODE}/2": (
                redirect("https://scontent.fbcdn.net/photo.jpg") if second_item else (200, {}, "")
            ),
        }
    )

    info = mirrors.instagram_video(f"https://instagram.com/p/{INSTAGRAM_CODE}/", http)

    assert (info is None) == second_item
    assert http.calls == list(http.responses)


@pytest.mark.parametrize("short", [False, True])
def test_tiktok_video_resolves_post_and_short_link(short):
    vid = "1234567890123456789"
    path = f"/@example/video/{vid}"
    canonical = f"https://www.tiktok.com{path}"
    short_url = "https://vm.tiktok.com/ZGdXfFLoE/"
    proxy = f"https://www.tnktok.com/generate/video/{vid}.mp4"
    http = FakeHttp(
        {
            **({short_url: redirect(canonical)} if short else {}),
            f"https://www.tnktok.com{path}": page(f'<meta property="og:video:secure_url" content="{proxy}">'),
        }
    )

    info = mirrors.tiktok_video(short_url if short else canonical, http)

    assert http.calls == list(http.responses)
    assert info["extractor_key"] == "TikTok"
    assert info["id"] == vid
    assert info["webpage_url"] == canonical
    assert info["url"] == proxy
    assert info["_mirror"] == "tnktok.com"


def test_reddit_video_reads_proxied_media_and_post_id():
    path = "/r/videos/comments/abc123/sample/"
    preview = f"https://vxreddit.com{path}"
    proxy = "https://vxreddit.com/video/abc123.mp4"
    http = FakeHttp(
        {
            preview: page(f"""
            <meta property="og:video" content="{proxy}">
            <meta property="og:title" content="Example &amp; test">
            <meta property="og:video:width" content="480">
        """),
        }
    )

    info = mirrors.reddit_video(f"https://www.reddit.com{path}", http)

    assert http.calls == [preview]
    assert info["extractor_key"] == "Reddit"
    assert info["id"] == "abc123"
    assert info["title"] == "Example & test"
    assert info["url"] == proxy
    assert info["formats"][0]["width"] == 480


def make_ctx(**settings):
    cfg = dict(max_concurrent_jobs=2, flood_ungranted=3, flood_window=10, restart_wait_seconds=1)
    cfg.update(settings)
    return Ctx(SimpleNamespace(**cfg), None, None, None)


def test_clip_range_validation_keeps_wait_until_valid():
    async def go():
        ctx = make_ctx()
        ctx.send = AsyncMock()
        flow = DownloadFlow(ctx)
        flow.pipe.request = AsyncMock()
        user = SimpleNamespace(id=10, settings=UserSettings(), plan=SimpleNamespace())
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        ctx.set_cut_wait(user.id, url, "audio", 12)

        assert not CUT_RANGE_RE.fullmatch("play from here")
        assert CUT_RANGE_RE.fullmatch("2:45-1:30")
        await flow.cut_reply(user, 10, ctx.get_cut_wait(user.id), "2:45-1:30", 13)
        assert ctx.get_cut_wait(user.id) == (url, "audio", 12)
        ctx.send.assert_awaited_once_with(10, texts.CUT_BAD_RANGE, None, 13)
        flow.pipe.request.assert_not_awaited()

        assert CUT_RANGE_RE.fullmatch("1:30 to 2:45")
        await flow.cut_reply(user, 10, ctx.get_cut_wait(user.id), "1:30 to 2:45", 14)
        assert ctx.get_cut_wait(user.id) is None
        req = flow.pipe.request.await_args.args[0]
        assert (req.url, req.choice.kind, req.choice.section, req.reply_to) == (url, "audio", "90-165", 14)

    asyncio.run(go())


def test_drain_waits_for_existing_jobs():
    async def go():
        ctx = make_ctx()
        ctx.send = AsyncMock()
        job = ctx.user_jobs.start(10, 10, 1)
        task = asyncio.create_task(ctx.drain())
        await asyncio.sleep(0)
        assert ctx.draining and not task.done()
        ctx.user_jobs.finish(job)

        assert await task == 0
        assert not job.cancel.is_set()
        ctx.send.assert_not_awaited()

    asyncio.run(go())


def test_drain_cancels_timed_out_jobs_and_only_notifies_visible_jobs():
    async def go():
        ctx = make_ctx()
        ctx.send = AsyncMock()
        visible = ctx.user_jobs.start(10, 10, 1)
        visible.lang = "nl"
        quiet = ctx.user_jobs.start(11, 11, 1)
        quiet.quiet = True

        assert await ctx.drain(max_wait=0) == 2
        assert visible.cancel.is_set() and quiet.cancel.is_set()
        with use_lang("nl"):
            ctx.send.assert_awaited_once_with(10, texts.error_text("interrupted"))

    asyncio.run(go())


def test_request_while_draining_serves_cache_and_refuses_new_jobs(tmp_path):
    async def go():
        ctx = make_ctx(count_cached_for_free=True)
        ctx.draining = True
        ctx.send_error = AsyncMock()
        ctx.db = Database()
        ctx.downloader = SimpleNamespace(
            quick_id=lambda url: "youtube:abcdefghijk",
            make_key=lambda base, choice: f"{base}|{choice.token()}",
            extract=AsyncMock(),
        )
        await ctx.db.connect(tmp_path / "bot.db")
        try:
            pipe = Pipeline(ctx)
            pipe.send_cached = AsyncMock(return_value=[90])
            plan = SimpleNamespace(has_access=True, daily_limit=0, allow_any_filetype=True, max_jobs=3)
            user = SimpleNamespace(id=10, plan=plan, lang="en")
            await ctx.db.upsert_user(user.id, "example", "Example")
            req = Req(user, 10, "https://www.youtube.com/watch?v=abcdefghijk", Choice(kind="video", height=1080))
            assert not await pipe.request(req)
            assert ctx.send_error.await_args.args == (10, "restarting_resume")
            assert ctx.send_error.await_args.kwargs.get("markup") is None
            saved = await ctx.db.pending_take()
            assert [(r["user_id"], r["url"], r["choice"]) for r in saved] == [(10, req.url, req.choice.token())]

            key, _ = pipe.key_for("youtube:abcdefghijk", req.choice)
            await ctx.db.cache_put(key, [{"file_id": "cached", "type": "video"}], "Test", 1)
            ctx.send_error.reset_mock()
            assert await pipe.request(req)
            pipe.send_cached.assert_awaited_once()
            ctx.send_error.assert_not_awaited()
            ctx.downloader.extract.assert_not_awaited()
            assert ctx.user_jobs.count() == 0
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_backup_produces_readable_sqlite_snapshot(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "live.db")
        try:
            await db.upsert_user(10, "example", "Example")
            snapshot = tmp_path / "snapshot.db"
            await db.backup_to(snapshot)
            await db.upsert_user(11, "later", "Later")

            with sqlite3.connect(snapshot) as copy:
                assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                assert copy.execute("SELECT id FROM users").fetchall() == [(10,)]
        finally:
            await db.close()

    asyncio.run(go())


def test_simultaneous_backups_use_distinct_files(tmp_path):
    async def go():
        ctx = make_ctx(data_dir=tmp_path, admin_ids={10, 11}, brand="Fetchling")
        ctx.db = Database()
        await ctx.db.connect(tmp_path / "live.db")
        try:
            sends = {}
            ready = asyncio.Event()

            async def send_document(target, filename, **kwargs):
                sends[target] = Path(filename)
                if len(sends) == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 3)
                with gzip.open(filename, "rb") as archive:
                    assert archive.read(16) == b"SQLite format 3\0"

            ctx.client = SimpleNamespace(send_document=send_document)
            health = Health(ctx)
            assert await asyncio.gather(health.backup_once(), health.backup_once(11)) == [True, True]
            assert sends[10] != sends[11]
            assert all(not path.exists() for path in sends.values())
        finally:
            await ctx.db.close()

    asyncio.run(go())


def media_info(url, *, entries=None):
    return MediaInfo(
        url,
        url,
        "Instagram",
        INSTAGRAM_CODE,
        "Test",
        None,
        None,
        None,
        False,
        entries is not None,
        entries or [],
        [],
        True,
        {},
        {},
    )


@asynccontextmanager
async def open_pipeline(tmp_path, *, quick_id=None, **cfg):
    ctx = make_ctx(
        downloads_dir=tmp_path / "jobs",
        direct_send=False,
        playlist_max_items=10,
        playlist_video_delay=0,
        count_cached_for_free=True,
        **cfg,
    )
    ctx.send = AsyncMock(return_value=None)
    ctx.send_error = AsyncMock()
    ctx.db = Database()
    ctx.downloader = SimpleNamespace(
        quick_id=lambda _url: quick_id,
        make_key=lambda b, c: f"{b}|{c.token()}",
        extract=AsyncMock(),
        download=AsyncMock(),
        cleanup=photos.cleanup,
    )
    await ctx.db.connect(tmp_path / "bot.db")
    try:
        await ctx.db.upsert_user(10, None, None)
        yield ctx, Pipeline(ctx)
    finally:
        await ctx.db.close()


def media_user(**plan_changes):
    plan = dict(
        has_access=True,
        allow_any_filetype=True,
        max_jobs=3,
        daily_limit=0,
        priority=1,
        max_bytes=100000,
        max_height=99999,
        playlists=True,
        is_admin=False,
    )
    plan.update(plan_changes)
    return SimpleNamespace(id=10, plan=SimpleNamespace(**plan), settings=UserSettings(), lang="en")


@pytest.mark.parametrize("resolved", [True, False])
def test_playlist_does_not_count_a_blocked_cache_item(tmp_path, resolved):
    async def go():
        url = INSTAGRAM_REEL
        info = media_info(url)
        async with open_pipeline(tmp_path, quick_id=info.base_key if resolved else None) as (ctx, pipe):
            user = media_user(allow_any_filetype=False)
            req = Req(user, user.id, url, Choice(kind="video", height=1080))
            key, _ = pipe.key_for(info.base_key, req.choice)
            await ctx.db.cache_put(key, [{"type": "document", "file_id": "blocked", "ext": ".exe"}], "Test", 1)
            ctx.downloader.extract.return_value = info
            await pipe.run_playlist(req, media_info(url, entries=[{"url": url}]))
            ctx.send_error.assert_awaited_once_with(user.id, "filetype", reply_to=None)
            assert ctx.downloader.extract.await_count == int(not resolved)
            ctx.downloader.download.assert_not_awaited()
            assert "Sent: <b>0</b>" in ctx.send.await_args.args[1]
            assert "Skipped: <b>1</b>" in ctx.send.await_args.args[1]
            assert await ctx.db.get_usage_today(user.id) == 0

    asyncio.run(go())


def test_album_cache_skips_extraction_during_drain_and_evicts_stale_refs(tmp_path):
    async def go():
        async with open_pipeline(tmp_path, quick_id="instagram:other") as (ctx, pipe):
            url = f"https://www.instagram.com/p/{INSTAGRAM_CODE}/"
            user = media_user(daily_limit=1)
            req = Req(user, user.id, url, Choice(kind="video"))
            key = f"photos:instagram:{INSTAGRAM_CODE}"
            stale = f"{key}-legacy"
            entry = {"file_id": "valid", "type": "photo", "album": True, "title": "Pictures"}
            await ctx.db.alias_put(url, stale)
            await ctx.db.cache_put(stale, [{**entry, "file_id": "old"}], "Pictures", 1)
            await ctx.db.cache_put(key, [entry], "Pictures", 1)
            pipe.send_cached = AsyncMock(side_effect=[None, [91]])
            ctx.draining = True
            assert await pipe.request(req)
            assert await ctx.db.cache_get(stale) is None
            assert pipe.send_cached.await_count == 2
            assert pipe.send_cached.await_args.args[2] is None
            history, _ = await ctx.db.history_page(user.id, 0, 8)
            row = await ctx.db.history_get(user.id, history[0]["id"])
            assert (row["kind"], row["key"]) == ("photo", key)
            assert await ctx.db.get_usage_today(user.id) == 1
            assert not await pipe.request(req)
            ctx.send_error.assert_awaited_once()
            assert ctx.send_error.await_args.args[1] == "quota"
            ctx.downloader.extract.assert_not_awaited()

    asyncio.run(go())


@pytest.mark.parametrize("choice", [Choice(kind="audio"), Choice(kind="video", section="1-2")])
def test_cached_album_does_not_preempt_normal_video_transform(tmp_path, choice):
    async def go():
        async with open_pipeline(tmp_path) as (ctx, pipe):
            url = INSTAGRAM_REEL
            user = media_user()
            key = f"photos:instagram:{INSTAGRAM_CODE}"
            await ctx.db.cache_put(key, [{"file_id": "valid", "type": "photo", "album": True}], "Pictures", 1)
            await ctx.db.alias_put(url, key)
            ctx.downloader.extract.return_value = media_info(url)
            pipe._obtain_and_deliver = AsyncMock(return_value="sent")
            pipe.send_cached = AsyncMock()
            assert await pipe.request(Req(user, user.id, url, choice))
            ctx.downloader.extract.assert_awaited_once_with(url)
            assert pipe._obtain_and_deliver.await_args.args[-1] == choice
            pipe.send_cached.assert_not_awaited()

    asyncio.run(go())


@pytest.mark.parametrize(
    ("choice", "opts", "error"),
    [
        (Choice(kind="audio"), None, "unsupported"),
        (Choice(kind="video", section="1-2"), None, "unsupported"),
        (Choice(kind="video"), {"noplaylist": True}, "bad_args"),
        (Choice(kind="video", as_document=True), None, None),
    ],
)
def test_fresh_album_respects_transform_and_document_requests(tmp_path, choice, opts, error):
    async def go():
        async with open_pipeline(tmp_path) as (ctx, pipe):
            user = media_user()
            req = Req(user, user.id, INSTAGRAM_REEL, choice, extra_opts=opts)
            key = f"photos:instagram:{INSTAGRAM_CODE}"
            ctx.downloader.extract.side_effect = UserFacingError("unsupported")
            p = tmp_path / "slide.jpg"
            p.write_bytes(b"fake")
            fetcher = pipe._photo_fetcher = SimpleNamespace(
                fetch=AsyncMock(return_value=photos.Album(key, "Test", [(p, "photo")]))
            )
            pipe._send_album = AsyncMock(return_value=([91], [{"file_id": "doc", "type": "document", "album": True}]))
            assert await pipe.request(req) is (error is None)
            fetcher.fetch.assert_awaited_once()
            if error:
                pipe._send_album.assert_not_awaited()
                assert ctx.send_error.await_args.args[1] == error
                assert await ctx.db.cache_get(key + ":doc") is None
            else:
                assert pipe._send_album.await_args.args[1] == [(p, "document")]
                assert await ctx.db.cache_get(key) is None
                assert (await ctx.db.cache_get(key + ":doc"))[0]["type"] == "document"
                assert await ctx.db.alias_get(req.url) == key

    asyncio.run(go())


def test_instagram_album_fails_over_when_the_second_item_probe_fails():
    a, b = "https://eeinstagram.com", "https://uuinstagram.com"
    post = f"/p/{INSTAGRAM_CODE}/"
    videos, images = f"/videos/{INSTAGRAM_CODE}", f"/images/{INSTAGRAM_CODE}"
    photo = "https://scontent.fbcdn.net/first.jpg"
    empty = 200, {"content-length": "0"}, ""
    replies = {
        a + post: page("first provider"),
        a + videos + "/1": redirect(INSTAGRAM_VIDEO),
        a + videos + "/2": (503, {}, ""),
        b + post: page("second provider"),
        b + videos + "/1": empty,
        b + images + "/1": redirect(photo),
        b + videos + "/2": redirect(INSTAGRAM_VIDEO),
        b + videos + "/3": empty,
        b + images + "/3": empty,
    }
    assert mirrors.instagram_album("https://instagram.com" + post, FakeHttp(replies))[2] == [
        (photo, "photo"),
        (INSTAGRAM_VIDEO, "video"),
    ]
    with pytest.raises(mirrors.IncompleteInstagramAlbum):
        mirrors.instagram_album("https://instagram.com" + post, FakeHttp({**replies, b + post: (404, {}, "")}))


def test_instagram_video_does_not_assume_single_slide_after_probe_timeout():
    post = f"/p/{INSTAGRAM_CODE}/"
    offload = f"https://vxinstagram.com/offload/{INSTAGRAM_CODE}/0.mp4"

    def http(url):
        if url == "https://vxinstagram.com" + post:
            return page(f'<meta property="og:video" content="{offload}">')
        if url == offload:
            return redirect(INSTAGRAM_VIDEO)
        if url.endswith("/2"):
            raise TimeoutError("second-slide lookup timed out")
        return 404, {}, ""

    assert mirrors.instagram_video("https://instagram.com" + post, http) is None


def test_failed_album_item_does_not_return_a_partial_album(tmp_path, monkeypatch):
    first = tmp_path / "001.jpg"
    first.write_bytes(b"first slide")
    fetcher = photos.PhotoFetcher(None)
    monkeypatch.setattr(
        mirrors,
        "instagram_album",
        lambda _url: (
            INSTAGRAM_CODE,
            "Test",
            [("https://example.com/one", "photo"), ("https://example.com/two", "photo")],
        ),
    )
    monkeypatch.setattr(fetcher, "_session", lambda: None)
    download = Mock(side_effect=[first, None])
    monkeypatch.setattr(fetcher, "_download", download)
    embed = Mock()
    monkeypatch.setattr(fetcher, "_from_instagram_embed", embed)
    assert fetcher.fetch_sync(INSTAGRAM_REEL, tmp_path, 0, threading.Event()) is None
    assert download.call_count == 2
    embed.assert_not_called()


@pytest.mark.parametrize("timed_out", [False, True])
def test_failed_gallery_process_does_not_return_a_partial_album(tmp_path, monkeypatch, timed_out):
    proc = Mock()
    proc.poll.return_value = None if timed_out else 1
    proc.wait.return_value = -9 if timed_out else 1

    def start(cmd, *, stderr, **_kwargs):
        assert stderr != subprocess.PIPE
        folder = Path(cmd[cmd.index("-D") + 1])
        (folder / "001.jpg").write_bytes(b"partial")
        return proc

    monkeypatch.setattr(photos.subprocess, "Popen", start)
    monkeypatch.setattr(photos, "GALLERY_DL_TIMEOUT", 0)
    fetcher = photos.PhotoFetcher(None)
    assert fetcher.fetch_sync("https://www.tiktok.com/@someone/photo/123456", tmp_path, 0, threading.Event()) is None
    proc.wait.assert_called_once()
    assert proc.kill.call_count == int(timed_out)


def test_drain_closes_cache_delivery_admission_during_preflight(tmp_path):
    async def go():
        async with open_pipeline(tmp_path, quick_id="instagram:test") as (ctx, pipe):
            req = Req(media_user(), 10, INSTAGRAM_REEL, Choice(kind="video"))
            reading = asyncio.Event()
            resume = asyncio.Event()

            async def cache_get(_key):
                reading.set()
                await resume.wait()
                return [{"file_id": "valid", "type": "video"}]

            ctx.db.cache_get = cache_get
            pipe.send_cached = AsyncMock()
            request = asyncio.create_task(pipe.request(req))
            await asyncio.wait_for(reading.wait(), 1)
            assert await ctx.drain() == 0
            resume.set()
            assert not await asyncio.wait_for(request, 1)
            pipe.send_cached.assert_not_awaited()
            ctx.send_error.assert_awaited_once_with(10, "restarting_resume", reply_to=None)

    asyncio.run(go())


def test_drain_waits_for_an_active_cached_delivery(tmp_path):
    async def go():
        async with open_pipeline(tmp_path, quick_id="instagram:test") as (ctx, pipe):
            req = Req(media_user(), 10, INSTAGRAM_REEL, Choice(kind="video"))
            key, _ = pipe.key_for("instagram:test", req.choice)
            await ctx.db.cache_put(key, [{"file_id": "valid", "type": "video"}], "Test", 1)
            sending = asyncio.Event()
            resume = asyncio.Event()

            async def send(*_args, **_kw):
                sending.set()
                await resume.wait()
                return [99]

            pipe.send_cached = send
            request = asyncio.create_task(pipe.request(req))
            await asyncio.wait_for(sending.wait(), 1)
            drain = asyncio.create_task(ctx.drain())
            await asyncio.sleep(0)
            assert ctx.draining and not drain.done()
            resume.set()
            assert await request
            assert await drain == 0

    asyncio.run(go())


@pytest.mark.parametrize("photo", [False, True])
def test_download_timeout_leaves_work_dir_until_thread_returns(tmp_path, monkeypatch, photo):
    async def go():
        async with open_pipeline(tmp_path) as (ctx, pipe):
            monkeypatch.setattr("bot.tg.pipeline.DOWNLOAD_TIMEOUT", 0.15)
            started, returned = asyncio.Event(), asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()
            seen = []

            def write(job_dir, cancel):
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "partial").write_bytes(b"partial")
                seen.append((job_dir, cancel))
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
                (job_dir / "finished").write_bytes(b"still writable")
                loop.call_soon_threadsafe(returned.set)

            async def worker(*_args, job_dir, cancel, **_kwargs):
                await asyncio.to_thread(write, job_dir, cancel)

            info = media_info(INSTAGRAM_REEL)
            if photo:
                ctx.downloader.extract.side_effect = UserFacingError("unsupported")

                async def fetch(url, job_dir, *, cancel, **kwargs):
                    return await worker(url, job_dir=job_dir, cancel=cancel, **kwargs)

                pipe._photo_fetcher = SimpleNamespace(fetch=fetch)
                info = None
            else:
                ctx.downloader.download = worker
            req = Req(media_user(), 10, INSTAGRAM_REEL, Choice(kind="video"), info=info)
            request = asyncio.create_task(pipe.request(req))
            try:
                await asyncio.wait_for(started.wait(), 1)
                assert not await asyncio.wait_for(request, 1)
                job_dir, cancel = seen[0]
                assert cancel.is_set() and job_dir.is_dir()
                assert job_dir in ctx.working_dirs
                assert ctx.scheduler.running == 1
                assert ctx.active_work() > 0
            finally:
                release.set()
            await asyncio.wait_for(returned.wait(), 1)
            assert await ctx.drain() == 0
            assert not job_dir.exists()
            assert ctx.scheduler.running == 0

    asyncio.run(go())


def test_follower_cancellation_does_not_cancel_shared_producer(tmp_path):
    async def go():
        async with open_pipeline(tmp_path) as (ctx, pipe):
            info = media_info(INSTAGRAM_REEL)
            leader_started = asyncio.Event()
            follower_joined = asyncio.Event()
            release = asyncio.Event()
            leader_job = None

            async def send(run, *_args):
                nonlocal leader_job
                leader_job = run.job
                leader_started.set()
                await release.wait()
                assert not leader_job.cancel.is_set()
                return [{"file_id": "sent"}]

            async def waiting(run):
                await show_waiting(run)
                follower_joined.set()

            show_waiting = pipe._show_waiting
            pipe._show_waiting = waiting
            pipe._download_and_send = send
            leader = asyncio.create_task(
                pipe.request(Req(media_user(), 10, INSTAGRAM_REEL, Choice(kind="video"), info=info))
            )
            await asyncio.wait_for(leader_started.wait(), 1)
            other = media_user()
            other.id = 11
            follower = asyncio.create_task(
                pipe.request(Req(other, 11, INSTAGRAM_REEL, Choice(kind="video"), info=info))
            )
            await asyncio.wait_for(follower_joined.wait(), 1)
            assert ctx.user_jobs.cancel_user(11) == 1
            with pytest.raises(asyncio.CancelledError):
                await follower
            assert not leader.done() and not leader_job.cancel.is_set()
            release.set()
            assert await leader

    asyncio.run(go())


def test_restart_watcher_signals_before_a_stalled_telegram_alert(tmp_path, monkeypatch):
    async def go():
        ctx = make_ctx(data_dir=tmp_path)
        health = Health(ctx)
        alert_started = asyncio.Event()

        async def alert(_text):
            alert_started.set()
            await asyncio.Event().wait()

        health.alert = alert
        monkeypatch.setattr("bot.tg.health.RESTART_POLL", 0)
        flag = tmp_path / "restart.request"
        flag.write_text('{"old": "one", "new": "two"}', encoding="utf-8")
        await asyncio.wait_for(health.restart_watch(), 1)
        assert not flag.exists()
        assert ctx.restart_requested.is_set()
        await asyncio.wait_for(alert_started.wait(), 1)
        for task in list(ctx.tasks):
            task.cancel()
        await asyncio.gather(*ctx.tasks, return_exceptions=True)

    asyncio.run(go())


def test_shutdown_is_bounded_with_a_retained_worker(tmp_path, monkeypatch):
    from bot import __main__ as main

    class ExitRequested(Exception):
        pass

    async def go():
        ctx = make_ctx(
            restart_wait_seconds=0, downloads_dir=tmp_path / "jobs", data_dir=tmp_path, cookies_dir=tmp_path / "unused"
        )
        ctx.db = SimpleNamespace(connect=AsyncMock(), close=AsyncMock())
        ctx.downloader = SimpleNamespace(version="test", close=Mock())
        worker_started = asyncio.Event()
        never = asyncio.Event()

        async def stuck_worker():
            worker_started.set()
            await never.wait()

        async def idle():
            await worker_started.wait()

        async def start():
            ctx.spawn(ctx.wait_for_worker(stuck_worker(), 60), "test-worker")

        async def stop():
            await never.wait()

        def exit_process(code):
            assert code == 0
            raise ExitRequested

        monkeypatch.setattr(main, "load_settings", lambda: ctx.cfg)
        monkeypatch.setattr(main, "setup_logging", Mock())
        monkeypatch.setattr(main, "Database", lambda: ctx.db)
        monkeypatch.setattr(main, "CookieManager", Mock())
        monkeypatch.setattr(main, "Downloader", lambda *_args: ctx.downloader)
        monkeypatch.setattr(main, "build_app", lambda *_args: SimpleNamespace(ctx=ctx, start=start, stop=stop))
        monkeypatch.setattr(main, "idle", idle)
        monkeypatch.setattr(main, "SHUTDOWN_TIMEOUT", 0.01)
        monkeypatch.setattr(main.os, "_exit", exit_process)
        with pytest.raises(ExitRequested):
            await asyncio.wait_for(main.amain(), 1)
        assert ctx.drain_finished and ctx.active_work() > 0

    asyncio.run(go())


def test_playlist_backoff_ends_with_interrupted_summary(tmp_path):
    async def go():
        async with open_pipeline(tmp_path) as (ctx, pipe):
            url = INSTAGRAM_REEL
            req = Req(media_user(), 10, url, Choice(kind="video"))
            paused = asyncio.Event()
            pause = pipe._pause

            async def observe_pause(*args):
                paused.set()
                return await pause(*args)

            pipe._pause = observe_pause
            pipe._playlist_item = AsyncMock(side_effect=[("sent", False), ("rate_limited", True)])
            playlist = media_info(url, entries=[{"url": url}, {"url": url}])
            run = asyncio.create_task(pipe.run_playlist(req, playlist))
            await asyncio.wait_for(paused.wait(), 1)
            assert await ctx.drain() == 0
            await run
            assert pipe._playlist_item.await_count == 2
            summary = ctx.send.await_args.args[1]
            assert "Sent: <b>1</b>" in summary
            assert texts.error_text("interrupted") in summary

    asyncio.run(go())


def test_two_upload_leases_survive_retirement_until_last_release():
    from bot.tg.fastclient import FastClient

    async def go():
        client = FastClient("test", in_memory=True, upload_connections=2)
        sessions = [SimpleNamespace(stop=AsyncMock()) for _ in range(4)]
        client.get_session = AsyncMock(side_effect=sessions)
        ready, release = asyncio.Event(), asyncio.Event()

        async def borrower():
            async with client._upload_sessions(1) as pool:
                assert pool == sessions[:2]
                ready.set()
                await release.wait()
                for session in pool:
                    session.stop.assert_not_awaited()

        uploading = asyncio.create_task(borrower())
        await asyncio.wait_for(ready.wait(), 1)
        with pytest.raises(RuntimeError):
            async with client._upload_sessions(1) as pool:
                assert pool == sessions[:2]
                raise RuntimeError("part rejected")
        async with client._upload_sessions(1) as pool:
            assert pool == sessions[2:]
        release.set()
        await uploading
        for session in sessions[:2]:
            session.stop.assert_awaited_once()
        await client._close_upload_sessions()
        for session in sessions:
            session.stop.assert_awaited_once()

    asyncio.run(go())


def test_parallel_follows_enforce_the_cap_after_extract(tmp_path):
    from bot.tg.subscriptions import Subscriptions

    async def go():
        async with open_pipeline(tmp_path, subs_enabled=True, subs_max_per_user=1, subs_check_minutes=15) as (
            ctx,
            pipe,
        ):
            subs = Subscriptions(ctx, pipe)
            user = media_user()
            urls = ["https://www.youtube.com/@testone", "https://www.youtube.com/@testtwo"]
            entered = asyncio.Event()
            requests = []

            async def extract(url):
                requests.append(url)
                if len(requests) == 2:
                    entered.set()
                await asyncio.wait_for(entered.wait(), 1)
                return media_info(url, entries=[{"id": "old"}])

            ctx.downloader.extract = extract
            results = await asyncio.gather(
                *(subs.follow(user, url, media_info(url, entries=[]), "video") for url in urls)
            )
            assert results.count(texts.follow_limit(1)) == 1
            assert results.count(texts.follow_ok("Test", "video", 15)) == 1
            (only,) = await ctx.db.sub_list(user.id)
            assert await subs.follow(user, only["feed_url"], media_info(only["feed_url"], entries=[]), "video") == (
                texts.follow_already()
            )
            user.plan.is_admin = True
            other = next(url for url in urls if not only["feed_url"].startswith(url + "/"))
            assert await subs.follow(user, other, media_info(other, entries=[]), "video") == (
                texts.follow_ok("Test", "video", 15)
            )
            assert await ctx.db.sub_count(user.id) == 2

    asyncio.run(go())


@pytest.mark.parametrize(
    ("title", "artist", "wrong"),
    [
        ("The", "The Example Band", "The Example Band - Different Song"),
        ("X", "Example Band", "Example Band - Song X"),
    ],
)
def test_spotify_stopword_titles_require_song_title_evidence(title, artist, wrong, monkeypatch):
    monkeypatch.setattr(spotify, "_music_search", lambda query: [])

    async def go():
        track = spotify.Track(title, [artist], 180000)
        downloader = SimpleNamespace(
            search=AsyncMock(
                return_value=[
                    {"title": wrong, "uploader": artist + " - Topic", "duration": 180, "url": "wrong"},
                ]
            )
        )
        assert await spotify.find_match(downloader, track) is None
        downloader.search.return_value.append(
            {"title": f"{artist} - {title} (Official Video)", "uploader": artist, "duration": 180, "url": "right"}
        )
        assert await spotify.find_match(downloader, track) == "right"
        assert spotify.score(spotify.Track("", [artist], 180000), wrong, artist + " - Topic", 180) == 0

    asyncio.run(go())


def test_draining_blocks_new_ask_spotify_and_search_extractions(tmp_path, monkeypatch):
    async def go():
        async with open_pipeline(tmp_path) as (ctx, pipe):
            flow = DownloadFlow(ctx, pipe)
            user = media_user()
            ctx.draining = True
            ctx.downloader.search = AsyncMock()
            fetch = Mock()
            monkeypatch.setattr(spotify, "fetch", fetch)
            await flow.ask_card(user, 10, INSTAGRAM_REEL, None)
            await flow.search(user, 10, "anything", None)
            await flow.spotify_link(user, 10, "https://open.spotify.com/track/test", None)
            assert ctx.send_error.await_count == 3
            assert all(c.args == (10, "restarting") for c in ctx.send_error.await_args_list)
            ctx.downloader.extract.assert_not_awaited()
            ctx.downloader.search.assert_not_awaited()
            fetch.assert_not_called()

    asyncio.run(go())
