"""Offline tests: callback limits, translations, history privacy, follows, albums. Run: python -m pytest -q"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from bot.db import Database
from bot.tg import i18n, texts
from bot.tg import keyboards as kb
from bot.tg.health import failing_sites, site_of
from bot.tg.subscriptions import entry_id, feed_url, new_entries

SID = "AbCdEfGh"  # SessionStore ids are token_urlsafe(6) = 8 chars


def run(coro):
    return asyncio.run(coro)


def all_callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


# --------------------------------------------------------------------------- callback data <= 64 bytes


def test_callback_data_fits_telegram_limit():
    titles = [f"Track number {i} with a pretty long title" for i in range(1000)]
    markups = [
        kb.playlist_kb(SID, 5000, 0),
        kb.playlist_pick_kb(SID, titles, set(range(500)), 124, audio_only=False, limit=0),
        kb.follow_kind_kb(SID, audio_only=False),
        kb.history_kb([{"id": 10**11, "title": "x" * 300, "kind": "video"}] * 8, 99_992, 100_000),
        kb.history_clear_kb(),
        kb.subs_kb([{"id": 10**11, "title": "y" * 300}]),
        kb.language_kb("en", ("en", "nl")),
        kb.delivered_kb(SID),
        kb.retry_kb(SID),
    ]
    for m in markups:
        for data in all_callbacks(m):
            assert len(data.encode()) <= 64, data


def test_callbacks_match_handler_regexes():
    import re

    download = re.compile(
        r"^(v|m|a|q|b|k|ly|id|sd|r|rf|pl|ps|pt|pa|pg|pf|pk|s|ch|ct|cd|cs|tr|tl|ts|tx|lw|mo|ln|fl|fi|al|sa|mk):"
    )
    history = re.compile(r"^(hp:\d{1,5}|hx|hxy|h:\d{1,12})$")
    follow = re.compile(r"^(sl|su:\d{1,12})$")
    for data in all_callbacks(kb.playlist_pick_kb(SID, ["a"] * 20, {1}, 1, audio_only=False, limit=0)):
        assert download.match(data) or data in ("x", "xx")
    for markup in (
        kb.delivered_kb(SID),
        kb.delivered_kb(SID, lyrics=True, chapters=True, transcript=True),
        kb.retry_kb(SID),
    ):
        for data in all_callbacks(markup):
            assert download.match(data) or data == "ls"
    assert download.match(f"ts:{SID}") and len(f"ts:{SID}".encode()) <= 64
    assert f"mo:{SID}" in all_callbacks(kb.delivered_kb(SID))
    more = kb.more_kb(SID, chapters=True, transcript=True)
    assert f"k:{SID}" in all_callbacks(more)
    for data in all_callbacks(more) + all_callbacks(kb.formats_kb(SID, 1, 3)):
        assert download.match(data), data
    langs = [{"code": "en", "name": "English", "original": True}, {"code": "nl", "name": "Dutch"}]
    for data in all_callbacks(kb.audio_lang_kb(SID, langs, "nl")):
        assert download.match(data), data
    assert all_callbacks(kb.retry_kb(SID)) == [f"r:{SID}"]
    for data in all_callbacks(kb.history_kb([{"id": 5, "title": "t", "kind": "audio"}] * 8, 8, 40)):
        assert history.match(data) or data in ("x", "xx")
    for data in all_callbacks(kb.subs_kb([{"id": 7, "title": "c"}])):
        assert follow.match(data) or data in ("x", "xx")
    assert "sl" in all_callbacks(kb.start_kb()) and "hp:0" in all_callbacks(kb.start_kb())


# --------------------------------------------------------------------------- i18n


def test_i18n_fallback_and_placeholders(monkeypatch):
    monkeypatch.setitem(i18n._catalogs, "nl", {"Hello {name}": "Hallo {name}", "Broken {n}": "Kapot {x}"})
    with i18n.use_lang("nl"):
        assert i18n._f("Hello {name}", name="Ann") == "Hallo Ann"
        assert i18n._("Not translated") == "Not translated"
        assert i18n._f("Broken {n}", n=3) == "Broken 3"  # bad translation -> English template
    assert i18n.current_lang() == "en"


def test_pick_lang():
    assert i18n.pick_lang("nl", "en", ("en", "nl")) == "nl"
    assert i18n.pick_lang("xx", "nl-BE", ("en", "nl")) == "nl"  # saved choice no longer offered
    assert i18n.pick_lang("", "fr", ("en", "nl")) == "en"


def test_catalogs_are_valid():
    """Every shipped catalog keeps placeholders and HTML tags intact (tools/i18n_extract.py --check)."""
    from tools.i18n_extract import LOCALES, extract, problems

    source = set(extract())
    for cat in LOCALES.glob("*.json"):
        if cat.name.startswith("_"):
            continue
        data = json.loads(cat.read_text(encoding="utf-8"))
        for k, v in data.items():
            if k in source:
                assert not problems(k, v), (cat.name, k, v)


def test_every_language_renders_core_texts():
    for lang in ("en", "nl"):
        with i18n.use_lang(lang):
            texts.playlist_card("My list", 12)
            texts.history_header(30, 8, 8)
            texts.follow_ok("Chan", "audio", 30)
            texts.private_bot("Fetchling", 123)
            texts.granted_text(2_000_000_000, "Fetchling")
            texts.subs_list([{"title": "a", "kind": "video"}], 10)
            for code in texts.ERRORS:
                texts.error_text(code)


# --------------------------------------------------------------------------- database: history privacy


@pytest.fixture()
def db(tmp_path):
    d = Database()
    run(d.connect(tmp_path / "t.db"))
    yield d
    run(d.close())


def test_history_is_private_per_user(db):
    async def go():
        await db.history_add(1, 1, [10, 11], "https://a/1", "youtube:a|v720", "Alice video", "video")
        await db.history_add(2, 2, [20], "https://b/2", "youtube:b|a.m4a", "Bob song", "audio")
        rows1, total1 = await db.history_page(1, 0, 8)
        rows2, total2 = await db.history_page(2, 0, 8)
        assert total1 == 1 and total2 == 1
        assert rows1[0]["title"] == "Alice video" and rows2[0]["title"] == "Bob song"
        bob_id = rows2[0]["id"]
        # Alice cannot read, re-point, find or delete Bob's entry even with its id
        assert await db.history_get(1, bob_id) is None
        await db.history_update_msgs(1, bob_id, [999])
        await db.history_delete(1, bob_id)
        assert (await db.history_get(2, bob_id))["msg_ids"] == [20]
        assert await db.history_by_msg(1, 20) is None
        assert (await db.history_by_msg(2, 20))["id"] == bob_id
        assert await db.history_clear(1) == 1
        assert (await db.history_page(2, 0, 8))[1] == 1

    run(go())


def test_history_is_pruned(db):
    async def go():
        for i in range(db.HISTORY_KEEP + 5):
            await db.history_add(1, 1, [i + 1], f"https://x/{i}", f"k{i}", f"t{i}", "video")
        assert (await db.history_page(1, 0, 1))[1] == db.HISTORY_KEEP

    run(go())


# --------------------------------------------------------------------------- subscriptions


def test_feed_helpers():
    assert feed_url("https://www.youtube.com/@SomeChannel") == "https://www.youtube.com/@SomeChannel/videos"
    assert feed_url("https://youtube.com/channel/UC123/") == "https://www.youtube.com/channel/UC123/videos"
    assert "playlist" in feed_url("https://www.youtube.com/playlist?list=PL1")
    entries = [{"id": "c"}, {"id": "b"}, {"id": "a"}]  # newest first
    assert [e["id"] for e in new_entries(entries, ["a"])] == ["b", "c"]  # oldest first
    assert entry_id({"spotify": SimpleNamespace(id="TR", label="x")}) == "sp:TR"


def test_subscriptions_db(db):
    async def go():
        assert await db.sub_add(1, "https://f", "video", "Feed", ["a", "b"]) is True
        assert await db.sub_add(1, "https://f", "audio", "Feed", []) is False
        assert await db.sub_add(2, "https://f", "audio", "Feed", []) is True
        assert await db.sub_count(1) == 1
        due = await db.feeds_due(2**40)
        assert len(due) == 1 and set(due[0]["seen"]) >= {"a", "b"}
        assert len(await db.feed_subscribers("https://f")) == 2
        sid_of_2 = (await db.sub_list(2))[0]["id"]
        assert await db.sub_remove(1, sid_of_2) is False  # can't unfollow for someone else
        assert await db.sub_remove(2, sid_of_2) is True

    run(go())


# --------------------------------------------------------------------------- health


def test_failing_sites_ignores_user_errors_and_cache():
    rows = (
        [{"url": "https://www.tiktok.com/x", "key": "", "ok": 0, "error": "bot_check", "cached": 0}] * 4
        + [{"url": "https://www.tiktok.com/x", "key": "", "ok": 1, "error": None, "cached": 0}]
        + [{"url": "https://youtu.be/x", "key": "youtube:x|v720", "ok": 0, "error": "private", "cached": 0}] * 9
        + [{"url": "https://youtu.be/x", "key": "youtube:x|v720", "ok": 0, "error": "timeout", "cached": 1}] * 9
    )
    bad = failing_sites(rows)
    assert bad == {"tiktok": (4, 5, "bot_check")}
    assert site_of("https://m.youtube.com/watch?v=1", "") == "youtube"


def test_telegram_edit_calls_pass_markup_by_keyword():
    """Kurigram's edit_message_reply_markup(chat, msg, schedule_date, reply_markup): a positional 3rd argument
    is taken as schedule_date and the buttons get REMOVED (the 'Quality does nothing' bug)."""
    import ast
    from pathlib import Path

    for path in Path("bot").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "edit_message_reply_markup"
            ):
                assert len(node.args) <= 2, f"{path}:{node.lineno} pass reply_markup= by keyword"


# --------------------------------------------------------------------------- direct send (Telegram fetches the link)


def test_direct_candidate_rules():
    from bot.downloader import direct_candidate

    good = {
        "url": "https://video.twimg.com/a.mp4",
        "protocol": "https",
        "ext": "mp4",
        "vcodec": "avc1.64001F",
        "acodec": "mp4a.40.2",
        "filesize": 5_000_000,
        "http_headers": {"User-Agent": "x"},
    }
    assert direct_candidate(good, 20 << 20)[2] == "ok"
    assert direct_candidate({**good, "requested_formats": [{}, {}]}, 20 << 20)[0] is None
    assert direct_candidate({**good, "filesize": 30 << 20}, 20 << 20)[0] is None
    assert direct_candidate({**good, "protocol": "m3u8_native"}, 20 << 20)[0] is None
    assert direct_candidate({**good, "ext": "webm"}, 20 << 20)[0] is None
    assert direct_candidate({**good, "vcodec": "vp9"}, 20 << 20)[0] is None
    assert direct_candidate({**good, "acodec": "none"}, 20 << 20)[0] is None
    assert direct_candidate({**good, "http_headers": {"Cookie": "a=b"}}, 20 << 20)[0] is None
    assert direct_candidate({**good, "url": "https://127.0.0.1/a.mp4"}, 20 << 20)[0] is None
    assert direct_candidate({**good, "filesize": None}, 20 << 20)[0] is None


def test_fast_upload_counts_only_acknowledged_parts():
    """A part whose every attempt hit FloodWait must fail the upload, not be counted as uploaded."""
    import ast
    from pathlib import Path

    src = Path("bot/tg/fastclient.py").read_text(encoding="utf-8")
    loop = next(
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.For)
        and isinstance(n.iter, ast.Call)
        and n.iter.args
        and getattr(n.iter.args[0], "id", "") == "PART_RETRIES"
    )
    assert loop.orelse and isinstance(loop.orelse[0], ast.Raise)


def test_x_mirror_parsing():
    from bot.downloader import x_info_from_mirror, x_status_id

    assert x_status_id("https://x.com/a/status/2118864468931211711?s=12") == "2118864468931211711"
    assert x_status_id("https://mobile.twitter.com/a/status/123456") == "123456"
    assert x_status_id("https://notx.com/a/status/123456") is None
    fx = {
        "tweet": {
            "text": "hi https://t.co/abc",
            "author": {"name": "N", "screen_name": "h"},
            "media": {
                "videos": [
                    {
                        "type": "video",
                        "url": "https://video.twimg.com/v/vid/avc1/672x1232/a.mp4",
                        "duration": 28.7,
                        "width": 672,
                        "height": 1232,
                        "thumbnail_url": "https://pbs.twimg.com/t.jpg",
                        "formats": [
                            {"url": "https://video.twimg.com/v/pl/a.m3u8", "container": "m3u8"},
                            {
                                "url": "https://video.twimg.com/v/vid/avc1/320x586/b.mp4",
                                "bitrate": 632000,
                                "container": "mp4",
                            },
                            {
                                "url": "https://video.twimg.com/v/vid/avc1/672x1232/a.mp4",
                                "bitrate": 2176000,
                                "container": "mp4",
                            },
                            {"url": "https://evil.example/x.mp4", "bitrate": 9000000, "container": "mp4"},
                        ],
                    }
                ]
            },
        }
    }
    info = x_info_from_mirror("1", "https://x.com/h/status/1", fx)
    assert info["id"] == "1" and info["title"] == "N - hi" and info["extractor_key"] == "Twitter"
    assert [f["height"] for f in info["formats"]] == [586, 1232]  # m3u8 and foreign hosts dropped
    vx = {
        "text": "",
        "user_name": "N",
        "user_screen_name": "h",
        "media_extended": [
            {
                "type": "video",
                "url": "https://video.twimg.com/a.mp4",
                "duration_millis": 5000,
                "size": {"width": 1, "height": 2},
            },
            {"type": "image", "url": "https://pbs.twimg.com/i.jpg"},
            {"type": "gif", "url": "https://video.twimg.com/g.mp4"},
        ],
    }
    assert x_info_from_mirror("9", "https://x.com/h/status/9", vx) is None  # mixed media uses the full album path
    vx["media_extended"] = [m for m in vx["media_extended"] if m["type"] != "image"]
    pl = x_info_from_mirror("9", "https://x.com/h/status/9", vx)
    assert pl["_type"] == "playlist" and [e["id"] for e in pl["entries"]] == ["9_1", "9_2"]
    assert pl["entries"][1]["formats"][0]["acodec"] == "none"
    assert x_info_from_mirror("1", "u", {"tweet": {"media": {}}}) is None


def test_fixer_links_become_the_real_site():
    from bot.tg.util import normalize_url

    assert normalize_url("https://fixupx.com/a/status/1?s=20") == "https://x.com/a/status/1?s=20"
    assert normalize_url("https://d.fxtwitter.com/a/status/1") == "https://x.com/a/status/1"
    assert normalize_url("https://www.ddinstagram.com/reel/Dd/") == "https://www.instagram.com/reel/Dd/"
    assert normalize_url("https://vxtiktok.com/@u/video/1") == "https://www.tiktok.com/@u/video/1"
    assert normalize_url("https://x.com/a/status/1") == "https://x.com/a/status/1"
    assert normalize_url("https://notfixupx.com/a") == "https://notfixupx.com/a"


def test_real_error_messages_map_to_helpful_codes():
    from yt_dlp.utils import DownloadError

    from bot.downloader import map_error

    ig = "ERROR: [Instagram] Ddo2b4iTcnh: This content isn't available to everyone: It can't be seen by certain audiences."
    assert map_error(DownloadError(ig)).code == "login_required"
    assert map_error(DownloadError("ERROR: [Instagram] X: There is no video in this post")).code == "not_found"
    assert map_error(DownloadError("ERROR: [twitter] 1: No video could be found in this tweet")).code == "not_found"
    assert map_error(DownloadError("ERROR: Unsupported URL: https://www.tiktok.com/@a/photo/1")).code == "unsupported"


def test_photo_sources_parse():
    from bot import photos

    assert photos.worth_trying("unsupported", "https://www.tiktok.com/@a/photo/1")
    assert not photos.worth_trying("not_found", "https://youtu.be/x")
    assert not photos.worth_trying("private", "https://x.com/a/status/1")
    title, items = photos.x_photo_items(
        {
            "tweet": {
                "text": "hi https://t.co/x",
                "author": {"name": "N"},
                "media": {
                    "all": [
                        {"type": "photo", "url": "https://pbs.twimg.com/media/AbC.jpg"},
                        {
                            "type": "video",
                            "url": "https://video.twimg.com/v.mp4",
                            "formats": [
                                {"container": "mp4", "bitrate": 1, "url": "https://video.twimg.com/lo.mp4"},
                                {"container": "mp4", "bitrate": 9, "url": "https://video.twimg.com/hi.mp4"},
                            ],
                        },
                        {"type": "photo", "url": "https://evil.example/a.jpg"},
                    ]
                },
            }
        }
    )
    assert title == "N - hi"
    assert items == [
        ("https://pbs.twimg.com/media/AbC.jpg?name=orig", "photo"),
        ("https://video.twimg.com/hi.mp4", "video"),
    ]
    title, items = photos.reddit_items(
        {
            "title": "T",
            "is_gallery": True,
            "gallery_data": {"items": [{"media_id": "b"}, {"media_id": "a"}]},
            "media_metadata": {"a": {"e": "Image", "m": "image/png"}, "b": {"e": "Image", "m": "image/jpeg"}},
        }
    )
    assert items == [("https://i.redd.it/b.jpg", "photo"), ("https://i.redd.it/a.png", "photo")]
    assert photos.reddit_items({"url": "https://i.redd.it/z.jpeg"})[1] == [("https://i.redd.it/z.jpeg", "photo")]
    html = '<img class="EmbeddedMediaImage" alt="" src="https://scontent.cdninstagram.com/v/a.jpg?x=1&amp;y=2">'
    assert photos.instagram_embed_items(html)[1] == [("https://scontent.cdninstagram.com/v/a.jpg?x=1&y=2", "photo")]
    assert photos.key_for("https://x.com/a/status/123456") == "photos:x:123456"


def test_album_sending_groups_and_falls_back(tmp_path):
    from pyrogram import errors as tg_errors

    from bot.tg.pipeline import Pipeline

    calls = []

    def msg(kind, n):
        return SimpleNamespace(id=n, **{kind: SimpleNamespace(file_id=f"F{n}")})

    class Client:
        n = 0
        reject_groups = False

        def _next(self, kind):
            Client.n += 1
            return msg(kind, Client.n)

        async def send_media_group(self, chat, media, reply_parameters=None):
            calls.append(("group", len(media), media[0].caption))
            if self.reject_groups:
                raise tg_errors.BadRequest("MEDIA_INVALID")
            return [self._next("photo" if type(m).__name__ == "InputMediaPhoto" else "video") for m in media]

        async def send_photo(self, chat, src, caption="", reply_parameters=None):
            calls.append(("photo", caption))
            return self._next("photo")

        async def send_document(self, chat, src, caption="", reply_parameters=None):
            calls.append(("document", caption))
            return self._next("document")

        send_video = send_animation = send_photo

    pipe = Pipeline(SimpleNamespace(client=Client()))
    files = []
    for i in range(12):
        f = tmp_path / f"{i}.jpg"
        f.write_bytes(b"x")
        files.append((f, "photo"))
    files.append((tmp_path / "big.jpg", "document"))
    ids, entries = run(pipe._send_album(1, files, "CAP", None))
    assert calls[0] == ("group", 10, "CAP") and calls[1] == ("group", 2, "") and calls[2] == ("document", "")
    assert len(ids) == 13 and entries[0]["cap"] == "CAP" and all(e["album"] for e in entries)
    assert entries[-1]["type"] == "document"
    calls.clear()
    Client.reject_groups = True
    ids, _ = run(pipe._send_album(1, files[:3], "CAP", None))
    assert [c[0] for c in calls] == ["group", "photo", "photo", "photo"] and calls[1] == ("photo", "CAP")
    assert len(ids) == 3
