"""Shared offline fakes and database helpers."""

import dataclasses
import shutil
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from bot import media_tools as mt
from bot.config import Settings
from bot.db import Database
from bot.downloader import MediaInfo
from bot.tg.ctx import Ctx, UserSettings
from bot.tg.handlers_download import DownloadFlow
from bot.tg.pipeline import Pipeline

URL = "https://www.youtube.com/watch?v=abcdefghijk"

INFO = dict(duration=10, video="h264", audio="aac", title="Song", artist="Artist", cover=False)
SID = "12345678"


def message(kind, **kwargs):
    obj = NS(file_id="file", file_size=123, file_name="sample.mp4", duration=10, **kwargs)
    fields = {k: None for k in ("voice", "video_note", "audio", "video", "animation", "document")}
    fields[kind] = obj
    return NS(**fields, id=10, chat=NS(id=1), from_user=NS(id=1))


def context(tmp_path):
    cfg = NS(
        max_concurrent_jobs=2,
        flood_ungranted=3,
        flood_window=10,
        brand="Test",
        downloads_dir=tmp_path,
        media_max_input_mb=1,
        media_max_duration=60,
        media_max_output_mb=2000,
        media_gif_max_mb=10,
        media_timeout=10,
        media_download_timeout=10,
        recognition_timeout=5,
        recognition_enabled=True,
    )
    for field in dataclasses.fields(Settings):
        if field.name.startswith("convert"):
            setattr(cfg, field.name, field.default)
    ctx = Ctx(cfg, None, NS(_ffprobe="ffprobe", _ffmpeg="ffmpeg"), None)
    ctx.send = AsyncMock(return_value=NS(id=20))
    ctx.send_error = AsyncMock()
    ctx.edit = AsyncMock()
    ctx.delete = AsyncMock()

    async def download(file, *, file_name, **kwargs):
        Path(file_name).write_bytes(b"input")
        return file_name

    ctx.client = NS(
        download_media=AsyncMock(side_effect=download),
        stop_transmission=lambda: None,
        **{
            f"send_{k}": AsyncMock(return_value=NS(id=30))
            for k in ("audio", "video", "voice", "document", "animation", "photo")
        },
    )
    pipe = Pipeline(ctx)
    pipe.consume = AsyncMock()
    pipe.quota_blocked = AsyncMock(return_value=False)
    user = NS(
        id=1,
        lang="en",
        settings=UserSettings(),
        plan=NS(has_access=True, max_jobs=1, daily_limit=1, priority=1, max_bytes=mt.MB),
    )
    return ctx, DownloadFlow(ctx, pipe), user


def info(raw=None, live=False):
    return MediaInfo(
        URL, URL, "Youtube", "abcdefghijk", "Mix", "Artist", 30, None, live, False, [], [720], True, {}, raw or {}
    )


def setup(tmp_path):
    ctx, flow, user = context(tmp_path)
    ctx.cfg.chapters_max = 60
    ctx.cfg.live_wait_limit = 5
    ctx.cfg.live_wait_hours = 24
    ctx.cfg.whisper_model = ""
    ctx.cfg.whisper_max_duration = 600
    ctx.cfg.whisper_timeout = 30
    ctx.cfg.data_dir = tmp_path
    ctx.cfg.admin_ids = frozenset()
    ctx.cfg.languages = ("en",)
    user.plan.max_height = 720
    user.plan.extra_args = True
    ctx.client.send_message = AsyncMock(return_value=NS(id=40))
    ctx.downloader.cleanup = lambda root: shutil.rmtree(root, ignore_errors=True)
    ctx.downloader.download = AsyncMock()
    return ctx, flow, user


class App:
    def __init__(self):
        self.handlers = {}
        self.copy_message = AsyncMock(return_value=NS(id=99))
        self.send_document = AsyncMock()

    def deco(self, *a, **kw):
        def register(f):
            self.handlers[f.__name__] = f
            return f

        return register

    on_message = on_callback_query = on_inline_query = deco


def user(uid=5, access=True, limit=0):
    return NS(id=uid, lang="en", plan=NS(has_access=access, daily_limit=limit, allow_any_filetype=True, max_jobs=3))


async def opened(tmp):
    db = Database()
    await db.connect(tmp / "test.db")
    await db.upsert_user(5, "u", "U")
    return db


def translate_config():
    values = {f.name: f.default for f in dataclasses.fields(Settings) if f.name.startswith("translate_")}
    return NS(
        **(
            values
            | {
                "translate_api_key": "test-credential",
                "admin_ids": frozenset({99}),
                "translate_api_url": "https://api.example.test/v1/chat/completions",
                "translate_model": "test-model",
            }
        )
    )
