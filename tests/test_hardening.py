"""Hardening regressions: real subprocesses/ffmpeg, no external network."""

import asyncio
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot import media_tools as mt
from bot import stt_api as api
from bot.errors import UserFacingError


def test_child_output_is_bounded_while_running():
    async def run():
        with pytest.raises(UserFacingError):
            await mt.process(
                [
                    sys.executable,
                    "-c",
                    "import sys,time; sys.stderr.write('x'*2000000); sys.stderr.flush(); time.sleep(2)",
                ],
                5,
            )

    asyncio.run(run())


@pytest.mark.parametrize("width,height", [(32768, 32768), (2, 65535)])
def test_probe_rejects_dimension_bombs(monkeypatch, width, height):
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": width, "height": height}],
        "format": {"duration": "1"},
    }
    monkeypatch.setattr(mt, "process", AsyncMock(return_value=json.dumps(payload).encode()))

    async def run():
        with pytest.raises(UserFacingError):
            await mt.probe("ffprobe", Path("/tmp/source.media"))

    asyncio.run(run())


def test_real_portrait_gif_is_bounded(tmp_path):
    async def run():
        source = tmp_path / "-odd ; name.mkv"
        output = tmp_path / "-result.gif"
        await mt.process(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=16x512:r=2:d=0.5", "-c:v", "ffv1", str(source)], 10
        )
        info = await mt.probe("ffprobe", source)
        await mt.transform("ffmpeg", source, output, "gif", info, 10000000, 20)
        raw = await mt.process(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)], 10, capture=True
        )
        stream = json.loads(raw)["streams"][0]
        assert stream["width"] <= 480 and stream["height"] <= 480

    asyncio.run(run())


def test_stt_trickling_response_has_total_deadline(monkeypatch):
    clock = [0.0]

    class Response(io.BytesIO):
        status = 200

        def read(self, n=-1):
            clock[0] += 121
            return super().read(n)

        def read1(self, n=-1):
            return self.read(n)

    monkeypatch.setattr(
        api.urllib.request, "build_opener", lambda *args: NS(open=lambda *args, **kwargs: Response(b'{"text":"hello"}'))
    )
    import time

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    cfg = NS(
        ai_provider="openai",
        stt_api_url="https://api.example.test/v1/audio/transcriptions",
        stt_model="whisper-1",
        stt_api_key="dummy",
        stt_timeout=120,
    )
    with pytest.raises(api.APIError) as error:
        api.upload(cfg, b"body", "multipart/form-data")
    assert error.value.uploaded


def test_apple_subscription_ids_preserve_existing_delivery_history():
    from bot.spotify import Track
    from bot.tg.subscriptions import entry_id

    track = Track("Song", ["Artist"], id="apple:123456789", src="apple")
    assert entry_id({"spotify": track}) == "sp:apple:123456789"
    from bot.tg.subscriptions import new_entries

    entry = {"spotify": track}
    assert new_entries([entry], ["sp:apple:123456789"]) == []
    assert new_entries([entry], ["apple:apple:123456789"]) == []


def test_database_reopens_twice_without_data_loss(tmp_path):
    from bot.db import Database

    path = tmp_path / "bot.db"

    async def run():
        db = Database()
        await db.connect(path)
        try:
            await db.upsert_user(1, "fixture", "F")
            await db.grant_access(1, 30)
            await db.pending_add(1, 1, "https://example.com/video", "v720", None, None, None)
        finally:
            await db.close()
        for _ in range(2):
            db = Database()
            await db.connect(path)
            try:
                assert (await db._read("PRAGMA quick_check"))[0]["quick_check"] == "ok"
                assert (await db._read("SELECT username FROM users WHERE id=1"))[0]["username"] == "fixture"
                assert await db.has_access(1)
                tables = {r["name"] for r in await db._read("SELECT name FROM sqlite_master WHERE type='table'")}
                assert {"live_waits", "stt_usage", "stt_requests", "stt_state", "pending_requests"} <= tables
            finally:
                await db.close()

    asyncio.run(run())


def test_real_child_timeout_and_cancel_are_reaped(tmp_path, monkeypatch):
    real_spawn = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        child = await real_spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def run():
        for cancel in (False, True):
            pidfile = tmp_path / ("cancel.pid" if cancel else "timeout.pid")
            code = (
                "import os,time,pathlib; pathlib.Path("
                + repr(str(pidfile))
                + ").write_text(str(os.getpid())); time.sleep(30)"
            )
            task = asyncio.create_task(mt.process([sys.executable, "-c", code], 0.5))
            if cancel:
                while not pidfile.exists():
                    await asyncio.sleep(0.01)
                task.cancel()
            with pytest.raises((TimeoutError, asyncio.CancelledError)):
                await task
            assert children[-1].returncode is not None

    asyncio.run(run())
