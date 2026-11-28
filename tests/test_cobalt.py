"""Offline cobalt HTTP and fallback contracts. All network responses are faked."""

import asyncio
import io
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot import cobalt, mirrors, photos, provider_stats
from bot import downloader as dlmod
from bot.downloader import Choice, Downloader, ProgressState
from bot.errors import UserFacingError
from bot.tg.health import Health

SOURCE = "https://www.tiktok.com/@scout2015/video/6718335390845095173"
IG = "https://www.instagram.com/p/ABCde_123/"
X = "https://x.com/example/status/1234567890123456789"
API = "http://127.0.0.1:19004/"
TUNNEL = API + "tunnel?id=opaque"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))])


class Response(io.BytesIO):
    def __init__(self, body=b"", status=200, headers=None):
        super().__init__(json.dumps(body).encode() if isinstance(body, (dict, list)) else body)
        self.status = status
        self.headers = headers or {}


class Opener:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def open(self, req, timeout):
        self.calls.append((req, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def client(data, **kw):
    return cobalt.Client(API, "secret", opener=Opener(Response(data, **kw)))


def raises_code(code, call):
    with pytest.raises(UserFacingError) as caught:
        call()
    assert caught.value.code == code


@pytest.mark.parametrize("status,url", [("tunnel", TUNNEL), ("redirect", "https://video.twimg.com/video.mp4")])
def test_status_and_headers(status, url):
    c = client({"status": status, "url": url, "filename": "../../evil.mp4"})
    info = c.request(X, height=500)
    assert info["_mirror"] == "cobalt" and info["id"] == "1234567890123456789"
    assert info["extractor_key"] == "Twitter" and info["formats"][0]["url"] == url
    req, timeout = c.opener.calls[0]
    assert req.get_method() == "POST" and timeout == cobalt.API_TIMEOUT
    assert req.get_header("Accept") == "application/json"
    assert req.get_header("Content-type") == "application/json"
    assert req.get_header("Authorization") == "Api-Key secret"
    body = json.loads(req.data)
    assert body["alwaysProxy"] is True and body["localProcessing"] == "disabled"
    assert body["videoQuality"] == "480" and body["downloadMode"] == "auto"


def test_audio_mode_and_picker_sound():
    c = client({"status": "picker", "picker": [{"type": "photo", "url": TUNNEL}], "audio": TUNNEL})
    info = c.request(SOURCE, mode="audio")
    assert json.loads(c.opener.calls[0][0].data)["downloadMode"] == "audio"
    assert info["ext"] == "mp3" and info["formats"][0]["vcodec"] == "none"
    assert not info["_cobalt_picker"] and info["_cobalt_items"][0]["type"] == "audio"


def test_picker_preserves_all_items_and_ignores_thumb():
    c = client(
        {
            "status": "picker",
            "picker": [
                {"type": t, "url": TUNNEL + str(i), "thumb": "http://169.254.169.254/secrets"}
                for i, t in enumerate(("photo", "video", "gif"))
            ],
        }
    )
    info = c.request(IG)
    assert info["_cobalt_picker"] and info["id"] == "ABCde_123"
    assert [item["type"] for item in info["_cobalt_items"]] == ["photo", "video", "gif"]


@pytest.mark.parametrize(
    "data,code",
    [
        ({"status": "error", "error": {"code": "error.api.content.private"}}, "login_required"),
        ({"status": "error", "error": {"code": "error.api.content.age_restricted"}}, "login_required"),
        ({"status": "error", "error": {"code": "error.api.rate_limit"}}, "rate_limited"),
        ({"status": "error", "error": {"code": "error.api.content.too_long_duration"}}, "too_large"),
        ({"status": "error", "error": {"code": "error.api.content.geo"}}, "geo"),
        ({"status": "error", "error": {"code": "error.api.fetch.timeout"}}, "timeout"),
        ({"status": "error", "error": {"code": "error.api.content.not_found"}}, "not_found"),
        ({"status": "error", "error": {"code": "error.api.fetch.empty"}}, "bot_check"),
        ({"status": "error", "error": {"code": "api.auth.key.invalid"}}, "bot_check"),
        ({"status": "error", "error": {"code": "error.api.auth.key.not_found"}}, "bot_check"),
        ({"status": "error", "error": {"code": "error.api.content.too_long"}}, "too_large"),
        ({"status": "error", "error": {"code": "error.api.content.video.region"}}, "geo"),
        ({"status": "error", "error": {"code": "error.api.content.video.live"}}, "live"),
        ({"status": "error", "error": {"code": "error.api.timed_out"}}, "timeout"),
        ({"status": "error", "error": {"code": "error.api.service.audio_not_supported"}}, "unsupported"),
        ({"status": "error", "error": {"code": "error.api.content.paid"}}, "login_required"),
        ({"status": "error", "error": {"code": "error.api.service.disabled"}}, "unsupported"),
        ({"status": "error", "error": "malformed"}, "bot_check"),
        ({"status": "local-processing", "tunnel": [TUNNEL]}, "unsupported"),
        ({"status": "unknown"}, "unsupported"),
        ({"status": "picker", "picker": []}, "not_found"),
        ({"status": "picker", "picker": [{"type": "photo", "url": TUNNEL}] * 41}, "not_found"),
        ({"status": "picker", "picker": [{"type": "html", "url": TUNNEL}]}, "unsupported"),
        ({"status": "picker", "picker": ["bad"]}, "unsupported"),
        ({"status": "tunnel"}, "unsupported"),
        ([], "bot_check"),
    ],
)
def test_error_variants(data, code):
    raises_code(code, lambda: client(data).request(SOURCE))


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:19005/tunnel",
        "http://169.254.169.254/",
        "https://evil.example/",
        "https://video.twimg.com.evil.example/file",
        "file:///etc/passwd",
        "https://user:pass@video.twimg.com/file",
        "https://video.twimg.com:444/file",
    ],
)
def test_foreign_origins_rejected(url):
    raises_code("unsupported", lambda: client({"status": "redirect", "url": url}).request(X))


