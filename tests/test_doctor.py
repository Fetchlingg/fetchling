"""Unit tests for bot/tg/doctor.py (offline, no real Telegram or external binaries)."""

from __future__ import annotations

import asyncio
import http.client
import importlib.metadata
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pyrogram import enums
from pyrogram.types import Chat, Message, User

from bot.db import Database
from bot.tg import doctor
from bot.tg.doctor import Check, format_report, register_doctor, run_checks


class _FakeProc:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self._out = stdout
        self.returncode = returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._out, b""

    def kill(self) -> None:
        pass

    async def wait(self) -> int:
        return self.returncode


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def test_ffmpeg_git_build_runs_without_numeric_version(monkeypatch):
    async def start(exe, *_args, **_kwargs):
        return _FakeProc(f"{exe} version N-118000-gabcd Copyright\n".encode())

    monkeypatch.setattr(doctor, "_find_binary", lambda _cfg, name: name)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    check = asyncio.run(doctor._check_ffmpeg(SimpleNamespace()))
    assert check.ok and check.detail == "ffmpeg runs, ffprobe runs"


def _make_ctx(tmp_path: Path, **cfg_overrides: object) -> SimpleNamespace:
    bin_dir = tmp_path / "bin"
    dl_dir = tmp_path / "downloads"
    data_dir = tmp_path / "data"
    cookies_dir = tmp_path / "cookies"
    for d in (bin_dir, dl_dir, data_dir, cookies_dir):
        d.mkdir(parents=True, exist_ok=True)

    today_ver = datetime.now(timezone.utc).strftime("%Y.%m.%d")
    cfg_data: dict[str, object] = {
        "home_dir": tmp_path,
        "bin_dir": bin_dir,
        "downloads_dir": dl_dir,
        "data_dir": data_dir,
        "cookies_dir": cookies_dir,
        "admin_ids": frozenset({1001}),
        "use_aria2c": True,
        "pot_provider_url": "http://127.0.0.1:4416",
        "stt_api_key": "super-secret-ai-key",
        "translate_api_key": "super-secret-ai-key",
        "whisper_model": "",
        "proxy": "socks5://proxy.example.com:1080",
        "youtube_proxy": None,
        "fallback_proxy": None,
        "proxy_pool": (),
    }
    cfg_data.update(cfg_overrides)
    cfg = SimpleNamespace(**cfg_data)

    future = time.time() + 30 * 86400
    cookies = SimpleNamespace(
        status=lambda: [
            {"domain": "youtube.com", "count": 4, "expires": future, "latest": future, "file": "yt.txt"},
        ]
    )

    async def fake_stats() -> dict:
        return {}

    db = SimpleNamespace(stats=fake_stats)
    downloader = SimpleNamespace(version=today_ver)
    return SimpleNamespace(cfg=cfg, cookies=cookies, db=db, downloader=downloader)


@pytest.fixture(autouse=True)
def package_versions(monkeypatch):
    versions = {"bgutil-ytdlp-pot-provider": "1.2.3", "gallery-dl": "1.28.0"}

    def version(name):
        if name not in versions:
            raise importlib.metadata.PackageNotFoundError(name)
        return versions[name]

    monkeypatch.setattr(importlib.metadata, "version", version)
    return versions


def _mock_tools(monkeypatch, tmp_path: Path, available: dict[str, bytes]) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake_home"))

    def fake_which(name: str) -> str | None:
        return f"/fake/bin/{name}" if name in available else None

    async def fake_exec(exe: str, *_args: str, **_kwargs: object) -> _FakeProc:
        for tool, out in available.items():
            if tool in exe:
                return _FakeProc(out)
        raise FileNotFoundError(exe)

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)


def test_all_good_report(monkeypatch, tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    _mock_tools(
        monkeypatch,
        tmp_path,
        {
            "ffmpeg": b"ffmpeg version 7.1 Copyright (c) 2000-2024\n",
            "ffprobe": b"ffprobe version 7.1 Copyright (c) 2000-2024\n",
            "deno": b"deno 2.1.4 (stable, release)\n",
            "aria2c": b"aria2 version 1.37.0\n",
        },
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=50 << 30, used=20 << 30, free=30 << 30))
    monkeypatch.setattr(doctor, "_ping_helper", lambda *_: (True, "1.2.0"))

    checks = asyncio.run(run_checks(ctx))
    by_name = {c.name: c for c in checks}
    assert len(checks) == 11
    assert all(c.ok is True for c in checks), checks
    assert "7.1" in by_name["ffmpeg"].detail
    assert "ffprobe 7.1" in by_name["ffmpeg"].detail
    assert "2.1.4" in by_name["deno"].detail
    assert "1.37.0" in by_name["aria2c"].detail
    assert "1.2.0" in by_name["po-token"].detail
    assert "1.28.0" in by_name["gallery-dl"].detail

    report = format_report(checks)
    assert "✅" in report
    assert "⚠️" not in report
    assert "super-secret-ai-key" not in report
    assert str(tmp_path) not in report
    assert "1001" not in report


