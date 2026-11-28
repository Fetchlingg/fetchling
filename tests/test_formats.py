"""Offline tests for yt-dlp metadata and format selection."""

import pytest

from bot.formats import (
    audio_languages,
    direct_links,
    format_table,
    language_name,
    multi_audio_selector,
    subtitle_languages,
    video_selector,
)


def _format(label, *, vcodec="none", acodec="none", ext="mp4", protocol="https", **fields):
    return {
        "format_id": label,
        "vcodec": vcodec,
        "acodec": acodec,
        "ext": ext,
        "protocol": protocol,
        "url": f"https://media.invalid/{label}",
        **fields,
    }


def test_audio_languages_prefers_audio_only_and_the_original_note():
    info = {
        "formats": [
            _format("dub-nl", acodec="opus", language="nl", format_note="medium, DRC", language_preference=5),
            _format("dub-fr", acodec="opus", language="fr", format_note="Français, dubbed"),
            _format("original", acodec="opus", language="en-US", format_note="English (original)"),
            _format("original-alt", acodec="aac", language="en-US", format_note=None),
            _format("combined", vcodec="avc1", acodec="aac", language="es", height=720),
        ]
    }
    assert audio_languages(info) == [
        {"code": "en-US", "name": "English", "original": True},
        {"code": "nl", "name": "Dutch", "original": False},
        {"code": "fr", "name": "Français", "original": False},
    ]


def test_audio_languages_falls_back_to_combined_and_language_preference():
    english = _format("english", vcodec="avc1", acodec="aac", language="en-GB", language_preference=2)
    spanish = _format("spanish", vcodec="avc1", acodec="aac", language="es", language_preference=9)
    assert audio_languages({"formats": [english, spanish]}) == [
        {"code": "es", "name": "Spanish", "original": True},
        {"code": "en-GB", "name": "English", "original": False},
    ]
    spanish["language_preference"] = 2
    assert [track["original"] for track in audio_languages({"formats": [english, spanish]})] == [False, False]
    assert audio_languages({"formats": [english, english]}) == []
    assert language_name("pt-BR") == "Portuguese"
    assert language_name("und-x") == "und-x"


def test_subtitle_languages_filters_and_limits_auto_captions():
    info = {
        "subtitles": {"pt-BR": [], "live_chat": [], "en": []},
        "automatic_captions": {"nl-en": [], "fr": [], "de-orig": [], "en-US": [], "en": []},
    }
    assert subtitle_languages(info) == {"manual": ["en", "pt-BR"], "auto": ["de-orig", "en", "fr"]}
    many_codes = [f"x{index:02}" for index in range(25)]
    info["automatic_captions"] = dict.fromkeys(reversed(many_codes), [])
    assert subtitle_languages(info)["auto"] == many_codes[:20]


@pytest.mark.parametrize(
    ("codec", "codec_filter"),
    [
        ("", ""),
        ("avc", "[vcodec^=avc1]"),
        ("av1", "[vcodec^=av01]"),
        ("vp9", "[vcodec~='^vp0?9']"),
    ],
)
def test_video_selector_has_height_and_preference_fallbacks(codec, codec_filter):
    selector = video_selector(720, codec, "en-US")
    assert len(selector) < 400
    assert f"bv[height<=720]{codec_filter}" in selector
    assert "+ba[language=en-US]/" in selector
    assert selector.endswith("bv*[height<=720]+ba/b[height<=720]/b")
    assert "[height" not in video_selector(0, codec)


def test_multi_audio_selector_skips_empty_and_duplicate_languages_and_limits_tracks():
    langs = ["", "en", "nl", "en", "fr", "de", "es"]
    assert multi_audio_selector(1080, langs) == (
        "bv[height<=1080]+ba[language=en]+ba[language=nl]+ba[language=fr]+ba[language=de]"
    )
    assert multi_audio_selector(720, [""], "avc") == video_selector(720, "avc")


def test_selectors_parse_and_select_formats_offline():
    yt_dlp = pytest.importorskip("yt_dlp")
    ydl = yt_dlp.YoutubeDL(
        {
            "quiet": True,
            "check_formats": False,
            "allow_multiple_audio_streams": True,
            "merge_output_format": "mkv",
        }
    )
    for codec in ("", "avc", "av1", "vp9"):
        ydl.build_format_selector(video_selector(720, codec, "en-US"))
        ydl.build_format_selector(multi_audio_selector(1080, ["en-US", "nl"], codec))

    context = {
        "formats": [
            _format("dutch", acodec="opus", language="nl", ext="webm"),
            _format("english", acodec="aac", language="en-US", ext="m4a"),
            _format("vp-short", vcodec="vp9", height=480, ext="webm"),
            _format("vp-long", vcodec="vp09.00.51.08", height=540, ext="webm"),
            _format("avc-video", vcodec="avc1.640020", height=720),
            _format("large", vcodec="av01.0.08M.08", height=1080),
            _format("combined", vcodec="avc1", acodec="aac", height=720),
        ],
        "incomplete_formats": False,
        "has_merged_format": True,
    }

    def select(selector):
        return [fmt["format_id"] for fmt in ydl.build_format_selector(selector)(context)]

    assert select(video_selector(720, "avc", "nl")) == ["avc-video+dutch"]
    assert select(video_selector(720, "av1", "nl")) == ["avc-video+dutch"]
    assert select(video_selector(0, "av1", "nl")) == ["large+dutch"]
    assert select(video_selector(720, "vp9", "nl")) == ["vp-long+dutch"]
    context["formats"].pop(3)
    assert select(video_selector(720, "vp9", "es")) == ["vp-short+english"]
    assert select(multi_audio_selector(720, ["en-US", "nl"], "av1")) == ["avc-video+english+dutch"]
    context["formats"].append(_format("combined-av1", vcodec="av01", acodec="aac", language="nl", height=720))
    assert select(video_selector(720, "av1", "nl")) == ["combined-av1"]