def test_tunnel_cannot_change_origin_even_to_cdn():
    raises_code("unsupported", lambda: client({"status": "tunnel", "url": "https://video.twimg.com/file"}).request(X))


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.1:9000",
        "http://localhost:9000",
        "https://example.com/sub",
        "https://example.com/?key=x",
        "https://user:pass@example.com",
        "file:///x",
    ],
)
def test_bad_config(url):
    with pytest.raises(ValueError):
        cobalt.Client(url)


def test_loopback_exception_is_exact_and_not_global(monkeypatch):
    from bot.netguard import guard_url

    guard_url(TUNNEL, allow_loopback=True)
    raises_code("unsupported", lambda: guard_url(TUNNEL))
    raises_code("unsupported", lambda: guard_url("http://10.0.0.1", allow_loopback=True))
    c = cobalt.Client("https://cobalt.example")
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("10.0.0.2", 443))])
    raises_code("unsupported", lambda: c.check_url("https://cobalt.example/tunnel"))


def test_api_does_not_follow_redirect_or_accept_huge_json():
    raises_code(
        "unsupported", lambda: client(b"", status=302, headers={"Location": "https://evil.example/"}).request(X)
    )
    raises_code("too_large", lambda: client(b"x" * (cobalt.JSON_CAP + 1)).request(SOURCE))
    raises_code("bot_check", lambda: client(b"not-json").request(SOURCE))
    raises_code("rate_limited", lambda: client({}, status=429).request(SOURCE))


@pytest.mark.parametrize("phase", ["open", "read"])
def test_api_timeouts(phase):
    class Slow(Response):
        def read1(self, n):
            raise TimeoutError()

    opener = Opener(TimeoutError() if phase == "open" else Slow())
    c = cobalt.Client(API, opener=opener)
    raises_code("timeout", lambda: c.request(SOURCE))


def test_download_validated_redirect_and_no_key(tmp_path):
    c = cobalt.Client(
        API,
        "secret",
        opener=Opener(
            Response(status=302, headers={"Location": "https://video.twimg.com/a.mp4"}),
            Response(b"media", headers={"Content-Length": "5", "Content-Type": "video/mp4"}),
        ),
    )
    path = c.download(TUNNEL, tmp_path / "safe.mp4", site="x", max_bytes=10)
    assert path.read_bytes() == b"media"
    assert all(req.get_header("Authorization") is None for req, _ in c.opener.calls)


