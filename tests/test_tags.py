"""Tests for bot.tags."""

from __future__ import annotations

from bot.tags import TAG_RE, format_tags, split_tags


def test_plain_tags() -> None:
    text, tags = split_tags("cool video #music #chill_vibes #2026")
    assert text == "cool video"
    assert tags == ["music", "chill_vibes", "2026"]


def test_tags_next_to_url() -> None:
    text, tags = split_tags("#intro https://example.com/watch?v=1 #music #live")
    assert text == "https://example.com/watch?v=1"
    assert tags == ["intro", "music", "live"]


def test_url_with_fragment_untouched() -> None:
    text, tags = split_tags("check https://example.com/page#section and page#anchor #saved")
    assert text == "check https://example.com/page#section and page#anchor"
    assert tags == ["saved"]
    assert TAG_RE.search("https://example.com/page#section") is None
    assert TAG_RE.search("page#anchor") is None


def test_duplicate_and_uppercase_tags() -> None:
    text, tags = split_tags("clip #Music #ROCK #music #Rock #jazz")
    assert text == "clip"
    assert tags == ["music", "rock", "jazz"]


def test_limit() -> None:
    text, tags = split_tags("post #a #b #a #c #d", limit=2)
    assert text == "post"
    assert tags == ["a", "b"]

    text_zero, tags_zero = split_tags("post #a #b", limit=0)
    assert text_zero == "post"
    assert tags_zero == []


def test_unicode_tags() -> None:
    text, tags = split_tags("track #muziek #Музыка #muziek")
    assert text == "track"
    assert tags == ["muziek", "музыка"]


def test_empty_input() -> None:
    assert split_tags("") == ("", [])
    assert split_tags("   \n\t  ") == ("", [])
    assert split_tags("#only") == ("", ["only"])


def test_tag_length_bounds() -> None:
    max_tag = "a" * 32
    too_long = "a" * 33
    assert TAG_RE.findall(f"# #{max_tag} #{too_long}") == [max_tag]


def test_format_tags() -> None:
    assert format_tags(["a", "b"]) == "#a #b"
    assert format_tags([]) == ""
