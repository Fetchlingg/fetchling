import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from conftest import URL, setup
from pyrogram import enums
from pyrogram import errors as tg_errors

from bot.db import Database
from bot.downloader import Choice
from bot.tg.follow_targets import allowed_chat
from bot.tg.pipeline import Req
from bot.tg.subscriptions import Subscriptions

CHAT_ID = -1001234567890
ADMIN = enums.ChatMemberStatus.ADMINISTRATOR
MEMBER = enums.ChatMemberStatus.MEMBER


def test_channel_needs_both_admin_roles_and_posting_rights(tmp_path):
    async def exercise():
        ctx, _, user = setup(tmp_path)
        chat = NS(id=CHAT_ID, type=enums.ChatType.CHANNEL)
        person = NS(status=ADMIN)
        bot = NS(status=ADMIN, privileges=NS(can_post_messages=True))
        ctx.client.get_chat = AsyncMock(return_value=chat)
        ctx.client.get_chat_member = AsyncMock(side_effect=lambda _, who: bot if who == "me" else person)
        assert await allowed_chat(ctx, user, CHAT_ID, "video") is chat
        bot.privileges.can_post_messages = False
        assert await allowed_chat(ctx, user, CHAT_ID, "video") is None
        bot.privileges.can_post_messages = True
        person.status = MEMBER
        assert await allowed_chat(ctx, user, CHAT_ID, "video") is None
        person.status = ADMIN
        ctx.revoked.add(user.id)
        assert await allowed_chat(ctx, user, CHAT_ID, "video") is None

    asyncio.run(exercise())


def test_target_is_rechecked_and_cached_delivery_falls_back_once(tmp_path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        ctx.db = Database()
        await ctx.db.connect(tmp_path / "follow.db")
        user.settings.advanced = True
        user.plan.allow_any_filetype = True
        user.plan.is_admin = False
        ctx.downloader.make_key = lambda *_: "youtube:abc|v720"
        flow.pipe.resolve_base = AsyncMock(return_value="youtube:abc")
        ctx.client.get_chat = AsyncMock(return_value=NS(id=CHAT_ID, type=enums.ChatType.CHANNEL))
        ctx.client.get_chat_member = AsyncMock(return_value=NS(status=ADMIN, privileges=NS(can_post_messages=True)))
        ctx.client.send_cached_media = AsyncMock(side_effect=[tg_errors.ChatWriteForbidden(), NS(id=12), NS(id=13)])
        subs = Subscriptions(ctx, flow.pipe)
        try:
            await ctx.db.sub_add(user.id, URL, "video", "Feed", [])
            sub_id = (await ctx.db.sub_list(user.id))[0]["id"]
            assert not await ctx.db.sub_set_target(999, sub_id, CHAT_ID)
            assert await ctx.db.sub_set_target(user.id, sub_id, CHAT_ID)
            await ctx.db.cache_put("youtube:abc|v720", [{"type": "video", "file_id": "cached", "cap": "Hi"}], "Hi", 1)
            req = Req(user, user.id, URL, Choice(kind="video", height=720), quiet=True)
            assert await subs.deliver_request(req, "video", (sub_id, CHAT_ID))
            assert (await ctx.db.sub_get(user.id, sub_id))["target_chat_id"] is None
            ctx.send.assert_awaited_once()
            first, second = ctx.client.send_cached_media.await_args_list
            assert first.args[0] == CHAT_ID and first.kwargs["reply_markup"] is None
            assert second.args[0] == user.id and second.kwargs["reply_markup"] is not None
            assert ctx.client.get_chat_member.await_count == 4
            assert await subs.deliver_request(req, "video", (sub_id, CHAT_ID))
            assert ctx.send.await_count == 1
        finally:
            await ctx.db.close()

    asyncio.run(exercise())
