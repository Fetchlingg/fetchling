import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import URL, setup
from pyrogram import enums
from pyrogram import errors as tg_errors

from bot.db import Database
from bot.downloader import Choice
from bot.errors import UserFacingError
from bot.tg.follow_targets import DestinationUnavailable, allowed_chat
from bot.tg.join_and_groups import JoinCheck
from bot.tg.pipeline import Req
from bot.tg.subscriptions import Subscriptions

CHAT_ID = -1001234567890
ADMIN = enums.ChatMemberStatus.ADMINISTRATOR
MEMBER = enums.ChatMemberStatus.MEMBER


@pytest.mark.parametrize("path", ["cached", "album", "document"])
def test_each_send_rechecks_permissions_after_flood_wait(tmp_path, monkeypatch, path):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        allowed = True

        async def wait(_seconds):
            nonlocal allowed
            allowed = False

        async def check():
            if not allowed:
                raise DestinationUnavailable()

        monkeypatch.setattr(asyncio, "sleep", wait)
        flood = tg_errors.FloodWait(3)
        if path == "cached":
            ctx.client.send_cached_media = AsyncMock(side_effect=[flood, NS(id=50)])
            send = flow.pipe.send_cached(CHAT_ID, [{"file_id": "cached"}], user=user, check_destination=check)
            attempted = ctx.client.send_cached_media
        elif path == "album":
            ctx.client.send_media_group = AsyncMock(side_effect=[flood, []])
            send = flow.pipe._send_album(CHAT_ID, [("a", "photo"), ("b", "photo")], "", None, check)
            attempted = ctx.client.send_media_group
        else:
            ctx.client.send_photo.side_effect = tg_errors.MediaEmpty()
            ctx.client.send_document.side_effect = [flood, NS(id=50)]
            send = flow.pipe._send_album(CHAT_ID, [(tmp_path / "a.jpg", "photo")], "", None, check)
            attempted = ctx.client.send_document
        with pytest.raises(DestinationUnavailable):
            await send
        attempted.assert_awaited_once()

    asyncio.run(exercise())


def test_cached_retry_rechecks_access_after_flood_wait(tmp_path, monkeypatch):
    async def exercise():
        ctx, flow, user = setup(tmp_path)

        async def wait(_seconds):
            ctx.revoked.add(user.id)

        monkeypatch.setattr(asyncio, "sleep", wait)
        ctx.client.send_cached_media = AsyncMock(side_effect=[tg_errors.FloodWait(3), NS(id=50)])
        with pytest.raises(UserFacingError, match="access ended"):
            await flow.pipe.send_cached(CHAT_ID, [{"file_id": "cached"}], user=user)
        ctx.client.send_cached_media.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["move", "clear", "leave", "leave-during-send", "leave-before-fallback"])
def test_follow_checks_current_target_and_membership(tmp_path, change):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        db = ctx.db = Database()
        await db.connect(tmp_path / "follow.db")
        user.plan.is_admin = False
        user.plan.allow_any_filetype = True
        ctx.cfg.join_channel = "@required"
        ctx.join_check = JoinCheck(ctx)
        joined = change != "leave"
        next_chat = CHAT_ID - 1
        sends = []

        async def send(req):
            if not sends:
                if change in ("move", "clear"):
                    await db.sub_set_target(user.id, sub_id, next_chat if change == "move" else None)
                if change in ("leave-during-send", "leave-before-fallback"):
                    joined_state.status = enums.ChatMemberStatus.LEFT
                if change == "leave-before-fallback":
                    raise DestinationUnavailable()
            if req.check_destination:
                await req.check_destination()
            sends.append(req.chat_id)
            return True

        joined_state = NS(status=MEMBER if joined else enums.ChatMemberStatus.LEFT)
        admin = NS(status=ADMIN, privileges=NS(can_post_messages=True))
        ctx.client.get_chat = AsyncMock(side_effect=lambda ref: NS(id=ref, type=enums.ChatType.CHANNEL))
        ctx.client.get_chat_member = AsyncMock(side_effect=lambda ref, _: joined_state if ref == "@required" else admin)
        flow.pipe.request = AsyncMock(side_effect=send)
        try:
            await db.sub_add(user.id, URL, "video", "Feed", [])
            sub_id = (await db.sub_list(user.id))[0]["id"]
            await db.sub_set_target(user.id, sub_id, CHAT_ID)
            req = Req(user, user.id, URL, Choice(kind="video"), quiet=True)
            result = await Subscriptions(ctx, flow.pipe).deliver_request(req, "video", (sub_id, CHAT_ID))
            assert bool(result) == (change in ("move", "clear"))
            assert sends == {"move": [next_chat], "clear": [user.id]}.get(change, [])
            if change.startswith("leave"):
                assert (await db.sub_get(user.id, sub_id))["target_chat_id"] == CHAT_ID
                ctx.send.assert_not_awaited()
        finally:
            await db.close()

    asyncio.run(exercise())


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
