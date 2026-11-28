"""Regressions from the last review round: #tags in the shared cache, Tonight downloads, quota (offline)."""

import asyncio
import sqlite3
import threading
import time
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import URL, App, info, setup

import bot.tg.scheduled as scheduled_mod
from bot.db import Database
from bot.downloader import Choice, DownloadResult
from bot.tags import strip_tag_line
from bot.tg import pipeline
from bot.tg.archive_bulk import register_archive_bulk
from bot.tg.pipeline import Pipeline, Req, Session
from bot.tg.scheduled import ScheduledPick
from bot.tg.uploader import Sent

NIGHT = datetime(2026, 8, 12, 3)  # inside the (1, 6) quiet hours used below


async def tonight(tmp_path):
    ctx, flow, user = setup(tmp_path)
    db = ctx.db = Database()
    await db.connect(tmp_path / "tonight.db")
    await db.upsert_user(user.id, "u", "U")
    ctx.cfg.quiet_hours = (1, 6)
    ctx.user_by_id = AsyncMock(return_value=user)
    ctx.errors.report = AsyncMock()
    return ctx, flow, user, db


# ---------------------------------------------------------------- #tags never leak between people


def test_strip_tag_line():
    assert strip_tag_line("Title\n#a #b_c") == "Title"
    assert strip_tag_line("Title\n#a #b \n") == "Title"
    assert strip_tag_line("Title #a") == "Title #a"  # not on a line of its own: part of the title
    assert strip_tag_line("Title\nhttps://example.test/#part") == "Title\nhttps://example.test/#part"
    assert strip_tag_line("") == ""
    assert strip_tag_line(None) == ""


def test_cached_caption_gets_only_this_persons_tags(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        ctx.db = Database()
        await ctx.db.connect(tmp_path / "tags.db")
        user.plan.allow_any_filetype = True
        flow.pipe.send_cached = AsyncMock(return_value=[90])
        key = "youtube:abc|v720"
        try:
            # an entry cached by an older version, with someone else's tags in it
            await ctx.db.cache_put(key, [{"type": "video", "file_id": "f", "cap": "Hi\n#someone_else"}], "Hi", 1)
            req = Req(user, user.id, URL, Choice(kind="video", height=720), tags=["mine"])
            assert await flow.pipe._serve_cached(req, key, buttons=False) == "sent"
            assert flow.pipe.send_cached.await_args.args[1][0]["cap"] == "Hi\n#mine"
            untagged = Req(user, user.id, URL, Choice(kind="video", height=720), tags=[])
            assert await flow.pipe._serve_cached(untagged, key, buttons=False) == "sent"
            assert flow.pipe.send_cached.await_args.args[1][0]["cap"] == "Hi"
        finally:
            await ctx.db.close()

    asyncio.run(exercise())


def test_upload_is_cached_without_the_uploaders_tags(tmp_path, monkeypatch):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        user.plan.allow_any_filetype = True
        ctx.db = NS(cache_put=AsyncMock(), cache_get=AsyncMock())
        req = Req(user, user.id, URL, Choice(kind="video"), tags=["trip"])
        result = DownloadResult([tmp_path / "clip.mp4"], "video", "Clip", 20, 1280, 720, None, None, 100)
        run = NS(req=req, buttons=False, state=None, job=NS(cancel=threading.Event()), mark=lambda s: None)
        send = AsyncMock(return_value=[Sent(NS(id=10), {"file_id": "f", "type": "video"})])
        monkeypatch.setattr(pipeline, "send_result", send)
        media = await flow.pipe._deliver(run, URL, NS(raw={}, title="Clip"), "youtube:abc|v720", req.choice, result)
        assert send.await_args.kwargs["caption_for"](1, 1).endswith("#trip")
        assert "#trip" not in media[0]["cap"]
        assert ctx.db.cache_put.await_args.args[1][0]["cap"] == media[0]["cap"]

    asyncio.run(exercise())


# ---------------------------------------------------------------- Tonight (quiet-hours) downloads


def test_scheduled_delivery_is_charged_once_and_never_resent(tmp_path):
    async def exercise():
        db = Database()
        path = tmp_path / "s.db"
        await db.connect(path)
        try:
            await db.upsert_user(5, "u", "U")
            assert await db.scheduled_add(5, 5, URL, "v", None, [])
            row = await db.scheduled_claim(int(time.time()))
            await db.scheduled_complete(row["id"], 5, 3)
            await db.scheduled_complete(row["id"], 5, 3)  # a repeat charges nothing more
            assert await db.get_usage_today(5) == 1
            await db.scheduled_release(row["id"], 0)
            assert await db.scheduled_claim(int(time.time())) is None  # delivered: never sent again
            assert not await db.scheduled_list(5)
            await db.close()
            await db.connect(path)  # a restart right after delivery
            await db.scheduled_reset()
            assert await db.scheduled_claim(int(time.time())) is None
            assert await db.get_usage_today(5) == 1
        finally:
            await db.close()

    asyncio.run(exercise())


def test_scheduled_failures_give_up_after_three_and_picks_queue_once(tmp_path):
    async def exercise():
        db = Database()
        await db.connect(tmp_path / "s.db")
        try:
            assert await db.scheduled_add(5, 5, URL, "v", None, [], pick="abc")
            assert await db.scheduled_add(5, 5, URL, "v", None, [], pick="abc")  # a double tap
            rows = await db.scheduled_list(5)
            assert len(rows) == 1
            assert not await db.scheduled_failed(rows[0]["id"], 0)
            assert not await db.scheduled_failed(rows[0]["id"], 0)
            assert await db.scheduled_failed(rows[0]["id"], 0)
            assert not await db.scheduled_list(5)
            assert await db.scheduled_add(5, 5, URL, "v", None, [], pick="abc")  # gone, so it may be queued again
        finally:
            await db.close()

    asyncio.run(exercise())


OLD_SCHEDULED = """
CREATE TABLE scheduled_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, url TEXT NOT NULL,
    choice TEXT NOT NULL, reply_to INTEGER, tags TEXT NOT NULL,
    next_check INTEGER NOT NULL DEFAULT 0, running INTEGER NOT NULL DEFAULT 0
);
INSERT INTO scheduled_downloads (user_id, chat_id, url, choice, tags) VALUES (5, 5, 'u', 'v', '[]');
"""


def test_old_scheduled_queue_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_SCHEDULED)
    conn.close()

    async def exercise():
        db = Database()
        await db.connect(path)
        try:
            rows = await db.scheduled_list(5)
            assert len(rows) == 1
            assert not await db.scheduled_failed(rows[0]["id"], 0)
            assert await db.scheduled_add(5, 5, URL, "v", None, [], pick="p")
            assert await db.scheduled_add(5, 5, URL, "v", None, [], pick="p")
            assert len(await db.scheduled_list(5)) == 2
        finally:
            await db.close()

    asyncio.run(exercise())


