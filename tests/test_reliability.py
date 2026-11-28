"""Regression tests for quota races, history access and feed recovery."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from conftest import App, opened, user
from pyrogram.types import ForceReply

from bot.downloader import Choice
from bot.tg import texts
from bot.tg.ctx import Ctx, UserSettings
from bot.tg.handlers_download import register_download_handlers
from bot.tg.handlers_user import register_user_handlers
from bot.tg.pipeline import Pipeline, Req
from bot.tg.subscriptions import MAX_DELIVERY_ATTEMPTS, Subscriptions


def test_quota_serializes_concurrent_cache_requests(tmp_path):
    async def go():
        db = await opened(tmp_path)
        try:
            await db.cache_put("test|v1080", [{"file_id": "fake", "type": "video"}], "test", 1)
            u = user(limit=1)
            cfg = NS(max_concurrent_jobs=1, flood_ungranted=10, flood_window=10)
            ctx = Ctx(cfg, db, NS(make_key=lambda base, choice: base + "|" + choice.token()), None)
            ctx.send_error = AsyncMock()
            pipe = Pipeline(ctx)
            pipe.resolve_base = AsyncMock(return_value="test")
            pipe.send_cached = AsyncMock(return_value=[1])
            pipe.new_session = lambda *a: "abcdefgh"
            pipe.remember = AsyncMock()
            pipe._log = AsyncMock()
            results = await asyncio.gather(
                *(pipe.request(Req(u, 5, "https://example.com", Choice(kind="video", height=1080))) for _ in range(2))
            )
            assert results.count(True) == 1
            assert pipe.send_cached.await_count == 1
            assert await db.get_usage_today(5) == 1
            assert not pipe.quota._locks
        finally:
            await db.close()

    asyncio.run(go())


def test_expired_history_cannot_copy(tmp_path):
    async def go():
        db = await opened(tmp_path)
        try:
            await db.history_add(5, 5, [10], "https://example.com", "test|v720", "Test", "video")
            rows, _ = await db.history_page(5, 0, 8)
            tasks = []
            app = App()
            u = user(access=False)
            ctx = NS(
                db=db,
                cfg=NS(brand="Test", admin_ids=frozenset()),
                gate=AsyncMock(return_value=u),
                send=AsyncMock(),
                spawn=lambda c, n: tasks.append(asyncio.create_task(c)),
            )
            register_user_handlers(app, ctx, NS(pipe=Pipeline(ctx)))
            q = NS(from_user=NS(id=5), message=NS(chat=NS(id=5)), data=f"h:{rows[0]['id']}", answer=AsyncMock())
            await app.handlers["history_cb"](app, q)
            await asyncio.gather(*tasks)
            app.copy_message.assert_not_awaited()
            ctx.send.assert_not_awaited()
        finally:
            await db.close()

    asyncio.run(go())


def test_feed_failure_survives_restart_and_retries(tmp_path):
    async def go():
        db = await opened(tmp_path)
        url = "https://example.com/feed"
        try:
            await db.sub_add(5, url, "video", "Feed", ["old"])
            ctx = NS(db=db, cfg=NS(subs_max_new_per_check=3), draining=False, user_by_id=AsyncMock(return_value=user()))
            subs = Subscriptions(ctx, None)
            subs._list = AsyncMock(return_value=("Feed", [{"id": "new", "url": "https://example.com/new"}]))
            subs._deliver = AsyncMock(return_value=False)
            feed = (await db.feeds_due(9999999999))[0]
            assert await subs.check_feed(feed) == 1
            assert len(await db.feed_pending(url)) == 1
            await db.close()
            await db.connect(tmp_path / "test.db")
            subs = Subscriptions(ctx, None)
            subs._list = AsyncMock(return_value=("Feed", [{"id": "new", "url": "https://example.com/new"}]))
            subs._deliver = AsyncMock(return_value=True)
            feed = (await db.feeds_due(9999999999))[0]
            assert await subs.check_feed(feed) == 0
            subs._deliver.assert_awaited_once()
            assert not await db.feed_pending(url)
        finally:
            await db.close()

    asyncio.run(go())


def _feed_setup(db, outcome):
    ctx = NS(db=db, cfg=NS(subs_max_new_per_check=3), draining=False, user_by_id=AsyncMock(return_value=user()))
    subs = Subscriptions(ctx, None)
    calls = []

    async def deliver(u, title, entries, kind):
        calls.append(entries[0]["id"])
        return outcome(entries[0]["id"])

    subs._deliver = deliver
    subs._list = AsyncMock(
        return_value=("Feed", [{"id": "good", "url": "u2"}, {"id": "dead", "url": "u1"}])
    )  # newest first
    return subs, calls


def test_bad_feed_item_does_not_block_newer_and_is_dropped(tmp_path):
    async def go():
        db = await opened(tmp_path)
        url = "https://example.com/feed"
        try:
            await db.sub_add(5, url, "video", "Feed", ["old"])
            subs, calls = _feed_setup(db, lambda eid: eid != "dead")
            for n in range(MAX_DELIVERY_ATTEMPTS):
                assert [r["entry_id"] for r in await db.feed_pending(url)] == (["dead"] if n else [])
                await subs.check_feed((await db.feeds_due(9999999999))[0])
            assert calls.count("good") == 1
            assert calls.count("dead") == MAX_DELIVERY_ATTEMPTS
            assert not await db.feed_pending(url)
        finally:
            await db.close()

    asyncio.run(go())


def test_quota_wait_keeps_feed_items_without_using_tries(tmp_path):
    async def go():
        db = await opened(tmp_path)
        url = "https://example.com/feed"
        try:
            await db.sub_add(5, url, "video", "Feed", ["old"])
            subs, calls = _feed_setup(db, lambda eid: None)
            for _i in range(MAX_DELIVERY_ATTEMPTS + 2):
                await subs.check_feed((await db.feeds_due(9999999999))[0])
            rows = await db.feed_pending(url)
            assert [r["attempts"] for r in rows] == [0, 0]
            assert set(calls) == {"dead"}  # the rest of that follower's queue waits too
        finally:
            await db.close()

    asyncio.run(go())


def test_attempts_column_added_to_existing_queue(tmp_path):
    async def go():
        db = await opened(tmp_path)
        await db.close()
        import sqlite3

        c = sqlite3.connect(tmp_path / "test.db")
        c.execute("DROP TABLE feed_deliveries")
        c.execute(
            "CREATE TABLE feed_deliveries (user_id INTEGER NOT NULL, feed_url TEXT NOT NULL, entry_id TEXT NOT NULL, "
            "entry TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, PRIMARY KEY(user_id, feed_url, entry_id))"
        )
        c.execute("INSERT INTO feed_deliveries VALUES (5,'f','e','{}','video','T')")
        c.commit()
        c.close()
        await db.connect(tmp_path / "test.db")
        try:
            assert (await db.feed_pending("f"))[0]["attempts"] == 0
        finally:
            await db.close()

    asyncio.run(go())


def test_settings_close_restores_main_menu_in_place():
    async def go():
        app = App()
        u = user()
        u.first_name = "Test"
        u.plan.name, u.plan.until = "granted", 9999999999
        u.plan.max_height = 99999
        u.settings = UserSettings()
        cfg = NS(
            brand="Fetchling",
            languages=("en",),
            max_concurrent_jobs=1,
            admin_ids=frozenset(),
            flood_ungranted=3,
            flood_window=10,
        )
        ctx = Ctx(cfg, None, None, None)
        ctx.gate = AsyncMock(return_value=u)
        ctx.usage_today = AsyncMock(return_value=0)
        ctx.edit = AsyncMock(return_value=True)
        ctx.send = AsyncMock()
        ctx.delete = AsyncMock()
        nav = NS(pending=NS(clear=AsyncMock()), restore=AsyncMock())
        register_user_handlers(app, ctx, NS(nav=nav))
        msg = NS(id=11, chat=NS(id=u.id), text="Settings")
        query = NS(from_user=u, message=msg, data="x", answer=AsyncMock())

        await app.handlers["misc_cb"](app, query)

        chat, mid, _, markup = ctx.edit.await_args.args
        assert (chat, mid) == (u.id, msg.id)
        assert markup.inline_keyboard[0][0].callback_data == "ui:home"
        nav.restore.assert_not_awaited()
        ctx.send.assert_not_awaited()
        ctx.delete.assert_not_awaited()

    asyncio.run(go())


def test_explicit_clip_replies_correct_ranges_and_keep_the_media_binding():
    async def go():
        app = App()
        u = user()
        u.settings = UserSettings()
        u.plan.max_height = 99999
        cfg = NS(max_concurrent_jobs=1, flood_ungranted=3, flood_window=10)
        ctx = Ctx(cfg, None, None, None)
        ctx.gate = AsyncMock(return_value=u)
        ctx.send = AsyncMock(side_effect=[NS(id=20), NS(id=30), None, None])
        flow = register_download_handlers(app, ctx)
        register_user_handlers(app, ctx, flow)
        flow.pipe.request = AsyncMock()
        flow.search = AsyncMock()
        flow.handle_text_urls = AsyncMock()

        async def tap(url, mid):
            sid = flow.pipe.new_session(u.id, url, None, Choice(kind="video"))
            query = NS(from_user=u, message=NS(id=mid, chat=NS(id=u.id)), data=f"k:{sid}", answer=AsyncMock())
            await app.handlers["choice_cb"](app, query)
            assert isinstance(ctx.send.await_args.args[2], ForceReply)

        async def message(text, mid, replied=None):
            await app.handlers["on_text"](
                app,
                NS(
                    id=mid, chat=NS(id=u.id), from_user=u, text=text, reply_to_message_id=replied, reply_to_message=None
                ),
            )
            if ctx.tasks:
                await asyncio.gather(*ctx.tasks)

        first = "https://youtu.be/abcdefghijk"
        second = "https://youtu.be/lmnopqrstuv"
        await tap(first, 10)
        await tap(second, 25)
        await message("one minute", 31, 30)
        assert ctx.send.await_args.args[1] == texts.CUT_BAD_RANGE
        assert ctx.get_cut_wait(u.id) == (second, "video", 30)
        flow.search.assert_not_awaited()
        await message("1:00-1:30", 32, 20)
        flow.pipe.request.assert_not_awaited()
        await message(first, 33)
        flow.handle_text_urls.assert_awaited_once_with(u, u.id, first, 33)
        await message("2:00-2:30", 34, 30)
        req = flow.pipe.request.await_args.args[0]
        assert (req.url, req.choice.section) == (second, "120-150")
        ctx.set_cut_wait(u.id, second, "video", 30)
        await app.handlers["cancel_cmd"](app, NS(id=35, chat=NS(id=u.id), from_user=u))
        assert ctx.get_cut_wait(u.id) is None

    asyncio.run(go())
