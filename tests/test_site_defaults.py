import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import URL, setup

from bot.tg import keyboards as kb
from bot.tg.ctx import UserSettings
from bot.tg.handlers_user import site_defaults_view
from bot.tg.site_defaults import SITE_LIMIT, site_key


@pytest.mark.parametrize(
    ("mode", "advanced", "default", "section", "kind"),
    [
        ("ask", True, "audio", "", "audio"),
        ("ask", True, "video", "", "video"),
        ("quick", True, "ask", "", None),
        ("quick", False, "audio", "", "video"),
        ("quick", True, "audio", "1-2", "video"),
    ],
)
def test_site_choice_applies_only_to_advanced_implicit_choices(tmp_path, mode, advanced, default, section, kind):
    async def exercise():
        ctx, flow, user = setup(tmp_path)
        user.settings = UserSettings(mode=mode, advanced=advanced, site_defaults={"youtube": default})
        flow.pipe.resolve_base = AsyncMock(return_value="youtubetab:abc")
        flow.pipe.request = AsyncMock()
        flow.ask_card = AsyncMock()
        await flow.process_url(user, user.id, URL, section=section)
        if kind is None:
            flow.ask_card.assert_awaited_once()
            flow.pipe.request.assert_not_awaited()
        else:
            flow.ask_card.assert_not_awaited()
            choice = flow.pipe.request.await_args.args[0].choice
            assert choice.kind == kind
            assert choice.audio_fmt == user.settings.audio

    asyncio.run(exercise())


def test_site_defaults_are_bounded_and_private_to_the_settings_menu(tmp_path):
    ctx, _, user = setup(tmp_path)
    sites = {f"site{i}": "video" for i in range(40)}
    user.settings = UserSettings.from_dict({"site_defaults": {"bad/site": "ask", "youtube": "other", **sites}})
    assert len(user.settings.site_defaults) == SITE_LIMIT
    assert UserSettings.from_dict(user.settings.to_dict()) == user.settings
    assert "st:sites" not in kb.all_callback_data(kb.settings_kb(user.settings, 1080))
    user.settings.advanced = True
    assert "st:sites" in kb.all_callback_data(kb.settings_kb(user.settings, 1080))
    _, markup = site_defaults_view(ctx, user)
    reset = next(data for data in kb.all_callback_data(markup) if data.startswith("st:site-reset:"))
    assert "site0" not in reset and len(reset.encode()) <= 64
    assert ctx.sessions.get(reset.split(":")[2]).user_id == user.id


def test_delivered_site_requires_advanced_and_a_known_extractor(tmp_path):
    async def exercise():
        _, flow, user = setup(tmp_path)
        session = NS(url=URL, info=NS(extractor="Youtube"), extra=None)
        assert await flow.default_site(user, session) == ""
        user.settings.advanced = True
        assert await flow.default_site(user, session) == "youtube"
        session.info.extractor = "Generic"
        assert await flow.default_site(user, session) == ""
        assert site_key("https://music.youtube.com/watch?v=abcdefghijk", "Youtube") == "youtube-music"

    asyncio.run(exercise())
