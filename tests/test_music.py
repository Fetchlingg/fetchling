"""Music providers, song matching, lyrics and delivered-media callbacks (offline)."""

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import deezer, lyrics, music_http, spotify, tidal, youtubemusic
from bot.db import Database
from bot.errors import UserFacingError
from bot.tg import keyboards as kb
from bot.tg.handlers_download import DELIVERED_ACTIONS, DownloadFlow
from bot.tg.pipeline import Pipeline, Session, is_audio_only, spotify_meta
from bot.tg.subscriptions import entry_id

FIXTURE = json.loads((Path(__file__).parent / "fixtures/music_providers.json").read_text(encoding="utf-8-sig"))


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://deezer.com/us/track/3135556?utm_source=x", ("track", "3135556")),
        ("https://www.deezer.com/album/302127", ("album", "302127")),
        ("deezer.com/nl/playlist/908622995", ("playlist", "908622995")),
        ("https://deezer.com.evil/track/1", None),
        ("https://deezer.com/us/track/abc", None),
        ("https://deezer.com/track/1/extra", None),
        ("https://deezer.com/artist/1", None),
    ],
)
def test_deezer_urls(url, expected):
    assert deezer.parse_url(url) == expected


@pytest.mark.parametrize("kind", ["track", "album", "playlist"])
def test_deezer_saved_metadata_and_pagination(kind):
    data = FIXTURE["deezer_" + kind]
    calls = []

    def get(url):
        calls.append(url)
        if "/tracks?" in url:
            # Two tiny pages emulate the real API's data/next/total contract.
            rows = FIXTURE["deezer_" + kind + "_rows"]
            payload = (
                {"data": [rows[0]], "next": "https://evil.invalid/private", "total": 2}
                if "index=0&" in url
                else {"data": [rows[1]], "total": 2}
            )
        else:
            payload = data
        return url, json.dumps(payload)

    coll = deezer.fetch(f"https://deezer.com/{kind}/{data['id']}", get)
    assert coll.kind == kind and coll.tracks[0].src == "deezer"
    assert coll.tracks[0].artists and coll.tracks[0].duration_ms > 0
    if kind != "track":
        assert len(coll.tracks) == 2 and len(calls) == 3
        assert all(u.startswith("https://api.deezer.com/") for u in calls)
    else:
        assert coll.tracks[0].title == "Harder, Better, Faster, Stronger"


def test_deezer_short_links_errors_and_cap(monkeypatch):
    for host in ("link.deezer.com", "deezer.page.link"):
        url = f"https://{host}/abc"
        assert spotify.is_spotify_url(url)

        def get(u):
            return (
                ("https://deezer.com/us/track/3135556", "") if host in u else (u, json.dumps(FIXTURE["deezer_track"]))
            )

        assert deezer.fetch(url, get).tracks[0].id == "3135556"
    for body in ("{}", "[]", "{", '{"error":{"code":800}}', '{"tracks":{}}'):
        with pytest.raises(UserFacingError):
            deezer.fetch("https://deezer.com/track/123", lambda u: (u, body))
    monkeypatch.setattr(deezer, "MAX_TRACKS", 2)
    rows = [dict(FIXTURE["deezer_track"], id=i) for i in range(1, 8)]
    coll = deezer.fetch(
        "https://deezer.com/playlist/123",
        lambda u: (u, json.dumps({"data": rows, "next": "x"} if "/tracks?" in u else {"title": "Many"})),
    )
    assert len(coll.tracks) == 2


@pytest.mark.parametrize(
    "host,path",
    [
        ("tidal.com", "/browse/track/357568543"),
        ("listen.tidal.com", "/track/357568543"),
        ("tidal.com", "/track/357568543"),
    ],
)
def test_tidal_single_saved_jsonld(host, path):
    url = f"https://{host}{path}"
    assert tidal.parse_url(url) == ("track", "357568543")
    coll = tidal.fetch(url, lambda u: (u, FIXTURE["tidal_track"]))
    t = coll.tracks[0]
    assert (t.title, t.artists, t.duration_ms, t.album, t.src) == ("Cant Cuff", ["Vark"], 167000, "Toxic Man", "tidal")
    assert coll.cover.startswith("https://resources.tidal.com/")