def test_missing_ffmpeg(monkeypatch, tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path, pot_provider_url=None, stt_api_key="", translate_api_key="", proxy=None)
    _mock_tools(
        monkeypatch,
        tmp_path,
        {"deno": b"deno 2.1.4\n"},
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=20 << 30, used=5 << 30, free=15 << 30))

    checks = asyncio.run(run_checks(ctx))
    ff = next(c for c in checks if c.name == "ffmpeg")
    assert ff.ok is False

    report = format_report(checks)
    assert "⚠️ <b>ffmpeg</b>" in report
    assert "Install ffmpeg and ffprobe" in report


def test_old_ytdlp(monkeypatch, tmp_path: Path) -> None:
    old_date = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y.%m.%d")
    ctx = _make_ctx(tmp_path, pot_provider_url=None, stt_api_key="", translate_api_key="", proxy=None)
    ctx.downloader.version = old_date
    _mock_tools(
        monkeypatch,
        tmp_path,
        {"ffmpeg": b"ffmpeg version 7.0\n", "ffprobe": b"ffprobe version 7.0\n", "deno": b"deno 2.0.0\n"},
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=20 << 30, used=5 << 30, free=15 << 30))

    checks = asyncio.run(run_checks(ctx))
    yt = next(c for c in checks if c.name == "yt-dlp")
    assert yt.ok is False
    assert old_date in yt.detail
    assert "45 days old" in yt.detail

    report = format_report(checks)
    assert "⚠️ <b>yt-dlp</b>" in report
    assert "/update" in report


def test_low_disk(monkeypatch, tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path, pot_provider_url=None, stt_api_key="", translate_api_key="", proxy=None)
    _mock_tools(
        monkeypatch,
        tmp_path,
        {"ffmpeg": b"ffmpeg version 7.0\n", "ffprobe": b"ffprobe version 7.0\n", "deno": b"deno 2.0.0\n"},
    )
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _p: SimpleNamespace(total=10 << 30, used=9 << 30, free=512 * 1024**2)
    )

    checks = asyncio.run(run_checks(ctx))
    disk = next(c for c in checks if c.name == "disk")
    assert disk.ok is False
    assert "512 MB" in disk.detail
    assert str(tmp_path) not in disk.detail

    report = format_report(checks)
    assert "⚠️ <b>disk</b>" in report
    assert str(tmp_path) not in report


def test_cookies_expiring(monkeypatch, tmp_path: Path) -> None:
    now = time.time()
    ctx = _make_ctx(tmp_path, pot_provider_url=None, stt_api_key="", translate_api_key="", proxy=None)
    ctx.cookies = SimpleNamespace(
        status=lambda: [
            {
                "domain": "youtube.com",
                "count": 5,
                "expires": now + 2.5 * 86400,
                "latest": now + 2.5 * 86400,
                "file": "yt.txt",
            },
            {
                "domain": "instagram.com",
                "count": 3,
                "expires": now + 60 * 86400,
                "latest": now + 60 * 86400,
                "file": "ig.txt",
            },
        ]
    )
    _mock_tools(
        monkeypatch,
        tmp_path,
        {"ffmpeg": b"ffmpeg version 7.0\n", "ffprobe": b"ffprobe version 7.0\n", "deno": b"deno 2.0.0\n"},
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=20 << 30, used=5 << 30, free=15 << 30))

    checks = asyncio.run(run_checks(ctx))
    ck = next(c for c in checks if c.name == "cookies")
    assert ck.ok is False
    assert "2 site(s)" in ck.detail
    assert "1 expiring within 7 days" in ck.detail
    assert "youtube.com" not in ck.detail
    assert "instagram.com" not in ck.detail

    report = format_report(checks)
    assert "⚠️ <b>cookies</b>" in report
    assert "/cookies" in report