def test_cancelling_one_tonight_download_keeps_the_queue_running(tmp_path):
    async def exercise():
        ctx, flow, user, db = await tonight(tmp_path)

        async def cancelled_by_the_person(req):
            asyncio.current_task().cancel()  # what /cancel does to the task running the download
            await asyncio.sleep(1)

        flow.pipe.request = cancelled_by_the_person
        try:
            assert await flow.scheduled.enqueue(Req(user, user.id, URL, Choice(kind="video")))
            assert await flow.scheduled.run_one(NIGHT)  # returns normally: the loop goes on
            assert not await db.scheduled_list(user.id)
        finally:
            await db.close()

    asyncio.run(exercise())


def test_stopping_the_bot_puts_a_running_tonight_download_back(tmp_path):
    async def exercise():
        ctx, flow, user, db = await tonight(tmp_path)
        started = asyncio.Event()

        async def slow(req):
            started.set()
            await asyncio.sleep(30)

        flow.pipe.request = slow
        try:
            assert await flow.scheduled.enqueue(Req(user, user.id, URL, Choice(kind="video")))
            task = asyncio.ensure_future(flow.scheduled.run_one(NIGHT))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(await db.scheduled_list(user.id)) == 1
            assert await db.scheduled_claim(int(time.time())) is not None
        finally:
            await db.close()

    asyncio.run(exercise())


def test_a_failing_tonight_download_is_dropped_after_three_tries(tmp_path, monkeypatch):
    async def exercise():
        ctx, flow, user, db = await tonight(tmp_path)
        clock = [1_000_000.0]
        monkeypatch.setattr(scheduled_mod, "time", NS(time=lambda: clock[0]))
        flow.pipe.request = AsyncMock(side_effect=RuntimeError("boom"))
        try:
            assert await flow.scheduled.enqueue(Req(user, user.id, URL, Choice(kind="video"), reply_to=42))
            for _ in range(3):
                assert await flow.scheduled.run_one(NIGHT)
                clock[0] += 61
            assert not await flow.scheduled.run_one(NIGHT)
            assert not await db.scheduled_list(user.id)
            assert ctx.errors.report.await_count == 3
            ctx.send.assert_awaited_once()
            assert "kept failing" in ctx.send.await_args.args[1]
        finally:
            await db.close()

    asyncio.run(exercise())