@pytest.mark.parametrize("path", ["album/357568535", "playlist/abcdef-abcd", "track/abc"])
def test_tidal_unsupported_collections_are_fast(path):
    def no_network(url):
        pytest.fail("unsupported Tidal collection must not fetch")

    with pytest.raises(UserFacingError) as exc:
        tidal.fetch("https://tidal.com/browse/" + path, no_network)
    assert exc.value.code == "music_unsupported"
    assert tidal.parse_url("https://tidal.com.evil/track/123") is None


@pytest.mark.parametrize("page", ["", '<script type="application/ld+json">{</script>', FIXTURE["tidal_album"]])
def test_tidal_layout_change_does_not_guess_song(page):
    with pytest.raises(UserFacingError) as exc:
        tidal.parse_page(page, "1")
    assert exc.value.code == "music_unsupported"


def test_provider_dispatch_keys_and_following(monkeypatch):
    tracks = [spotify.Track("Song", ["Artist"], id="123", src=p) for p in ("spotify", "apple", "deezer", "tidal")]
    assert len({t.digest() for t in tracks}) == 4
    assert len({entry_id({"spotify": t}) for t in tracks}) == 4
    for provider, url in ((deezer, "https://deezer.com/track/123"), (tidal, "https://tidal.com/track/123")):
        monkeypatch.setattr(provider, "fetch", lambda u: "dispatched")
        assert spotify.is_spotify_url(url) and spotify.fetch(url) == "dispatched"
    assert spotify_meta(tracks[2])["title"] == "Song"


def test_music_http_redirect_allowlist():
    hosts = {"api.deezer.com"}
    for url in (
        "https://api.deezer.com.evil/a",
        "http://api.deezer.com/a",
        "https://x@api.deezer.com/a",
        "https://api.deezer.com:8080/a",
        "https://[bad",
    ):
        assert not music_http.allowed(url, hosts)
    assert music_http.allowed("https://api.deezer.com/track/1", hosts)


def test_youtube_music_routes_and_drm():
    music = "https://music.youtube.com"
    assert youtubemusic.normalize(music + "/watch?v=J7p4bzqLvCw&list=ignored").endswith("watch?v=J7p4bzqLvCw")
    assert youtubemusic.normalize(music + "/playlist?list=OLAK5uy_abcdefgh").endswith("playlist?list=OLAK5uy_abcdefgh")
    assert youtubemusic.normalize(music + "/browse/VLOLAK5uy_abcdefgh").endswith("playlist?list=OLAK5uy_abcdefgh")
    assert youtubemusic.normalize(music + "/browse/MPREb_IInSY5QXXrW").startswith(music)
    for path in ("/browse/UC123", "/watch?v=bad", "/playlist?list=bad"):
        with pytest.raises(UserFacingError):
            youtubemusic.normalize(music + path)
    for host in ("music.amazon.com", "music.amazon.co.uk", "open.qobuz.com", "amzn.to"):
        with pytest.raises(UserFacingError) as e:
            youtubemusic.reject_drm("https://" + host + "/x")
        assert e.value.code == "music_unsupported"
    youtubemusic.reject_drm("https://music.amazon.com.evil/x")
    assert is_audio_only(SimpleNamespace(extractor="Youtube", url=music + "/watch?v=J7p4bzqLvCw"))


def test_lyrics_identity_plain_synced_and_duration():
    row = dict(
        trackName="A Song",
        artistName="An Artist",
        duration=201,
        plainLyrics="test plain",
        syncedLyrics="[00:01.00]test synced",
    )
    assert lyrics.select([row], "A Song", "An Artist", 200) == "test plain"
    assert lyrics.select([dict(row, plainLyrics=None)], "A Song", "An Artist", 200) == "test synced"
    assert lyrics.select([row], "A Song", "Another Artist", 200) is None
    assert lyrics.select([row], "A Different Song", "An Artist", 200) is None
    assert lyrics.select([row], "A Song", "An Artist", 205) is None
    long_title = "I Still Haven't Found What I'm Looking For"
    assert lyrics.select([dict(row, trackName=long_title + " (Live)")], long_title, "An Artist", 200) is None
    for d in (None, float("nan"), "201"):
        assert lyrics.select([dict(row, duration=d)], "A Song", "An Artist", 200) is None
    assert lyrics.select([dict(row, instrumental=True)], "A Song", "An Artist") is None
    assert (
        lyrics.select(
            [dict(row, plainLyrics=None, syncedLyrics="[ar:An Artist]\n[00:01.00][00:02.22]test")],
            "A Song",
            "An Artist",
        )
        == "test"
    )