def test_proxy_credentials_never_shown(monkeypatch, tmp_path: Path) -> None:
    ctx = _make_ctx(
        tmp_path,
        use_aria2c=False,
        pot_provider_url=None,
        stt_api_key="",
        translate_api_key="",
        proxy="http://alice:super_secret_pw@private-token.proxy.example.com:8080",
        youtube_proxy="socks5://bob:yt_secret@127.0.0.1:1080",
        fallback_proxy="http://carol:fb_secret@198.51.100.42:3128",
        proxy_pool=("socks5://dave:pool_secret@pool.example.com:9050",),
    )
    _mock_tools(
        monkeypatch,
        tmp_path,
        {"ffmpeg": b"ffmpeg version 7.0\n", "ffprobe": b"ffprobe version 7.0\n", "deno": b"deno 2.0.0\n"},
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=20 << 30, used=5 << 30, free=15 << 30))

    checks = asyncio.run(run_checks(ctx))
    px = next(c for c in checks if c.name == "proxies")
    assert px.ok is True
    assert px.detail == "configured (default, YouTube, fallback, pool (1))"

    report = format_report(checks)
    for secret in (
        "alice",
        "super_secret_pw",
        "bob",
        "yt_secret",
        "carol",
        "fb_secret",
        "dave",
        "pool_secret",
        "198.51.100.42",
        "private-token",
        "pool.example.com",
    ):
        assert secret not in px.detail
        assert secret not in report


def test_no_check_exception_escapes(monkeypatch, tmp_path: Path) -> None:
    class _BrokenCookies:
        def status(self) -> list[dict]:
            raise RuntimeError("broken cookies")

    class _BrokenDB:
        @property
        def _lock(self):
            raise RuntimeError("broken db lock")

        async def stats(self):
            raise RuntimeError("broken db")

    ctx = _make_ctx(tmp_path)
    ctx.cookies = _BrokenCookies()
    ctx.db = _BrokenDB()
    ctx.downloader = None

    def boom(*_a: object, **_k: object) -> object:
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(shutil, "which", boom)
    monkeypatch.setattr(shutil, "disk_usage", boom)
    monkeypatch.setattr(doctor, "_ping_helper", boom)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake_home"))

    checks = asyncio.run(run_checks(ctx))
    assert len(checks) == 11
    assert all(isinstance(c, Check) for c in checks)
    report = format_report(checks)
    assert "Traceback" not in report
    assert "broken cookies" not in report
    assert "⚠️" in report


def test_database_real_sqlite_open_and_disconnected(tmp_path: Path) -> None:
    async def exercise() -> tuple[Check, Check]:
        db = Database()
        disconnected = await doctor._safe("database", doctor._check_database, SimpleNamespace(db=db))
        await db.connect(tmp_path / "bot.db")
        try:
            connected = await doctor._check_database(SimpleNamespace(db=db))
        finally:
            await db.close()
        return disconnected, connected

    disconnected, connected = asyncio.run(exercise())
    assert disconnected.ok is False
    assert connected.ok is True


def test_optional_checks_when_unconfigured(monkeypatch, tmp_path: Path) -> None:
    ctx = _make_ctx(
        tmp_path,
        use_aria2c=False,
        pot_provider_url=None,
        stt_api_key="",
        translate_api_key="",
        proxy=None,
        youtube_proxy=None,
        fallback_proxy=None,
        proxy_pool=(),
    )
    ctx.cookies = SimpleNamespace(status=lambda: [])
    _mock_tools(
        monkeypatch,
        tmp_path,
        {"ffmpeg": b"ffmpeg version 7.0\n", "ffprobe": b"ffprobe version 7.0\n", "deno": b"deno 2.0.0\n"},
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=20 << 30, used=5 << 30, free=15 << 30))

    checks = asyncio.run(run_checks(ctx))
    by_name = {c.name: c for c in checks}
    for opt in ("aria2c", "po-token", "cookies", "AI", "proxies"):
        assert by_name[opt].ok is None
    report = format_report(checks)
    assert "➖" in report
    assert "⚠️" not in report


def test_format_report_escapes_html() -> None:
    out = format_report([Check("<evil>", False, "a & b <script>")])
    assert "&lt;evil&gt;" in out
    assert "a &amp; b &lt;script&gt;" in out
    assert "<script>" not in out