@pytest.mark.parametrize(
    "response,code",
    [
        (lambda: Response(status=302, headers={"Location": "https://evil.example/"}), "unsupported"),
        (lambda: Response(b"x", headers={"Content-Length": "11"}), "too_large"),
        (lambda: Response(b"x" * 11), "too_large"),
        (lambda: Response(b""), "not_found"),
        (lambda: Response(b"x", headers={"Content-Length": "2"}), "not_found"),
        (lambda: Response(b"x", headers={"Content-Length": "-1"}), "unsupported"),
        (lambda: Response(b"x", headers={"Content-Length": "invalid"}), "unsupported"),
        (lambda: Response(b"html", headers={"Content-Type": "text/html"}), "unsupported"),
        (lambda: Response(b"m3u8", headers={"Content-Type": "application/vnd.apple.mpegurl"}), "unsupported"),
        (lambda: Response(b"", status=429), "rate_limited"),
    ],
)
def test_download_rejects_unsafe_and_removes_partial(tmp_path, response, code):
    c = cobalt.Client(API, opener=Opener(response()))
    dest = tmp_path / "partial.mp4"
    raises_code(code, lambda: c.download(TUNNEL, dest, site="x", max_bytes=10))
    assert not dest.exists()
    assert len(c.opener.calls) == 1


def test_download_deadline_and_cancel(tmp_path, monkeypatch):
    c = cobalt.Client(API, opener=Opener(Response(b"1234")))
    ticks = iter((0, 0, 0, 100))
    monkeypatch.setattr(cobalt.time, "monotonic", lambda: next(ticks))
    dest = tmp_path / "p"
    raises_code("timeout", lambda: c.download(TUNNEL, dest, site="x", max_bytes=10))
    assert not dest.exists()
    monkeypatch.undo()
    cancel = threading.Event()
    cancel.set()
    raises_code("cancelled", lambda: c.download(TUNNEL, dest, site="x", max_bytes=10, cancel=cancel))


def downloader(c=None):
    dl = Downloader.__new__(Downloader)
    dl.cobalt = c
    dl.cfg = NS(use_mirrors=True)
    dl._hard_cap = 1000000
    return dl


def test_provider_order_and_disabled(monkeypatch):
    order = []
    c = NS(request=lambda *a, **kw: order.append("cobalt") or {"_mirror": "cobalt"})
    dl = downloader(c)
    monkeypatch.setattr(mirrors, "find_video", lambda url: order.append("mirror"))
    assert dl._mirror_info(SOURCE, "bot_check")["_mirror"] == "cobalt"
    assert order == ["mirror", "cobalt"]
    order.clear()
    monkeypatch.setattr(mirrors, "find_video", lambda url: order.append("mirror") or {"_mirror": "tnktok.com"})
    assert dl._mirror_info(SOURCE, "bot_check")["_mirror"] == "tnktok.com"
    assert order == ["mirror"]
    dl.cobalt = None
    monkeypatch.setattr(mirrors, "find_video", lambda url: None)
    assert dl._mirror_info(SOURCE, "bot_check") is None


def test_x_provider_order(monkeypatch):
    order = []
    dl = downloader(NS(request=lambda *a, **kw: order.append("cobalt") or {"_mirror": "cobalt"}))
    monkeypatch.setattr(dl, "_x_mirror_info", lambda url: order.append("x-mirrors"))
    dl._mirror_info(X, "not_found")
    assert order == ["x-mirrors", "cobalt"]


def test_mirrors_provider_list_includes_optional_cobalt(monkeypatch):
    order = []
    monkeypatch.setitem(mirrors._SITES, "tiktok", lambda *a: order.append("tnktok"))
    c = NS(request=lambda *a, **kw: order.append("cobalt") or {"_mirror": "cobalt"})
    assert mirrors.find_video(SOURCE, cobalt=c)["_mirror"] == "cobalt"
    assert order == ["tnktok", "cobalt"]


def test_specific_error_preserved_or_improved(monkeypatch):
    def fail(*args, **kw):
        raise UserFacingError("login_required", "private")

    dl = downloader(NS(request=fail))
    monkeypatch.setattr(mirrors, "find_video", lambda url: None)
    assert dl._mirror_info(SOURCE, "rate_limited") is None
    raises_code("login_required", lambda: dl._mirror_info(SOURCE, "generic"))
    assert dlmod.map_error(Exception("Instagram sent an empty media response")).code == "bot_check"


def test_picker_uses_album_path(monkeypatch):
    dl = downloader(NS(request=lambda *a, **kw: {"_cobalt_picker": True}))
    monkeypatch.setattr(mirrors, "find_video", lambda url: None)
    raises_code("not_found", lambda: dl._mirror_info(IG, "bot_check"))


