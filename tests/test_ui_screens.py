"""Navigation and screen regressions; no network or Telegram calls."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot import conversion as cv, media_tools as mt
from bot.db import Database
from bot.ui_state import Pending
from bot.tg import keyboards as kb
from bot.tg.conversions import format_menu
from bot.tg.handlers_media import UploadSession, header, menu
from bot.tg.handlers_media import register_media_handlers
from bot.tg.handlers_user import register_user_handlers
from bot.tg.i18n import use_lang
from bot.tg.navigation import TOOLS, help_kb
from test_navigation_translation import config
from test_chapters_live import setup, SID
from test_reliability import App


@pytest.mark.parametrize('lang', ['en', 'nl', 'uk', 'de'])
def test_readable_rows_and_back_paths(lang):
    with use_lang(lang):
        for fmt in ('video', 'audio', 'pdf', 'xlsx', 'jpg'):
            markup = format_menu(SID, fmt, office=True)
            assert all(len(row) <= 2 for row in markup.inline_keyboard)
            for row in markup.inline_keyboard[:-2]:
                if any(len(button.text) > 18 for button in row):
                    assert len(row) == 1
            assert f'uf:{SID}:back' in kb.all_callback_data(markup)
        assert 'ui:help' in kb.all_callback_data(help_kb(topic=True))
        assert 'ui:home' in kb.all_callback_data(menu(SID, 'video'))
        assert menu(SID, 'video').inline_keyboard[0][0].callback_data == f'uf:{SID}:convert'
        assert all(len(row) <= 2 for row in kb.start_kb().inline_keyboard)


def test_tool_screen_gate_back_and_failed_delivery(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        db = Database()
        await db.connect(tmp_path / 'ui-review.sqlite')
        flow.nav.pending = Pending(db, 'review')
        for key, value in vars(config()).items():
            setattr(ctx.cfg, key, value)
        try:
            user.plan.has_access = False
            await flow.nav.screen(user, 1, 'song', 10)
            assert await flow.nav.pending.take(1, 1, 'text') is None
            user.plan.has_access = True
            ctx.draining = True
            await flow.nav.screen(user, 1, 'song', 10)
            assert await flow.nav.pending.take(1, 1, 'text') is None
            ctx.draining = False
            await flow.nav.screen(user, 1, 'song', 10)
            await flow.nav.screen(user, 1, edit_id=10)
            assert await flow.nav.pending.take(1, 1, 'text') is None
            ctx.edit.side_effect = RuntimeError('fake Telegram failure')
            with pytest.raises(RuntimeError):
                await flow.nav.screen(user, 1, 'song', 10)
            assert await flow.nav.pending.take(1, 1, 'text') is None
        finally:
            await db.close()
    asyncio.run(go())


@pytest.mark.parametrize('edit_ok', [True, False])
def test_convert_reuses_upload_card_with_send_fallback(tmp_path, monkeypatch, edit_ok):
    async def go():
        ctx, flow, user = setup(tmp_path)
        conv = flow.uploads.conversions
        conv.receive = AsyncMock(return_value=tmp_path / 'fake.png')
        conv.inspect = AsyncMock(return_value=('png', {}))
        monkeypatch.setattr(cv, 'office_available', AsyncMock(return_value=False))
        ctx.edit.return_value = edit_ok
        sess = UploadSession(1, mt.Media('id', 'file', 'picture.png', 100), 10)
        await conv.show(user, SID, sess, 1, edit_id=20)
        assert ctx.edit.await_args.args[:2] == (1, 20)
        assert f'uf:{SID}:back' in kb.all_callback_data(ctx.edit.await_args.args[3])
        # The existing job's temporary working indicator is always sent.
        assert ctx.send.await_count == (1 if edit_ok else 2)
        flow.pipe.consume.assert_not_awaited()
    asyncio.run(go())


def test_upload_filename_is_bounded_and_escaped():
    text = header(mt.Media('id', 'file', '<' + 'x' * 1000 + '>', 100))
    assert '&lt;' in text and len(text) < 250


@pytest.mark.parametrize('keyboard', [True, False])
def test_start_is_one_message_and_hidden_keyboard_has_navigation(tmp_path, keyboard):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.cfg.brand = 'Test'
        user.first_name = 'Test'
        user.plan.name, user.plan.until = 'granted', 9999999999
        user.settings.keyboard = keyboard
        ctx.usage_today = AsyncMock(return_value=0)
        ctx.gate = AsyncMock(return_value=user)
        app = App()
        register_user_handlers(app, ctx, flow)
        await app.handlers['start_cmd'](ctx.client, NS(from_user=user, chat=NS(id=1), command=['start']))
        assert ctx.send.await_count == 1
        markup = ctx.send.await_args.args[2]
        if keyboard:
            assert len(markup.keyboard) == 3
        else:
            assert 'ui:home' in kb.all_callback_data(markup)
    asyncio.run(go())


def test_clip_back_clears_range_and_reuses_prompt(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.gate = AsyncMock(return_value=user)
        app = App()
        register_media_handlers(app, ctx, flow)
        sess = UploadSession(1, mt.Media('id', 'video', 'clip.mp4', 100, 10), 10)
        sid = ctx.sessions.put(sess)
        message = NS(id=20, chat=NS(id=1))
        await flow.uploads.ask_range(user, sid, sess, message, 'trim')
        assert kb.all_callback_data(ctx.send.await_args.args[2]) == [f'uf:{sid}:back']
        await app.handlers['upload_action'](ctx.client, NS(from_user=user, message=message,
            data=f'uf:{sid}:back', answer=AsyncMock()))
        assert ctx.get_cut_wait(1) is None
        assert ctx.edit.await_args.args[:2] == (1, 20)
    asyncio.run(go())
