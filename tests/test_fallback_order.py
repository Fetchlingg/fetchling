"""Offline regression tests for X extraction and photo provider order."""

import socket
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from bot import downloader as dlmod
from bot import mirrors, photos, provider_stats
from bot.errors import UserFacingError

X = "https://x.com/example/status/123456789"
REDDIT = "https://www.reddit.com/gallery/abc123"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(provider_stats, "record", Mock())


@pytest.fixture
def extraction(tmp_path, monkeypatch):
    dl = dlmod.Downloader.__new__(dlmod.Downloader)
    dl.cfg = SimpleNamespace(downloads_dir=tmp_path, playlist_max_items=10, fallback_proxy=None, use_mirrors=True)
    dl.cookies = SimpleNamespace(job_cookiefile=lambda path: None)
    dl._mirror_first = {}
    dl._proxy_for = Mock(return_value=None)
    dl._common_opts = Mock(return_value={})
    ydl = MagicMock()
    monkeypatch.setattr(dlmod.yt_dlp, "YoutubeDL", Mock(return_value=ydl))
    monkeypatch.setattr(dl, "_x_mirror_info", Mock(return_value=None))
    return dl, ydl.__enter__.return_value.extract_info


@pytest.mark.parametrize("url", [X, X.replace("x.com", "twitter.com")])
def test_empty_x_formats_try_video_mirrors(extraction, url):
    dl, extract = extraction
    extract.return_value = {"id": "123456789", "formats": []}
    mirror = {"id": "123456789", "formats": [{"url": "https://video.twimg.com/clip.mp4", "ext": "mp4"}]}
    dl._x_mirror_info.return_value = mirror

    assert dl._extract_sync(url, True).raw is mirror
    dl._x_mirror_info.assert_called_once_with(url)


def test_empty_x_formats_can_still_reach_photo_path(extraction):
    dl, extract = extraction
    extract.return_value = {"id": "123456789", "formats": []}

    with pytest.raises(UserFacingError) as exc:
        dl._extract_sync(X, False)

    assert exc.value.code == "not_found"
    assert photos.worth_trying(exc.value.code, X)
    dl._x_mirror_info.assert_called_once_with(X)


@pytest.mark.parametrize(
    ("url", "metadata"),
    [
        ("https://example.com/post/123456789", {"formats": []}),
        (X, {"formats": [], "is_live": True}),
        (X, {"formats": [], "live_status": "is_live"}),
        (X, {"formats": [], "live_status": "is_upcoming"}),
        (X, {"formats": [], "_type": "playlist", "entries": []}),
        (X, {"formats": [], "_type": "multi_video", "entries": []}),
        (X, {"url": "https://video.twimg.com/clip.mp4", "ext": "mp4"}),
        (X, {"formats": [{"url": "https://video.twimg.com/clip.mp4", "ext": "mp4"}]}),
    ],
)
def test_extraction_keeps_existing_results(extraction, url, metadata):
    dl, extract = extraction
    extract.return_value = {"id": "123456789", **metadata}
    dl._mirror_info = Mock(wraps=dl._mirror_info)

    assert dl._extract_sync(url, True).raw is extract.return_value
    dl._mirror_info.assert_not_called()


@pytest.mark.parametrize("use_mirrors", [True, False])
def test_x_photo_tries_gallery_dl_after_mirrors(tmp_path, monkeypatch, use_mirrors):
    order = Mock()
    order.http_get.side_effect = [OSError("mirror unavailable"), (404, {}, "")]
    monkeypatch.setattr(mirrors, "http_get", order.http_get)
    fetcher = photos.PhotoFetcher(None, use_mirrors=use_mirrors)
    monkeypatch.setattr(fetcher, "_session", Mock())
    album = photos.Album("photos:x:123456789", "X photos", [(tmp_path / "01.jpg", "photo")])

    def gallery(*args):
        return order.gallery(*args)

    order.gallery.return_value = album
    monkeypatch.setattr(fetcher, "_from_gallery_dl", gallery)
    cancel = threading.Event()

    assert fetcher.fetch_sync(X, tmp_path, 100, cancel) is album
    mirror_calls = [
        call.http_get("https://api.fxtwitter.com/status/123456789"),
        call.http_get("https://api.vxtwitter.com/Twitter/status/123456789"),
    ]
    assert order.mock_calls == (mirror_calls if use_mirrors else []) + [call.gallery(X, tmp_path, 100, cancel)]


@pytest.mark.parametrize("gallery_succeeds", [True, False])
def test_reddit_incomplete_album_tries_gallery_dl(tmp_path, monkeypatch, gallery_succeeds):
    fetcher = photos.PhotoFetcher(None)
    first = tmp_path / "001.jpg"
    first.write_bytes(b"first slide")
    post = {"title": "Two slides", "is_gallery": True, "media_metadata": {"first": {}, "second": {}}}
    monkeypatch.setattr(fetcher, "_session", Mock())
    monkeypatch.setattr(fetcher, "_get_json", Mock(return_value=[{"data": {"children": [{"data": post}]}}]))
    download = Mock(side_effect=[first, None])
    monkeypatch.setattr(fetcher, "_download", download)
    complete = photos.Album(
        "photos:reddit:abc123", "Two slides", [(tmp_path / "g" / f"{i}.jpg", "photo") for i in (1, 2)]
    )

    def gallery(*args):
        assert download.call_count == 2
        if not gallery_succeeds:
            raise photos.IncompleteAlbum("gallery-dl did not finish the post")
        return complete

    monkeypatch.setattr(fetcher, "_from_gallery_dl", gallery)
    album = fetcher.fetch_sync(REDDIT, tmp_path, 100, threading.Event())

    if gallery_succeeds:
        assert album is complete
    else:
        assert album == photos.Album("photos:reddit:abc123", "Two slides", [(first, "photo")], complete=False)
