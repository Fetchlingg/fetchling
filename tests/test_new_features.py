"""Advanced mode, dub/codec/MKV choices, stream links, tags, channel join and proxy rotation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from bot.downloader import Choice, Downloader
from bot.tg import keyboards as kb
from bot.tg.ctx import UserSettings

SID = "AbCdEfGh"


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


# ---------------------------------------------------------------- choice tokens


@pytest.mark.parametrize(
    "choice",
    [
        Choice("video", height=1080, alang="nl"),
        Choice("video", height=720, codec="av1"),
        Choice("video", height=2160, mkv=True, as_document=True, slangs="en+nl"),
        Choice("video", height=480, subs=True, slangs="en", codec="vp9", alang="pt-BR", section="10-20.5"),
        Choice("audio", audio_fmt="mp3", alang="ja"),
    ],
)
def test_choice_token_roundtrip(choice):
    tok = choice.token()
    assert len(tok) <= 64
    assert Choice.parse(tok) == choice


def test_choice_normalizes_meaningless_fields():
    a = Choice("audio", audio_fmt="m4a", codec="av1", mkv=True, slangs="en")
    assert (a.codec, a.mkv, a.slangs) == ("", False, "")
    assert Choice("video", slangs="en").slangs == ""  # no subtitles asked for
    for bad in (dict(codec="h265"), dict(alang="e n"), dict(slangs="EN;rm")):
        with pytest.raises(ValueError):
            Choice("video", **bad)


def _dl():
    dl = Downloader.__new__(Downloader)
    dl.cfg = NS(youtube_proxy="", proxy="", proxy_pool=())
    return dl


def test_format_opts_for_dubs_codecs_and_mkv():
    dl = _dl()
    o = dl._build_format_opts(Choice("audio", audio_fmt="m4a", alang="de"), None, 10**9, 1080, True)
    assert o["format"].startswith("ba[language=de]/")
    o = dl._build_format_opts(Choice("video", height=720, codec="av1"), None, 10**9, 1080, True)
    assert o["merge_output_format"] == "mkv" and "vcodec:av01" in o["format_sort"]
    o = dl._build_format_opts(Choice("video", height=720), None, 10**9, 1080, True)
    assert o["format"] == "bv*+ba/b" and o["merge_output_format"] == "mp4"
    info = NS(
        raw={
            "formats": [
                {"format_id": "a1", "vcodec": "none", "acodec": "opus", "language": "en", "format_note": "original"},
                {"format_id": "a2", "vcodec": "none", "acodec": "opus", "language": "nl"},
                {"format_id": "v1", "vcodec": "avc1", "acodec": "none", "height": 720},
            ]
        }
    )
    o = dl._build_format_opts(Choice("video", height=720, mkv=True, slangs="en+nl"), info, 10**9, 1080, True)
    assert o["allow_multiple_audio_streams"] and o["merge_output_format"] == "mkv"
    assert o["subtitleslangs"] == ["en", "nl"]


def test_proxy_pool_rotates_and_youtube_proxy_wins():
    dl = _dl()
    dl.cfg = NS(youtube_proxy="", proxy="socks5://p0", proxy_pool=("socks5://w1", "socks5://w2"))
    assert [dl._proxy_for(False) for _ in range(3)] == ["socks5://w1", "socks5://w2", "socks5://w1"]
    dl.cfg = NS(youtube_proxy="socks5://yt", proxy="", proxy_pool=("socks5://w1",))
    assert dl._proxy_for(True) == "socks5://yt"
    dl.cfg = NS(youtube_proxy="", proxy="socks5://p0", proxy_pool=())
    assert dl._proxy_for(False) == "socks5://p0"


# ---------------------------------------------------------------- settings and keyboards


def test_settings_simple_by_default_and_advanced_adds_options():
    s = UserSettings()
    simple = callbacks(kb.settings_kb(s, 1080))
    assert "st:adv" in simple and "st:codec" not in simple and "st:alang" not in simple
    s.advanced = True
    adv = callbacks(kb.settings_kb(s, 1080))
    assert {"st:codec", "st:alang", "st:slang"} <= set(adv)
    assert len(adv) > len(simple)


def test_settings_validate_new_fields():
    s = UserSettings.from_dict({"advanced": 1, "codec": "av1", "audio_lang": "nl", "sub_langs": "en+nl"})
    assert (s.advanced, s.codec, s.audio_lang, s.sub_langs) == (True, "av1", "nl", "en+nl")
    assert UserSettings.from_dict(s.to_dict()) == s
    bad = UserSettings.from_dict({"codec": "x;rm", "audio_lang": "zz", "sub_langs": "all"})
    assert (bad.codec, bad.audio_lang, bad.sub_langs) == ("", "", "")


def test_quality_grid_shows_audio_row_only_with_dubs():
    opt = kb.QualityOption(720, 0) if hasattr(kb, "QualityOption") else None
    if opt is None:
        pytest.skip("no QualityOption")
    plain = callbacks(kb.quality_kb(SID, [opt]))
    assert f"al:{SID}" not in plain
    langs = [{"code": "en", "name": "English", "original": True}, {"code": "nl", "name": "Dutch"}]
    dub = callbacks(kb.quality_kb(SID, [opt], audio_langs=langs, alang="nl"))
    assert f"al:{SID}" in dub and f"mk:{SID}" in dub


def test_more_menu_hides_video_extras_for_audio():
    assert f"ln:{SID}" in callbacks(kb.more_kb(SID))
    assert f"ln:{SID}" not in callbacks(kb.more_kb(SID, video=False))
    for data in callbacks(kb.more_kb(SID, chapters=True, transcript=True)):
        assert len(data.encode()) <= 64


# ---------------------------------------------------------------- stream links never leak the server


@pytest.mark.parametrize(
    "url,ok",
    [
        ("https://rr3---sn-abc.googlevideo.com/videoplayback?expire=1&ip=203.0.113.9", False),
        ("https://cdn.example.com/v.mp4?token=abc&ip=203.0.113.9", False),
        ("https://cdn.example.com/hls/ip/203.0.113.9/v.m3u8", False),
        ("https://cdn.example.com/v.mp4?token=abc", True),
    ],
)
def test_streamable(url, ok):
    from bot.tg.handlers_download import _streamable

    assert _streamable(url) is ok


# ---------------------------------------------------------------- tags


def test_tags_split_and_keep_url_fragments():
    from bot.tags import format_tags, split_tags

    text, tags = split_tags("https://example.com/v#t=10 #Music #music #trip")
    assert tags == ["music", "trip"]
    assert "https://example.com/v#t=10" in text
    assert format_tags(tags) == "#music #trip"


def test_tags_go_under_caption():
    from bot.tg.pipeline import Pipeline

    pipe = Pipeline.__new__(Pipeline)
    pipe.ctx = NS(tags_for=lambda uid, url: ["trip"] if (uid, url) == (1, "u") else [])
    req = NS(user=NS(id=1), url="u")
    assert pipe._tagged(req, "Title").endswith("#trip")
    assert pipe._tagged(NS(user=NS(id=2), url="u"), "Title") == "Title"


def test_resending_a_link_without_tags_forgets_old_tags(tmp_path):
    from unittest.mock import AsyncMock

    from conftest import URL, setup

    from bot.tg.util import normalize_url

    async def go():
        ctx, flow, user = setup(tmp_path)
        flow.process_url = AsyncMock()
        await flow.handle_text_urls(user, user.id, URL + " #test", None)
        assert ctx.tags_for(user.id, normalize_url(URL)) == ["test"]
        await flow.handle_text_urls(user, user.id, URL, None)
        assert ctx.tags_for(user.id, normalize_url(URL)) == []
        await flow.handle_text_urls(user, user.id, URL + " #new", None)
        assert ctx.tags_for(user.id, normalize_url(URL)) == ["new"]

    asyncio.run(go())


def test_double_tap_on_the_same_quality_sends_once(tmp_path):
    from conftest import URL, setup

    from bot.tg.pipeline_types import Session

    async def go():
        ctx, flow, user = setup(tmp_path)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def slow_request(req):
            calls.append(req.choice.token())
            started.set()
            await release.wait()
            return True

        flow.pipe.request = slow_request
        sess = Session(user.id, URL, None)
        msg = NS(id=7, chat=NS(id=user.id))
        first = asyncio.create_task(flow.start_choice(user, sess, msg, kind="video", height=720))
        await started.wait()
        again = asyncio.create_task(flow.start_choice(user, sess, msg, kind="video", height=720))
        other = asyncio.create_task(flow.start_choice(user, sess, msg, kind="video", height=480))
        for _ in range(5):
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, again, other)
        assert len(calls) == 2 and calls[0] != calls[1]  # the second 720 tap was ignored
        await flow.start_choice(user, sess, msg, kind="video", height=720)  # a later tap works again
        assert len(calls) == 3

    asyncio.run(go())


def test_each_message_keeps_its_own_tags(tmp_path):
    """A download still running must not pick up the #tags of a later message with the same link."""
    from unittest.mock import AsyncMock

    from conftest import URL, setup

    async def go():
        ctx, flow, user = setup(tmp_path)
        seen = []
        flow.pipe.request = AsyncMock(side_effect=lambda req: seen.append(req.tags))
        await flow.handle_text_urls(user, -100, URL + " #public", None)
        await flow.handle_text_urls(user, user.id, URL + " #private", None)
        await flow.handle_text_urls(user, user.id, URL, None)
        assert seen == [["public"], ["private"], []]

    asyncio.run(go())