def test_format_table_filters_orders_and_describes_formats():
    info = {
        "duration": 10,
        "formats": [
            _format("audio-lo", acodec="mp4a.40.2", abr=96, ext="m4a"),
            _format("audio-hi", acodec="opus", abr=160, ext="webm", language="en", filesize_approx=3000),
            _format("high-low-rate", vcodec="av01.0.08M.08", height=1080, tbr=1200),
            _format("high-high-rate", vcodec="avc1.640028", height=1080, tbr=1500),
            _format("duplicate-hls", vcodec="avc1", height=1080, protocol="m3u8", tbr=2000),
            _format("unique-hls", vcodec="vp09.00.51.08", height=540, protocol="m3u8_native"),
            _format(
                "combined",
                vcodec="avc1",
                acodec="aac",
                height=720,
                tbr=1000,
                filesize=2500,
                filesize_approx=3000,
                format_note="  " + "a" * 40,
            ),
            _format("board-ext", ext="mhtml", vcodec="avc1", height=2160),
            _format("board-note", format_note="Storyboard", vcodec="avc1", height=2160),
        ],
    }
    rows = format_table(info)
    assert [row["id"] for row in rows] == [
        "high-high-rate",
        "high-low-rate",
        "combined",
        "unique-hls",
        "audio-hi",
        "audio-lo",
    ]
    assert rows[0]["size"] == 1500 * 10 * 125
    assert rows[1]["codec"] == "av1"
    assert rows[2] == {
        "id": "combined",
        "kind": "video+audio",
        "res": "720p",
        "codec": "avc",
        "ext": "mp4",
        "size": 2500,
        "lang": "",
        "note": "a" * 30,
    }
    assert rows[3]["codec"] == "vp9"
    assert rows[4] == {
        "id": "audio-hi",
        "kind": "audio",
        "res": "",
        "codec": "opus",
        "ext": "webm",
        "size": 3000,
        "lang": "en",
        "note": "",
    }
    assert rows[5]["codec"] == "mp4a"
    assert rows[5]["size"] is None
    assert format_table(info, limit=2) == rows[:2]


def test_direct_links_prefers_combined_and_falls_back_to_separate():
    combined = _format("combined", vcodec="avc1", acodec="aac", height=1080)
    video = _format("video", vcodec="avc1", height=720, tbr=600)
    audio = _format("audio", acodec="opus", ext="webm", abr=128)
    info = {
        "formats": [
            combined,
            video,
            audio,
            _format("low-video", vcodec="avc1", height=480, tbr=1000),
            _format("low-audio", acodec="aac", abr=96),
            _format("cookie-field", vcodec="avc1", acodec="aac", height=720, cookies="required"),
            _format("cookie-header", vcodec="avc1", acodec="aac", height=720, http_headers={"cOoKiE": ""}),
            _format("non-http", vcodec="avc1", acodec="aac", height=720, url="file:///video"),
            _format("hls", vcodec="avc1", acodec="aac", height=720, protocol="m3u8_native"),
        ]
    }
    assert direct_links(info) == [
        {"kind": "video+audio", "url": combined["url"], "height": 1080, "ext": "mp4"},
    ]
    assert direct_links(info, height=720) == [
        {"kind": "video", "url": video["url"], "height": 720, "ext": "mp4"},
        {"kind": "audio", "url": audio["url"], "height": None, "ext": "webm"},
    ]


def test_direct_links_allows_a_manifest_when_it_is_the_only_option():
    hls = _format("hls", vcodec="avc1", acodec="aac", height=540, protocol="m3u8_native")
    blocked = _format("blocked", vcodec="avc1", acodec="aac", height=720, protocol="dash", cookies="required")
    assert direct_links({"formats": [hls, blocked]}, height=720) == [
        {"kind": "video+audio", "url": hls["url"], "height": 540, "ext": "mp4"},
    ]
    assert direct_links({"formats": [blocked]}) == []


def test_missing_metadata_is_safe():
    assert audio_languages({"formats": None}) == []
    assert subtitle_languages({"subtitles": None}) == {"manual": [], "auto": []}
    assert direct_links({"formats": [None, {"vcodec": "avc1", "url": None}]}) == []
    assert format_table({"formats": [None, {}], "duration": None}) == []
    assert format_table({"formats": [{"acodec": "opus", "vcodec": None, "format_note": None}]}) == [
        {"id": "", "kind": "audio", "res": "", "codec": "opus", "ext": "", "size": None, "lang": "", "note": ""},
    ]