@pytest.mark.parametrize("text", ["", "line\n" * 5000, "a" * 20000, "🎧" * 5000, "<b>&\n" * 1000])
def test_lyrics_splitting(text):
    chunks = lyrics.split_text(text)
    assert "".join(chunks) == text
    assert all(len(c.encode("utf-16-le")) // 2 <= 4000 for c in chunks)


def test_lyrics_cache_search_ttl_bound_and_cooldown(monkeypatch):
    async def go():
        calls = []
        now = [0]
        row = dict(trackName="Song", artistName="Artist", duration=200, plainLyrics="synthetic words")

        def get(path):
            calls.append(path)
            return None if path.startswith("get?") else [row]

        c = lyrics.Client(get=get, clock=lambda: now[0])
        assert await c.lookup("Song", "Artist", 200) == "synthetic words"
        assert len(calls) == 2 and "q=Song+Artist" in calls[1]
        assert await c.lookup("Song", "Artist", 200) == "synthetic words" and len(calls) == 2
        now[0] = lyrics.TTL + 1
        assert await c.lookup("Song", "Artist", 200) == "synthetic words" and len(calls) == 4
        monkeypatch.setattr(lyrics, "MAX_CACHE", 2)
        for i in range(4):
            now[0] += 2
            await c.lookup("Missing" + str(i), "Artist")
        assert len(c.cache) == 2

        def fail(path):
            calls.append(path)
            raise lyrics.Unavailable(120)

        c = lyrics.Client(get=fail, clock=lambda: now[0])
        for _ in range(2):
            with pytest.raises(lyrics.Unavailable):
                await c.lookup("Song", "Artist", 200)
        assert calls[-1].startswith("get?")
        assert c.next_request == now[0] + 120

    asyncio.run(go())


def test_song_search_and_fallback_are_offline(monkeypatch):
    async def go():
        t = spotify.Track("Song", ["Artist"], 200000)
        r = {
            "title": "Song",
            "uploader": "Artist",
            "duration": 200,
            "url": "https://www.youtube.com/watch?v=abcdefghijk",
        }
        d = SimpleNamespace(search=AsyncMock(return_value=[r]))
        monkeypatch.setattr(spotify, "_music_search", lambda q: [r])
        assert await spotify.find_match(d, t) == r["url"]
        d.search.assert_not_awaited()
        monkeypatch.setattr(spotify, "_music_search", lambda q: [dict(r, uploader="Cover Artist", duration=250)])
        assert await spotify.find_match(d, t) == r["url"]
        d.search.assert_awaited_once()

    asyncio.run(go())


def test_saved_benchmark_official_audio_improvement():
    changes = []
    for record in FIXTURE["matching"]:
        rows = record["ytdlp"]["rows"]
        old = max(rows, key=lambda r: r["score"])
        new = max(rows, key=lambda r: r["candidate_score"])
        if old["id"] != new["id"]:
            changes.append(record["song"])
            assert "official audio" in new["title"].lower()
    assert "The Weeknd - Blinding Lights" in changes
    assert "Mark Ronson - Uptown Funk" in changes


def test_lyrics_callback_regex_and_restart_metadata(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "music.db")
        try:
            meta = {"title": "Song", "artist": "Artist", "duration": 200}
            await db.cache_put("youtube:abc|a.m4a", [{"file_id": "f", "lyrics_meta": meta}], "Song", 1)
            await db.history_add(
                1, 1, [10], "https://www.youtube.com/watch?v=abcdefghijk", "youtube:abc|a.m4a", "Song", "audio"
            )
            from bot.tg.ctx import SessionStore

            ctx = SimpleNamespace(db=db, sessions=SessionStore())
            flow = DownloadFlow(ctx, SimpleNamespace())
            assert await flow.revive_session("sid", SimpleNamespace(id=2), 10) is None
            sess = await flow.revive_session("sid", SimpleNamespace(id=1), 10)
            assert sess.music == meta and sess.kind == "audio"
            assert "ly" in DELIVERED_ACTIONS
            data = [b.callback_data for row in kb.delivered_kb("sid", lyrics=True).inline_keyboard for b in row]
            assert "ly:sid" in data and all(len(d.encode()) <= 64 for d in data)
            source = (Path(__file__).parents[1] / "bot/tg/handlers_download.py").read_text(encoding="utf-8")
            regex = re.search(r'filters.regex\(r"(\^\(v\|.*?)"', source)[1]
            assert all(re.match(regex, d) for d in data if d != "ls")
        finally:
            await db.close()

    asyncio.run(go())


def flow_context():
    from bot.tg.ctx import Ctx, UserSettings

    cfg = SimpleNamespace(max_concurrent_jobs=2, flood_ungranted=3, flood_window=10, brand="Test")
    ctx = Ctx(cfg, None, None, None)
    ctx.send = AsyncMock()
    ctx.send_error = AsyncMock()
    ctx.client = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
    pipe = Pipeline(ctx)
    pipe.consume = AsyncMock()
    pipe.quota_blocked = AsyncMock(return_value=False)
    user = SimpleNamespace(
        id=1, plan=SimpleNamespace(has_access=True, daily_limit=1, max_jobs=1), settings=UserSettings()
    )
    return ctx, DownloadFlow(ctx, pipe), user


@pytest.mark.parametrize("scenario", ["expired", "draining", "quota", "busy"])
def test_lyrics_access_quota_drain_and_concurrency(scenario):
    async def go():
        ctx, flow, user = flow_context()
        flow.lyrics.lookup = AsyncMock(return_value="synthetic words")
        msg = SimpleNamespace(id=10, chat=SimpleNamespace(id=1), audio=None)
        sess = Session(1, "url", music={"title": "Song", "artist": "Artist"})
        if scenario == "expired":
            user.plan.has_access = False
        elif scenario == "draining":
            ctx.draining = True
        elif scenario == "quota":
            flow.pipe.quota_blocked.return_value = True
        else:
            ctx.user_jobs.start(1, 1, 1)
        await flow.show_lyrics(user, sess, msg)
        flow.lyrics.lookup.assert_not_awaited()
        flow.pipe.consume.assert_not_awaited()
        ctx.client.send_message.assert_not_awaited()

    asyncio.run(go())


def test_lyrics_rejects_other_users_and_group_chats():
    async def go():
        ctx, flow, user = flow_context()
        flow.lyrics.lookup = AsyncMock()
        await flow.show_lyrics(user, Session(2, "url"), SimpleNamespace(chat=SimpleNamespace(id=1)))
        await flow.show_lyrics(user, Session(1, "url"), SimpleNamespace(chat=SimpleNamespace(id=-100)))
        flow.lyrics.lookup.assert_not_awaited()
        ctx.send.assert_not_awaited()

    asyncio.run(go())


@pytest.mark.parametrize("scenario", ["plain", "long", "none", "unavailable"])
def test_lyrics_delivery_and_metadata_only_lookup(scenario):
    async def go():
        ctx, flow, user = flow_context()
        found = "synthetic <b>& words\n" * (1000 if scenario == "long" else 1)
        flow.lyrics.lookup = AsyncMock(return_value=None if scenario == "none" else found)
        if scenario == "unavailable":
            flow.lyrics.lookup.side_effect = lyrics.Unavailable()
        # Revival without cache metadata falls back to Telegram audio metadata.
        msg = SimpleNamespace(
            id=10, chat=SimpleNamespace(id=1), audio=SimpleNamespace(title="Song", performer="Artist", duration=200)
        )
        await flow.show_lyrics(user, Session(1, "url"), msg)
        flow.lyrics.lookup.assert_awaited_once_with("Song", "Artist", 200, None)
        assert ctx.user_jobs.count() == 0 and ctx.active_work() == 0
        if scenario == "long":
            file = ctx.client.send_document.await_args.args[1]
            assert file.name == "lyrics.txt" and file.getvalue().decode().endswith(found)
        elif scenario == "plain":
            kwargs = ctx.client.send_message.await_args.kwargs
            assert kwargs["parse_mode"].value == "disabled"
            assert ctx.client.send_message.await_args.args[1].endswith(found)
        else:
            ctx.client.send_message.assert_not_awaited()
        assert flow.pipe.consume.await_count == int(scenario in ("plain", "long"))

    asyncio.run(go())


def test_youtube_music_flow_keeps_audio_and_checks_extra_args():
    async def go():
        ctx, flow, user = flow_context()
        user.plan.extra_args = False
        flow.pipe.request = AsyncMock()
        url = "https://music.youtube.com/watch?v=J7p4bzqLvCw"
        await flow.process_url(user, 1, url, 10)
        req = flow.pipe.request.await_args.args[0]
        assert req.choice.kind == "audio" and req.url == url
        flow.pipe.request.reset_mock()
        await flow.process_url(user, 1, url, 10, extra_args="-x")
        flow.pipe.request.assert_not_awaited()
        await flow.process_url(user, 1, "https://music.amazon.com/albums/x", 10)
        assert ctx.send_error.await_args.args == (1, "music_unsupported")

    asyncio.run(go())


def test_lyrics_http_user_agent_404_and_retry_after(monkeypatch):
    import urllib.error

    calls = []
    monkeypatch.setattr(lyrics, "guard_url", calls.append)

    class Opener:
        def open(self, req, timeout):
            calls.append(req)
            raise urllib.error.HTTPError(req.full_url, 429, "limited", {"Retry-After": "120"}, None)

    monkeypatch.setattr(lyrics.urllib.request, "build_opener", lambda *args: Opener())
    with pytest.raises(lyrics.Unavailable) as e:
        lyrics._get("get?track_name=Song&artist_name=Artist")
    assert e.value.retry_after == 120
    assert calls[0].startswith("https://lrclib.net/api/get?")
    assert calls[1].get_header("User-agent") == "Fetchling/1.0 (telegram bot)"


def test_new_provider_subscription_list(tmp_path, monkeypatch):
    from bot.tg.subscriptions import Subscriptions

    async def go():
        async def extract(start, timeout):
            return await start()

        t = spotify.Track("Song", ["Artist"], 200000, id="123", src="deezer")
        monkeypatch.setattr(deezer, "fetch", lambda url: spotify.Collection("playlist", "1", "List", [t]))
        subs = Subscriptions(SimpleNamespace(run_extraction=extract), None)
        title, rows = await subs._list("https://deezer.com/playlist/1")
        assert title == "List" and entry_id(rows[0]) == "deezer:123"

    asyncio.run(go())


def test_playlist_audio_has_lyrics_on_fresh_and_cached_delivery(tmp_path, monkeypatch):
    import threading

    from bot.downloader import Choice, DownloadResult
    from bot.tg import pipeline
    from bot.tg.pipeline import Req
    from bot.tg.uploader import Sent

    async def go():
        ctx, flow, user = flow_context()
        user.plan.allow_any_filetype = True
        ctx.db = SimpleNamespace(cache_put=AsyncMock(), cache_get=AsyncMock())
        req = Req(
            user,
            1,
            "https://www.youtube.com/watch?v=abcdefghijk",
            Choice("audio"),
            meta={"title": "Song", "performer": "Artist", "duration": 200, "album": "Album"},
        )
        result = DownloadResult(
            [tmp_path / "song.m4a"], "audio", "Upload title", 200, None, None, "Uploader", None, 100
        )
        info = SimpleNamespace(raw={}, title="Upload title")
        run = SimpleNamespace(
            req=req, buttons=False, state=None, job=SimpleNamespace(cancel=threading.Event()), mark=lambda s: None
        )
        send = AsyncMock(return_value=[Sent(SimpleNamespace(id=10), {"file_id": "f", "type": "audio"})])
        monkeypatch.setattr(pipeline, "send_result", send)
        media = await flow.pipe._deliver(run, req.url, info, "youtube:abc|a.m4a", req.choice, result)
        markup = send.await_args.kwargs["markup"]
        assert any(b.callback_data.startswith("ly:") for row in markup.inline_keyboard for b in row)
        assert media[0]["lyrics_meta"] == {"title": "Song", "artist": "Artist", "duration": 200, "album": "Album"}
        assert "plainLyrics" not in str(media)
        ctx.db.cache_get.return_value = media
        flow.pipe.send_cached = AsyncMock(return_value=[11])
        flow.pipe._log = AsyncMock()
        flow.pipe.remember = AsyncMock()
        assert await flow.pipe._serve_cached(req, "youtube:abc|a.m4a", buttons=False) == "sent"
        cached_markup = flow.pipe.send_cached.await_args.args[2]
        assert any(b.callback_data.startswith("ly:") for row in cached_markup.inline_keyboard for b in row)
        # Legacy audio cache has no song-identity JSON yet; Telegram audio metadata
        # can still identify it when the new button is tapped.
        ctx.db.cache_get.return_value = [{"file_id": "f", "type": "audio"}]
        assert await flow.pipe._serve_cached(req, "youtube:abc|a.m4a", buttons=False) == "sent"
        legacy_markup = flow.pipe.send_cached.await_args.args[2]
        assert any(b.callback_data.startswith("ly:") for row in legacy_markup.inline_keyboard for b in row)

    asyncio.run(go())