def test_cobalt_not_offered_as_telegram_direct_url():
    dl = downloader()
    raw = {"_mirror": "cobalt"}
    info = NS(is_playlist=False, is_live=False, raw=raw, fetched_at=time.time())
    result = asyncio.run(dl.direct_url(SOURCE, Choice("video"), info, max_bytes=100, max_height=720, limit=100))
    assert result[0] is None and "guarded" in result[2]


def test_album_order_and_incomplete_rescue(tmp_path, monkeypatch):
    order = []
    f = photos.PhotoFetcher(None, cobalt=object())

    def mirror(*a):
        order.append("mirror")
        raise photos.IncompleteAlbum("second slide failed")

    def complete(*a):
        order.append("cobalt")
        return photos.Album("photos:instagram:ABCde_123", "all", [(tmp_path / "p.jpg", "photo")])

    monkeypatch.setattr(f, "_from_instagram_mirror", mirror)
    monkeypatch.setattr(f, "_from_cobalt", complete)
    monkeypatch.setattr(f, "_from_instagram_embed", lambda *a: order.append("embed"))
    assert f.fetch_sync(IG, tmp_path, 100, threading.Event()).complete
    assert order == ["mirror", "cobalt"]


def test_failed_complete_album_never_downgrades_to_preview(tmp_path, monkeypatch):
    f = photos.PhotoFetcher(None, cobalt=object())
    monkeypatch.setattr(f, "_from_instagram_mirror", lambda *a: None)

    def fail(*a):
        raise UserFacingError("bot_check", "blocked")

    monkeypatch.setattr(f, "_from_cobalt", fail)
    monkeypatch.setattr(
        f,
        "_from_instagram_embed",
        lambda *a: photos.Album("p", "preview", [(tmp_path / "1.jpg", "photo")], complete=False),
    )
    raises_code("bot_check", lambda: f.fetch_sync(IG, tmp_path, 100, threading.Event()))


def test_picker_download_atomic_and_total_cap(tmp_path):
    c = client({"status": "picker", "picker": [{"type": "photo", "url": TUNNEL}] * 2})
    c.opener.responses.extend([Response(b"\xff\xd8\xff123"), Response(b"\xff\xd8\xff456")])
    f = photos.PhotoFetcher(None, cobalt=c)
    raises_code("too_large", lambda: f._from_cobalt(IG, tmp_path, 10, threading.Event()))
    assert not (tmp_path / "cobalt").exists()


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus", "flac"])
def test_local_postprocessing_uses_existing_audio_format(tmp_path, fmt):
    import yt_dlp

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required")
    source = tmp_path / "input.mp3"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3", str(source)],
        check=True,
        capture_output=True,
    )
    c = client({"status": "tunnel", "url": TUNNEL})

    def download_file(url, dest, **kw):
        shutil.copyfile(source, dest)
        return dest

    c.download = download_file
    dl = downloader(c)
    choice = Choice("audio", audio_fmt=fmt)
    with yt_dlp.YoutubeDL(
        {"quiet": True, "paths": {"home": str(tmp_path)}, **dl._build_format_opts(choice, None, 100000, 720, False)}
    ) as ydl:
        result = dl._cobalt_download(ydl, SOURCE, choice, 100000, 720, ProgressState(), threading.Event(), tmp_path)
    assert Path(result["filepath"]).suffix == "." + ("opus" if fmt == "opus" else fmt)
    assert Path(result["filepath"]).stat().st_size > 0
    assert result["_mirror"] == "cobalt"


@pytest.mark.parametrize(
    "choice,extra",
    [
        (Choice("video", section="0-1"), None),
        (Choice("video", subs=True), None),
        (Choice("video"), {"format": "worst"}),
    ],
)
def test_cobalt_never_silently_ignores_transform_options(tmp_path, choice, extra):
    dl = downloader(object())
    raises_code(
        "unsupported",
        lambda: dl._cobalt_download(
            None, SOURCE, choice, 100, 720, ProgressState(), threading.Event(), tmp_path, extra_opts=extra
        ),
    )


def test_provider_counters_threadsafe_and_health():
    provider_stats.record("cobalt-test", "lookup", True)
    provider_stats.record("cobalt-test", "lookup", False)
    provider_stats.record("cobalt-test", "file", True)
    counts = provider_stats.snapshot()
    assert counts["cobalt-test"]["lookup_ok"] >= 1
    counts["cobalt-test"]["lookup_ok"] = -99
    assert provider_stats.snapshot()["cobalt-test"]["lookup_ok"] >= 1
    h = Health(NS(db=NS(recent_downloads=AsyncMock(return_value=[])), downloader=NS(version="test")))
    h.run_once = AsyncMock(return_value=[])
    report = asyncio.run(h.report())
    assert "cobalt-test" in report and "Providers since restart" in report


