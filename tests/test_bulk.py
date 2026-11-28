import pytest

from bot.bulk import links_from_file, links_from_text


def test_order_and_dedup_case_insensitive_host():
    text = "a https://Example.com/x b https://example.com/x c https://b.org/y"
    assert links_from_text(text) == ["https://Example.com/x", "https://b.org/y"]


def test_punctuation_stripped():
    text = "see (https://a.com/p), then https://b.com/q! and 'https://c.com/r'. Also https://d.com/s?"
    assert links_from_text(text) == [
        "https://a.com/p", "https://b.com/q", "https://c.com/r", "https://d.com/s"]


def test_balanced_paren_kept():
    assert links_from_text("https://en.wikipedia.org/wiki/X_(y)") == [
        "https://en.wikipedia.org/wiki/X_(y)"]


def test_limit():
    text = " ".join(f"https://a.com/{i}" for i in range(10))
    assert len(links_from_text(text, limit=3)) == 3


def test_non_http_ignored():
    assert links_from_text("ftp://a.com/x mailto:a@b.c example.com javascript:1") == []


def test_file_decode_and_cap():
    assert links_from_file(b"https://a.com/1\n\xffhttps://a.com/2\n") == [
        "https://a.com/1", "https://a.com/2"]
    with pytest.raises(ValueError):
        links_from_file(b"x" * 100, max_bytes=50)
