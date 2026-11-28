"""Apple Music links, menu buttons, requests saved across a restart, owner /grant /revoke /users, cookie tips."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import applemusic, spotify
from bot.db import Database
from bot.downloader import Choice
from bot.errors import UserFacingError
from bot.tg import handlers_admin as owner
from bot.tg import keyboards as kb
from bot.tg import texts
from bot.tg.ctx import Ctx, UserSettings
from bot.tg.pipeline import Req

# --------------------------------------------------------------------------- Apple Music


def apple_page(tracks, header="HIT SONGS ENGLISH"):
    items = [
        {
            "id": f"track-lockup - {i}",
            "title": t,
            "duration": 200000 + i,
            "subtitleLinks": [{"title": a} for a in artists] if artists else None,
            "artistName": ", ".join(artists or ["Solo"]),
            "contentDescriptor": {"kind": "song", "identifiers": {"storeAdamID": str(1000000 + i)}},
        }
        for i, (t, artists) in enumerate(tracks, 1)
    ]
    data = {
        "data": [
            {
                "data": {
                    "sections": [
                        {
                            "itemKind": "containerDetailHeaderLockup",
                            "items": [
                                {
                                    "title": header,
                                    "artwork": {"dictionary": {"url": "https://is1-ssl.mzstatic.com/x/{w}x{h}{c}.{f}"}},
                                }
                            ],
                        },
                        {"itemKind": "trackLockup", "items": items},
                        {"itemKind": "squareLockup", "items": [{"title": "More"}]},
                    ]
                }
            }
        ]
    }
    return f'<html><script type="application/json" id="serialized-server-data">{json.dumps(data)}</script></html>'


PLAYLIST = "https://music.apple.com/in/playlist/hit-songs-english/pl.4b4095a6c44e4810a1546c36119a97ae"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (PLAYLIST, ("playlist", "pl.4b4095a6c44e4810a1546c36119a97ae", "in", None)),
        ("https://music.apple.com/playlist/pl.u-abc123", ("playlist", "pl.u-abc123", "us", None)),
        ("https://music.apple.com/us/album/after-hours/1499378108", ("album", "1499378108", "us", None)),
        (
            "https://music.apple.com/us/album/blinding-lights/1499378108?i=1499378115",
            ("song", "1499378115", "us", "1499378115"),
        ),
        ("https://music.apple.com/us/song/blinding-lights/1499378115", ("song", "1499378115", "us", None)),
        ("music.apple.com/gb/album/x/1499378108", ("album", "1499378108", "gb", None)),
        ("https://music.apple.com/us/artist/the-weeknd/479756766", None),
        ("https://music.apple.com.evil.example/us/album/x/1499378108", None),
        ("https://example.com/us/album/x/1499378108", None),
        ("https://music.apple.com/us/playlist/x/not-a-playlist", None),
    ],
)
def test_apple_url_parsing(url, expected):
    assert applemusic.parse_url(url) == expected
    assert spotify.is_spotify_url(url) == (expected is not None)


def test_apple_playlist_page_parses_tracks_and_artists():
    coll = applemusic.parse_page(
        apple_page([("All The Stars", ["Kendrick Lamar", "SZA"]), ("Believer", None)]), "playlist", "pl.x"
    )
    assert coll.title == "HIT SONGS ENGLISH"
    assert coll.cover == "https://is1-ssl.mzstatic.com/x/600x600bb.jpg"
    first, second = coll.tracks
    assert (first.title, first.artists, first.duration_ms, first.id, first.src) == (
        "All The Stars",
        ["Kendrick Lamar", "SZA"],
        200001,
        "apple:1000001",
        "apple",
    )
    assert second.artists == ["Solo"] and first.url == ""  # an Apple track has no Spotify link
    assert first.digest() != spotify.Track("All The Stars", ["Kendrick Lamar"], 0, None, "x" * 22).digest()


def test_apple_album_marks_album_name():
    coll = applemusic.parse_page(apple_page([("Alone Again", ["The Weeknd"])], header="After Hours"), "album", "1")
    assert coll.tracks[0].album == "After Hours"


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html>no data</html>",
        '<script id="serialized-server-data">not json</script>',
        '<script id="serialized-server-data">{"data": []}</script>',
    ],
)
def test_apple_layout_change_is_a_generic_error(html):
    with pytest.raises(UserFacingError) as exc:
        applemusic.parse_page(html, "playlist", "pl.x")
    assert exc.value.code == "generic"


def test_apple_fetch_uses_page_for_playlists_and_lookup_for_songs():
    calls = []

    def get(url):
        calls.append(url)
        if "itunes.apple.com" in url:
            return json.dumps(
                {
                    "results": [
                        {
                            "wrapperType": "track",
                            "trackName": "Blinding Lights",
                            "artistName": "The Weeknd",
                            "trackTimeMillis": 200040,
                            "collectionName": "After Hours",
                        }
                    ]
                }
            )
        return apple_page([("Believer", ["Imagine Dragons"])])

    assert applemusic.fetch(PLAYLIST, get).tracks[0].title == "Believer"
    assert calls[-1] == "https://music.apple.com/in/playlist/pl.4b4095a6c44e4810a1546c36119a97ae"
    song = applemusic.fetch("https://music.apple.com/us/album/x/1499378108?i=1499378115", get)
    assert calls[-1] == "https://itunes.apple.com/lookup?id=1499378115&country=us&entity=song"
    assert song.kind == "track" and song.tracks[0].label == "The Weeknd - Blinding Lights"
    assert song.tracks[0].id == "apple:1499378115"
    with pytest.raises(UserFacingError):
        applemusic.fetch("https://example.com/x", get)


def test_apple_redirects_stay_on_apple_hosts():
    handler = applemusic._AppleRedirects()
    req = SimpleNamespace(full_url="https://music.apple.com/x")
    assert handler.redirect_request(req, None, 302, "", {}, "https://evil.example/x") is None
    assert handler.redirect_request(req, None, 302, "", {}, "http://music.apple.com/x") is None


# --------------------------------------------------------------------------- menu buttons


def test_close_deletes_and_menu_goes_home():
    assert kb.all_callback_data(kb.Markup([kb.close_row()])) == ["xx"]
    assert kb.all_callback_data(kb.Markup([kb.menu_row()])) == ["x"]
    # screens reached from the main menu offer "Main menu"; cards and pickers offer "Close"
    for markup in (kb.history_kb([], 0, 0), kb.subs_kb([]), kb.settings_kb(UserSettings(), 1080)):
        assert "x" in kb.all_callback_data(markup) and "xx" not in kb.all_callback_data(markup)
    for markup in (kb.search_kb("sid", []), kb.playlist_kb("sid", 5, 0), kb.follow_kind_kb("sid", False)):
        assert "xx" in kb.all_callback_data(markup) and "x" not in kb.all_callback_data(markup)


def test_retry_failed_button_fits_the_callback_grammar():
    data = kb.all_callback_data(kb.retry_failed_kb("0123456789abcdef", 12))
    assert data == ["rf:0123456789abcdef"] and len(data[0].encode()) <= 64


def test_playlist_summary_names_the_skipped_tracks():
    text = texts.playlist_summary(3, 10, False, "Mix", failed_titles=[f"Song {i}" for i in range(10)])
    assert "Song 0" in text and "Song 7" in text and "Song 8" not in text and "2 more" in text


# --------------------------------------------------------------------------- saved across a restart


async def open_db(tmp_path):
    db = Database()
    await db.connect(tmp_path / "bot.db")
    return db


def test_pending_requests_round_trip_and_expire(tmp_path):
    async def go():
        db = await open_db(tmp_path)
        try:
            await db.pending_add(10, 10, "https://youtu.be/abcdefghijk", "v1080", 5, {"a": 1}, {"title": "T"})
            await db.pending_add(
                10, 10, "https://youtu.be/abcdefghijk", "v1080", 6, None, None
            )  # same request: replaced
            await db.pending_add(11, 11, "https://youtu.be/lmnopqrstuv", "a.m4a", None, None, None)
            rows = await db.pending_take()
            assert [(r["user_id"], r["url"], r["choice"], r["reply_to"], r["extra"], r["meta"]) for r in rows] == [
                (10, "https://youtu.be/abcdefghijk", "v1080", 6, None, None),
                (11, "https://youtu.be/lmnopqrstuv", "a.m4a", None, None, None),
            ]
            assert await db.pending_take() == []  # taken once
            await db.pending_add(12, 12, "https://youtu.be/old", "v0", None, None, None)
            assert await db.pending_take(max_age=-10) == []  # too old: dropped
        finally:
            await db.close()

    asyncio.run(go())


def make_ctx(**cfg):
    base = dict(
        max_concurrent_jobs=2,
        flood_ungranted=3,
        flood_window=10,
        restart_wait_seconds=0,
        brand="Fetchling",
        backup_hours=0,
        admin_ids=frozenset({1}),
        owner_id=1,
        languages=("en",),
        max_filesize_mb=2000,
        daily_limit=0,
        max_jobs_per_user=2,
    )
    base.update(cfg)
    return Ctx(SimpleNamespace(**base), None, None, None)


def test_drain_saves_the_cut_off_job_for_after_the_restart(tmp_path):
    async def go():
        ctx = make_ctx()
        ctx.db = await open_db(tmp_path)
        ctx.send = AsyncMock()
        try:
            user = SimpleNamespace(id=10, lang="en")
            req = Req(user, 10, "https://youtu.be/abcdefghijk", Choice(kind="video", height=720), 9)
            job = ctx.user_jobs.start(10, 10, 3)
            job.lang, job.resume = "en", req
            assert await ctx.drain(0) == 1
            assert ctx.send.await_args.args[1] == texts.error_text("interrupted_resume")
            rows = await ctx.db.pending_take()
            assert [(r["url"], r["choice"], r["reply_to"]) for r in rows] == [(req.url, "v720", 9)]
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_quiet_background_work_is_never_saved(tmp_path):
    async def go():
        ctx = make_ctx()
        ctx.db = await open_db(tmp_path)
        try:
            user = SimpleNamespace(id=10)
            req = Req(user, 10, "https://youtu.be/abcdefghijk", Choice(kind="video"), quiet=True)
            assert not await ctx.save_pending(req)
            assert await ctx.db.pending_take() == []
        finally:
            await ctx.db.close()

    asyncio.run(go())


# --------------------------------------------------------------------------- owner: /grant /revoke /users


@pytest.mark.parametrize(
    ("args", "days"),
    [
        (["5"], owner.FOREVER_DAYS),  # no number of days: until /revoke
        (["5", "30"], 30),
        (["5", "0"], None),
        (["5", "-3"], None),
        (["5", "x"], None),
        (["5", str(owner.MAX_GRANT_DAYS + 1)], None),
    ],
)
def test_grant_days_parsing(args, days):
    assert owner.parse_id(args) == 5
    assert owner.parse_days(args) == days


def test_grant_needs_a_positive_numeric_id():
    assert owner.parse_id([]) is None
    assert owner.parse_id(["abc"]) is None
    assert owner.parse_id(["-5"]) is None


def test_grant_revoke_and_users_list(tmp_path):
    async def go():
        ctx = make_ctx()
        ctx.db = await open_db(tmp_path)
        ctx.send = AsyncMock(return_value=SimpleNamespace(id=1))
        ctx.user_by_id = AsyncMock(return_value=SimpleNamespace(lang="en"))
        try:
            await ctx.db.upsert_user(77, "ann", "Ann")
            assert "Only you" in await owner.users_text(ctx)
            text = await owner.grant(ctx, 77, owner.FOREVER_DAYS)
            assert "until you /revoke" in text
            assert await ctx.db.has_access(77)
            assert ctx.send.await_args.args[0] == 77  # the person is told
            listing = await owner.users_text(ctx)
            assert "77" in listing and "until revoked" in listing
            assert "30 days" in await owner.grant(ctx, 78, 30)
            assert "Access removed" in await owner.revoke(ctx, 77)
            assert not await ctx.db.has_access(77)
            assert "didn't have access" in await owner.revoke(ctx, 77)
            assert "owner" in await owner.grant(ctx, 1, 30)  # the owner never needs a grant
            assert "owner" in await owner.revoke(ctx, 1)
            assert (tmp_path / "grants.json").exists()  # grants are mirrored for disaster recovery
        finally:
            await ctx.db.close()

    asyncio.run(go())


# --------------------------------------------------------------------------- cookie tips


def test_cookie_tip_under_blocking_errors():
    async def go():
        ctx = make_ctx()
        ctx.send = AsyncMock()
        await ctx.send_error(1, "login_required")  # the owner: how to add cookies
        assert "/cookies" in ctx.send.await_args.args[1]
        await ctx.send_error(5, "bot_check")  # someone else: ask the owner
        assert "ask the bot owner" in ctx.send.await_args.args[1]
        await ctx.send_error(1, "not_found")  # cookies don't fix this one
        assert "cookies" not in ctx.send.await_args.args[1]

    asyncio.run(go())
