import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import URL, info, setup

from bot.config import _quiet_hours
from bot.db import Database
from bot.downloader import Choice
from bot.tg.pipeline import Req
from bot.tg.scheduled import window_end


def test_quiet_hours_config_and_midnight(monkeypatch):
    monkeypatch.delenv("QUIET_HOURS", raising=False)
    assert _quiet_hours() == (1, 6)
    monkeypatch.setenv("QUIET_HOURS", "")
    assert _quiet_hours() is None
    monkeypatch.setenv("QUIET_HOURS", "22-06")
    assert _quiet_hours() == (22, 6)
    assert window_end((22, 6), datetime(2026, 8, 12, 23)) == datetime(2026, 8, 13, 6)
    assert window_end((22, 6), datetime(2026, 8, 13, 1)) == datetime(2026, 8, 13, 6)
    assert window_end((22, 6), datetime(2026, 8, 13, 6)) is None
    monkeypatch.setenv("QUIET_HOURS", "06-06")
    with pytest.raises(SystemExit):
        _quiet_hours()


def test_scheduled_choice_survives_restart_and_checks_ownership(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        db = ctx.db = Database()
        path = tmp_path / "scheduled.db"
        await db.connect(path)
        ctx.cfg.quiet_hours = (1, 6)
        ctx.user_by_id = AsyncMock(return_value=user)
        ctx.client.get_messages = AsyncMock(return_value=NS(empty=True))
        flow.pipe.request = AsyncMock(return_value=True)
        assert not flow.scheduled.available(user, info())
        user.settings.advanced = True
        assert flow.scheduled.available(user, info())
        assert not flow.scheduled.available(user, info(live=True))
        ctx.set_tags(user.id, URL, ["saved"])
        choice = Choice(kind="audio", audio_fmt="mp3", as_document=True, alang="en")
        try:
            assert await flow.scheduled.enqueue(Req(user, user.id, URL, choice, 42))
            queued = await db.scheduled_list(user.id)
            assert not await db.scheduled_remove(999, queued[0]["id"])
            assert not await flow.scheduled.run_one(datetime(2026, 8, 12, 9))
            assert await db.scheduled_claim(0)
            await db.close()
            ctx._tags.clear()
            await db.connect(path)
            await db.scheduled_reset()
            assert await flow.scheduled.run_one(datetime(2026, 8, 12, 3))
            req = flow.pipe.request.await_args.args[0]
            assert (req.chat_id, req.choice, req.reply_to, req.tags) == (user.id, choice, None, ["saved"])
            assert not await db.scheduled_list(user.id)
        finally:
            await db.close()

    asyncio.run(exercise())


def test_scheduled_quota_deferral_and_revoke(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        db = ctx.db = Database()
        await db.connect(tmp_path / "scheduled.db")
        ctx.cfg.quiet_hours = (1, 6)
        ctx.user_by_id = AsyncMock(return_value=user)
        flow.pipe.resolve_base = AsyncMock(return_value=None)
        flow.pipe.quota_blocked.return_value = True
        try:
            assert await flow.scheduled.enqueue(Req(user, user.id, URL, Choice(kind="video")))
            assert await flow.scheduled.run_one(datetime.now().replace(hour=3) + timedelta(days=1))
            assert len(await db.scheduled_list(user.id)) == 1
            assert not await flow.scheduled.run_one(datetime.now().replace(hour=3) + timedelta(days=1))
            ctx.send.assert_awaited_once()
            await db.set_access_until(user.id, -1)
            assert not await db.scheduled_list(user.id)
        finally:
            await db.close()

    asyncio.run(exercise())