def test_register_doctor_owner_only_and_edits_message(monkeypatch, tmp_path: Path) -> None:
    class _FakeApp:
        def __init__(self) -> None:
            self.handlers: list[tuple[object, object]] = []

        def on_message(self, flt):
            def deco(fn):
                self.handlers.append((flt, fn))
                return fn

            return deco

    ctx = _make_ctx(tmp_path)
    sent: list[tuple[int, str]] = []
    edited: list[tuple[int, int, str]] = []

    async def fake_send(
        chat_id: int, text: str, _markup: object = None, _reply_to: int | None = None
    ) -> SimpleNamespace:
        sent.append((chat_id, text))
        return SimpleNamespace(id=77)

    async def fake_edit(chat_id: int, msg_id: int, text: str, _markup: object = None) -> bool:
        edited.append((chat_id, msg_id, text))
        return True

    async def load_user(_user):
        return SimpleNamespace(lang="nl")

    ctx.load_user = load_user
    ctx.send = fake_send
    ctx.edit = fake_edit

    fake_app = _FakeApp()
    register_doctor(fake_app, ctx)  # type: ignore[arg-type]
    assert len(fake_app.handlers) == 1
    flt, handler = fake_app.handlers[0]

    client = SimpleNamespace(me=SimpleNamespace(username="fetchling_bot"))

    def message(user_id, chat_type):
        return Message(id=1, chat=Chat(id=user_id, type=chat_type), from_user=User(id=user_id), text="/doctor")

    owner_msg = message(1001, enums.ChatType.PRIVATE)
    stranger_msg = message(9999, enums.ChatType.PRIVATE)
    group_owner_msg = message(1001, enums.ChatType.GROUP)

    async def fake_run_checks(_ctx: object) -> list[Check]:
        return [Check("ffmpeg", True, "ffmpeg 7.1, ffprobe 7.1")]

    monkeypatch.setattr(doctor, "run_checks", fake_run_checks)

    async def run_flow() -> None:
        client.loop = asyncio.get_running_loop()
        client.executor = None
        assert await flt(client, owner_msg)
        assert not await flt(client, stranger_msg)
        assert not await flt(client, group_owner_msg)
        await handler(client, owner_msg)

    asyncio.run(run_flow())

    assert len(sent) == 1
    assert sent[0][0] == 1001
    assert sent[0][1] == "🩺 Installatie controleren…"
    assert len(edited) == 1
    assert edited[0][0] == 1001
    assert edited[0][1] == 77
    assert "✅ <b>ffmpeg</b>: ffmpeg 7.1, ffprobe 7.1" in edited[0][2]
    assert "Alles lijkt in orde" in edited[0][2]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid:4416",
        "http://192.0.2.10:4416",
        "http://[::ffff:192.0.2.10]:4416",
        "http://localhost@192.0.2.10:4416",
        "http://user:do-not-show@127.0.0.1:4416",
        "file://127.0.0.1",
    ],
)
def test_pot_rejects_unsafe_urls(monkeypatch, tmp_path, url):
    monkeypatch.setattr(doctor, "_ping_helper", lambda *_: pytest.fail("sent an unsafe request"))
    result = asyncio.run(doctor._check_pot(_make_ctx(tmp_path, pot_provider_url=url)))
    assert result.ok is False
    assert result.detail == "needs a local HTTP or HTTPS URL"


@pytest.mark.parametrize(
    ("status", "body", "ok", "detail"),
    [
        (302, b"redirect to https://192.0.2.10/", False, "not answering"),
        (200, b'{"version":"2.0.1"}', False, "version mismatch (helper 2.0.1, plugin 1.2.3)"),
        (200, b'{"version":"192.0.2.10"}', True, "answering, helper version unknown"),
        (200, b'{"version":"1.2.3-C:/Users/sensitive/bot-token"}', True, "answering (1.2.3)"),
    ],
)
def test_pot_requests_only_configured_loopback_endpoint(monkeypatch, tmp_path, status, body, ok, detail):
    requests = []

    class LocalConnection:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == ("127.0.0.1", 7312)
            assert timeout > 0

        def request(self, method, path):
            requests.append((method, path))

        def getresponse(self):
            return _FakeResponse(body, status)

        def close(self):
            pass

    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.99:1234")
    monkeypatch.setattr(http.client, "HTTPConnection", LocalConnection)
    ctx = _make_ctx(tmp_path, pot_provider_url="http://localhost:7312/helper/")
    result = asyncio.run(doctor._check_pot(ctx))
    assert requests == [("GET", "/helper/ping")]
    assert (result.ok, result.detail) == (ok, detail)


def test_gallery_dl_missing(package_versions):
    package_versions.pop("gallery-dl")
    result = asyncio.run(doctor._check_gallery_dl(None))
    assert result.ok is False