def test_tonight_double_tap_queues_once(tmp_path):
    async def exercise():
        ctx, flow, user, db = await tonight(tmp_path)
        user.settings.advanced = True
        sess = Session(user.id, URL, info(), extra=ScheduledPick(user.id, None))
        sid = ctx.sessions.put(sess)
        q = NS(answer=AsyncMock())
        msg = NS(id=50, chat=NS(id=user.id))
        try:
            await flow.tonight_callback(q, user, sid, sess, msg, ["v", "720"])
            await flow.tonight_callback(q, user, sid, sess, msg, ["v", "720"])
            assert len(await db.scheduled_list(user.id)) == 1
            assert ctx.sessions.get(sid) is None
        finally:
            await db.close()

    asyncio.run(exercise())


def test_busy_tonight_download_waits_instead_of_failing(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        held = ctx.user_jobs.start(user.id, user.id, 1)  # the person's only job slot is in use
        req = Req(user, user.id, URL, Choice(kind="video"), quiet_deadline=time.time() + 3600)
        async with flow.pipe.user_job(user, user.id, req=req) as job:
            assert job is None
        assert req.defer_until >= time.time() + 60
        ctx.send_error.assert_not_awaited()
        plain = Req(user, user.id, URL, Choice(kind="video"))
        async with flow.pipe.user_job(user, user.id, req=plain) as job:
            assert job is None
        assert ctx.send_error.await_args.args[1] == "busy"
        assert not plain.defer_until
        ctx.user_jobs.finish(held)

    asyncio.run(exercise())


def test_try_again_runs_now_instead_of_in_quiet_hours(tmp_path):
    ctx, flow, user = setup(tmp_path)
    saved = []
    ctx.sessions.put = lambda obj, sid=None: saved.append(obj) or "abcd1234"
    req = Req(
        user,
        user.id,
        URL,
        Choice(kind="video"),
        quiet_deadline=123.0,
        defer_until=5,
        quota_deferred=True,
        scheduled_id=7,
    )
    assert flow.pipe._retry_markup(req, "timeout") is not None
    again = saved[0].extra
    assert (again.quiet_deadline, again.defer_until, again.quota_deferred, again.scheduled_id) == (0, 0, False, 0)
    assert (again.url, again.choice) == (req.url, req.choice)


def test_tonight_delivery_is_charged_together_with_its_row(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        ctx.db = NS(scheduled_complete=AsyncMock())
        flow.pipe.quota = NS(consume=AsyncMock())
        await Pipeline.consume(
            flow.pipe, user, cached=False, req=Req(user, user.id, URL, Choice(kind="video"), scheduled_id=7)
        )
        ctx.db.scheduled_complete.assert_awaited_once_with(7, user.id, 1)
        flow.pipe.quota.consume.assert_not_awaited()
        await Pipeline.consume(flow.pipe, user, cached=False, req=Req(user, user.id, URL, Choice(kind="video")))
        flow.pipe.quota.consume.assert_awaited_once_with(user)

    asyncio.run(exercise())


# ---------------------------------------------------------------- archives respect the daily limit


def test_unzip_refuses_when_the_daily_limit_is_used(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        app = App()
        register_archive_bulk(app, ctx, flow)
        ctx.gate = AsyncMock(return_value=user)
        spawned = []
        ctx.spawn = lambda coro, name: spawned.append(coro)
        m = NS(
            id=10,
            chat=NS(id=user.id),
            from_user=NS(id=user.id),
            document=NS(file_name="photos.zip", file_size=1000),
            stop_propagation=lambda: None,
            continue_propagation=lambda: None,
        )
        await app.handlers["on_doc"](None, m)
        sid = ctx.send.await_args.args[2].inline_keyboard[0][0].callback_data.split(":", 1)[1]
        flow.pipe.quota_blocked.return_value = True
        q = NS(from_user=m.from_user, data=f"uz:{sid}", answer=AsyncMock(), message=NS(id=11))
        await app.handlers["unzip_cb"](None, q)
        await spawned[0]
        ctx.client.download_media.assert_not_awaited()
        assert ctx.send_error.await_args.args[:2] == (user.id, "quota")

    asyncio.run(exercise())
