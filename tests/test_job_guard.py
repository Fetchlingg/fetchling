import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.errors import UserFacingError
from bot.tg.jobs import Scheduler, UserJobs
from bot.tg.pipeline import Pipeline


def test_job_guard_rechecks_access_after_queue_and_releases_job():
    async def exercise():
        ctx = SimpleNamespace(
            cfg=SimpleNamespace(admin_ids=set()),
            revoked=set(),
            db=SimpleNamespace(),
            scheduler=Scheduler(1),
            user_jobs=UserJobs(),
        )
        user = SimpleNamespace(
            id=10,
            lang="en",
            plan=SimpleNamespace(
                has_access=True,
                daily_limit=0,
                max_jobs=1,
                priority=1,
            ),
        )
        pipe = Pipeline(ctx)

        async def run():
            async with pipe.user_job(user, 20) as job:
                assert job is not None
                async with pipe.job_slot(user, job):
                    pytest.fail("revoked job took a slot")

        async with ctx.scheduler.slot(0):
            task = asyncio.create_task(run())
            await asyncio.sleep(0)
            assert ctx.scheduler.waiting == ctx.user_jobs.count() == 1
            ctx.revoked.add(user.id)
        with pytest.raises(UserFacingError) as error:
            await task
        assert error.value.code == "cancelled"
        assert ctx.scheduler.running == ctx.user_jobs.count() == 0

    asyncio.run(exercise())


def test_job_guard_refuses_exhausted_quota_without_starting_work():
    async def exercise():
        ctx = SimpleNamespace(
            cfg=SimpleNamespace(admin_ids=set()),
            revoked=set(),
            send_error=AsyncMock(),
            db=SimpleNamespace(get_usage_today=AsyncMock(return_value=2)),
            user_jobs=UserJobs(),
        )
        user = SimpleNamespace(
            id=10,
            lang="en",
            plan=SimpleNamespace(
                has_access=True,
                daily_limit=2,
                max_jobs=1,
            ),
        )
        async with Pipeline(ctx).user_job(user, 20, 30) as job:
            assert job is None
        ctx.send_error.assert_awaited_once_with(20, "quota", reply_to=30)
        assert ctx.user_jobs.count() == 0

    asyncio.run(exercise())