@pytest.mark.parametrize("fresh,provider", [(True, "tnktok.com"), (False, "tnktok.com"), (True, "cobalt")])
def test_actual_download_fallback_after_file_failure(tmp_path, monkeypatch, fresh, provider):
    dl = downloader(object())
    dl.cookies = NS(job_cookiefile=lambda path: None)
    dl._common_opts = lambda **kw: {}
    dl._build_format_opts = lambda *a: {}
    dl._aria2c = None
    dl._install_size_selector = lambda *a: None
    dl._finalize = lambda *a: NS(files=[], total_size=5)
    info = NS(is_playlist=False, is_live=False, raw={"_mirror": provider}, fetched_at=time.time(), duration=None)
    calls = []

    class YDL:
        sanitize_info = staticmethod(lambda raw, *a: dict(raw))

        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def process_ie_result(self, raw, download):
            assert raw.get("_mirror") != "cobalt"
            calls.append("mirror-file")
            raise UserFacingError("bot_check", "file fetch blocked")

        def extract_info(self, *a, **kw):
            calls.append("yt-dlp")
            raise UserFacingError("bot_check", "blocked")

    monkeypatch.setattr(dlmod.yt_dlp, "YoutubeDL", YDL)
    dl._mirror_info = lambda *a: {"_mirror": "tnktok.com"}
    dl._cobalt_download = lambda *a, **kw: calls.append("cobalt-file") or {"_mirror": "cobalt"}
    dl._attempt(
        SOURCE,
        Choice("video"),
        info if fresh else None,
        1000,
        720,
        None,
        ProgressState(),
        threading.Event(),
        tmp_path,
        youtube=False,
        proxy=None,
        use_aria=False,
    )
    assert calls == (
        ["cobalt-file"]
        if provider == "cobalt"
        else (["mirror-file", "cobalt-file"] if fresh else ["yt-dlp", "mirror-file", "cobalt-file"])
    )


def test_instagram_partial_extraction_routes_to_full_album(tmp_path, monkeypatch):
    dl = downloader(NS(request=lambda *a, **kw: {"_cobalt_picker": True}))
    dl.cfg = NS(downloads_dir=tmp_path, playlist_max_items=50, fallback_proxy=None)
    dl.cookies = NS(job_cookiefile=lambda path: None)
    dl._mirror_first = {}
    dl._proxy_for = lambda *a: None
    dl._common_opts = lambda **kw: {}

    class YDL:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, *a, **kw):
            return {"id": "ABCde_123", "title": "only first video", "url": "https://scontent.cdninstagram.com/a.mp4"}

    monkeypatch.setattr(dlmod.yt_dlp, "YoutubeDL", YDL)
    monkeypatch.setattr(mirrors, "find_video", lambda *a: None)
    raises_code("not_found", lambda: dl._extract_sync(IG, False))


def test_mirror_first_keeps_cobalt_after_ytdlp(tmp_path, monkeypatch):
    order = []
    dl = downloader(
        NS(
            request=lambda *a, **kw: (
                order.append("cobalt")
                or {"id": "6718335390845095173", "title": "Tiktok", "formats": [{"url": TUNNEL}], "_mirror": "cobalt"}
            )
        )
    )
    dl.cfg = NS(downloads_dir=tmp_path, playlist_max_items=50, fallback_proxy=None, use_mirrors=True)
    dl.cookies = NS(job_cookiefile=lambda path: None)
    dl._mirror_first = {"tiktok": time.monotonic() + 900}
    dl._proxy_for = lambda *a: None
    dl._common_opts = lambda **kw: {}

    class YDL:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, *a, **kw):
            order.append("yt-dlp")
            raise UserFacingError("bot_check", "blocked")

    monkeypatch.setattr(dlmod.yt_dlp, "YoutubeDL", YDL)
    monkeypatch.setattr(mirrors, "find_video", lambda *a: order.append("mirror"))
    dl._extract_sync(SOURCE, False)
    assert order == ["mirror", "yt-dlp", "mirror", "cobalt"]


@pytest.mark.parametrize(
    "kind,body",
    [
        ("video", b"#EXTM3U\nhttps://evil.example"),
        ("audio", b"<MPD>https://evil.example</MPD>"),
        ("photo", b"not a photo"),
    ],
)
def test_disguised_manifests_never_reach_native_processing(tmp_path, kind, body):
    p = tmp_path / "file"
    p.write_bytes(body)
    raises_code("unsupported", lambda: cobalt.media_extension(p, kind))