# ---------------------------------------------------------------- mandatory channel join


def _join_ctx(get_member):
    async def get_chat_member(chan, uid):
        return get_member(chan, uid)

    return NS(
        cfg=NS(join_channel="@chan", join_channel_url="", admin_ids={99}), client=NS(get_chat_member=get_chat_member)
    )


def test_join_check_member_states():
    from bot.tg.join_and_groups import JoinCheck

    calls = []

    def member(chan, uid):
        calls.append(uid)
        return NS(status="ChatMemberStatus.LEFT" if uid == 2 else "ChatMemberStatus.MEMBER")

    jc = JoinCheck(_join_ctx(member))
    assert asyncio.run(jc.is_member(1)) is True
    assert asyncio.run(jc.is_member(2)) is False
    assert asyncio.run(jc.is_member(99)) is True  # the owner is never asked
    asyncio.run(jc.is_member(1))
    assert calls == [1, 2]  # cached
    assert "jc" in callbacks(jc.markup())


def test_join_check_fails_open_when_bot_cannot_check():
    from bot.tg.join_and_groups import JoinCheck

    class ChatAdminRequired(Exception):
        pass

    def boom(chan, uid):
        raise ChatAdminRequired()

    assert asyncio.run(JoinCheck(_join_ctx(boom)).is_member(5)) is True

    class UserNotParticipant(Exception):
        pass

    def nope(chan, uid):
        raise UserNotParticipant()

    assert asyncio.run(JoinCheck(_join_ctx(nope)).is_member(5)) is False


def test_join_off_without_channel():
    from bot.tg.join_and_groups import JoinCheck

    ctx = _join_ctx(lambda c, u: 1 / 0)
    ctx.cfg.join_channel = ""
    assert JoinCheck(ctx).channel is None
    assert asyncio.run(JoinCheck(ctx).is_member(5)) is True


# ---------------------------------------------------------------- uvloop


def test_fast_event_loop_can_be_turned_off(monkeypatch):
    from bot import __main__ as m

    monkeypatch.setenv("FETCHLING_NO_UVLOOP", "1")
    assert m._fast_event_loop() is None


# ---------------------------------------------------------------- wait sticker


def test_wait_sticker_picks_the_utyaduck_folder_duck():
    from bot.tg.wait_sticker import PACK, pick_document

    assert PACK == "UtyaDuck"
    assert pick_document([("🦆", [1, 2]), ("📁", [2]), ("🐘", [2])]) == 2
    assert pick_document([("🙂", [1])]) is None