@pytest.mark.parametrize(
    "body,ext",
    [
        (b"\xff\xd8\xff123", "jpg"),
        (b"\x89PNG\r\n\x1a\n123", "png"),
        (b"RIFF1234WEBP123", "webp"),
        (b"1234ftypavif123", "avif"),
    ],
)
def test_picker_photo_extension_sniffing(tmp_path, body, ext):
    p = tmp_path / "file.jpg"
    p.write_bytes(body)
    assert cobalt.media_extension(p, "photo") == ext


def test_x_mixed_media_uses_full_album_in_original_order():
    vx = {
        "user_name": "Creator",
        "text": "mixed",
        "media_extended": [
            {"type": "image", "url": "https://pbs.twimg.com/a.jpg"},
            {"type": "video", "url": "https://video.twimg.com/b.mp4"},
            {"type": "gif", "url": "https://video.twimg.com/c.mp4"},
        ],
    }
    assert dlmod.x_info_from_mirror("1", X, vx) is None
    title, items = photos.x_photo_items(vx)
    assert title == "Creator - mixed"
    assert [kind for _, kind in items] == ["photo", "video", "video"]
    assert [url.split("/")[-1] for url, _ in items] == ["a.jpg", "b.mp4", "c.mp4"]


def test_x_album_tries_second_fixer_before_cobalt(tmp_path, monkeypatch):
    f = photos.PhotoFetcher(None)
    calls = []

    def http(url):
        calls.append(url)
        return (
            (503, {}, "")
            if len(calls) == 1
            else (200, {}, json.dumps({"media_extended": [{"type": "image", "url": "https://pbs.twimg.com/a.jpg"}]}))
        )

    monkeypatch.setattr(mirrors, "http_get", http)
    monkeypatch.setattr(f, "_session", lambda: None)
    monkeypatch.setattr(f, "_download_all", lambda sess, items, *a: [(tmp_path / "a.jpg", "photo")])
    album = f._from_x(X, tmp_path, 100, threading.Event())
    assert album and len(calls) == 2


def test_media_read_timeout_deletes_partial_file(tmp_path):
    class TimeoutResponse(Response):
        def read1(self, n):
            raise TimeoutError()

    c = cobalt.Client(API, opener=Opener(TimeoutResponse()))
    p = tmp_path / "partial"
    raises_code("timeout", lambda: c.download(TUNNEL, p, site="x", max_bytes=10))
    assert not p.exists()


def test_empty_audio_tunnel_reuses_video_and_local_audio_processor(tmp_path):
    calls = []

    def request(url, mode, height):
        calls.append(mode)
        return {"id": "1", "title": "post", "url": TUNNEL, "ext": "mp3" if mode == "audio" else "mp4"}

    def download(url, dest, **kw):
        if dest.suffix == ".mp3":
            raise UserFacingError("not_found", "zero-byte tunnel")
        dest.write_bytes(b"1234ftypisom1234")

    dl = downloader(NS(request=request, download=download))

    class LocalYDL:
        params = {}

        def post_process(self, path, info):
            assert path.endswith(".mp4") and info["acodec"] == "aac"
            return info

    result = dl._cobalt_download(
        LocalYDL(), SOURCE, Choice("audio"), 1000, 720, ProgressState(), threading.Event(), tmp_path
    )
    assert calls == ["audio", "video"] and result["_mirror"] == "cobalt"


def test_private_audio_error_is_not_retried(tmp_path):
    def request(*a, **kw):
        raise UserFacingError("login_required", "private")

    c = NS(request=Mock(side_effect=request))
    dl = downloader(c)
    raises_code(
        "login_required",
        lambda: dl._cobalt_download(
            None, SOURCE, Choice("audio"), 1000, 720, ProgressState(), threading.Event(), tmp_path
        ),
    )
    assert c.request.call_count == 1


def test_cobalt_mp4_gif_is_sent_as_video(tmp_path):
    c = client({"status": "picker", "picker": [{"type": "gif", "url": TUNNEL}]})
    c.opener.responses.append(Response(b"1234ftypisom1234"))
    album = photos.PhotoFetcher(None, cobalt=c)._from_cobalt(X, tmp_path, 1000, threading.Event())
    assert album.items[0][0].suffix == ".mp4" and album.items[0][1] == "video"
