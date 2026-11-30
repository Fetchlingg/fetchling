"""Navigation, keyboards and translation: no network, real SQLite concurrency, fake Telegram and provider edges."""

import asyncio
import dataclasses
import io
import json
import re
import threading
import time
import traceback
import urllib.error
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import SID, URL, App, info, message, setup
from conftest import translate_config as config

from bot import lyrics
from bot import translation as api
from bot.config import Settings
from bot.db import Database, _run
from bot.errors import UserFacingError
from bot.tg import keyboards as kb
from bot.tg import texts
from bot.tg.app import configure_navigation
from bot.tg.ctx import UserSettings
from bot.tg.handlers_user import register_user_handlers
from bot.tg.i18n import load_catalog, use_lang
from bot.tg.navigation import (
    HUB_RE,
    LABELS,
    TOOLS,
    help_kb,
    help_topic,
    hub_kb,
    match_label,
    register_navigation,
    reply_keyboard,
)
from bot.tg.translations import CALLBACK_RE, card_kb, register_translations
from bot.translate_guard import BreakerOpen, Guard
from bot.ui_state import Pending

# The rollover tests jump ahead a day and expect the same month, so they start mid-month
# instead of today (which fails on the last day of a month).
MID_MONTH = 1_768_046_400.0  # 2026-01-10 12:00 UTC


async def environment(tmp_path):
    cfg, db, now = config(), Database(), [time.time()]
    await db.connect(tmp_path / "ui.sqlite")
    for uid in range(1, 9):
        await db.upsert_user(uid, None, None)

        async def tx(conn):
            await _run(conn, "UPDATE users SET access_until=? WHERE id=?", (now[0] + 1e8, uid))

        await db._tx(tx)
    return cfg, db, now, Guard(db, cfg, clock=lambda: now[0])


def test_all_language_keyboard_matching_and_exactness():
    user = NS(settings=UserSettings())
    for lang in ("en", "nl"):
        with use_lang(lang):
            keyboard = reply_keyboard(user)
            assert len(keyboard.keyboard) == 3 and all(len(row) == 2 for row in keyboard.keyboard)
            assert keyboard.is_persistent and keyboard.resize_keyboard
            for action, label in LABELS.items():
                translated = load_catalog(lang).get(label, label)
                assert match_label(translated) == action
                assert match_label(label) == action
                assert match_label(translated + " song") is None
                assert match_label("https://example.com/" + translated) is None
    user.settings.keyboard = False
    from pyrogram.types import ReplyKeyboardRemove

    assert isinstance(reply_keyboard(user), ReplyKeyboardRemove)
    assert UserSettings.from_dict(user.settings.to_dict()).keyboard is False
    user.settings.translate_to = "fr"
    assert UserSettings.from_dict(user.settings.to_dict()).translate_to == "fr"


def test_hub_callbacks_help_share_and_limits():
    for markup in (hub_kb(), help_kb(), card_kb(SID), card_kb(SID, True)):
        for data in kb.all_callback_data(markup):
            assert len(data.encode()) <= 64
            assert re.fullmatch(HUB_RE, data) or re.fullmatch(CALLBACK_RE, data) or data == "x"
    for tool in TOOLS:
        for prefix in ("tool", "go"):
            assert re.fullmatch(HUB_RE, f"ui:{prefix}:{tool}")
    assert re.fullmatch(HUB_RE, f"ui:ly:{SID}:5")
    assert not re.fullmatch(HUB_RE, f"ui:ly:{SID}:6")
    for topic in ("download", "music", "tools", "access"):
        assert help_topic(topic) and "<blockquote" not in help_topic(topic)
    share = next(b for row in kb.delivered_kb(SID, share_url=URL).inline_keyboard for b in row if b.switch_inline_query)
    assert share.switch_inline_query == URL and share.callback_data is None
    assert "1800" not in texts.welcome("Fetchling", "A", "P")
    assert "Premium" not in texts.welcome("Fetchling", "A", "P") + texts.help_text("Fetchling", True)
    assert "/grant" in texts.help_text("Fetchling", True) and "/grant" not in texts.help_text("Fetchling")


def test_pending_scoping_nonmatching_atomic_expiry_and_restart(tmp_path):
    async def go():
        _, db, now, _ = await environment(tmp_path)
        other = Database()
        await other.connect(tmp_path / "ui.sqlite")
        p, q = Pending(db, "default", lambda: now[0]), Pending(other, "default", lambda: now[0])
        try:
            await p.set(1, 1, "convert", ("media",))
            assert await q.take(1, 2, "media") is None
            assert await q.take(2, 1, "media") is None
            assert await Pending(other, "other-instance").take(1, 1, "media") is None
            assert await p.take(1, 1, "text") is None
            results = await asyncio.gather(*(x.take(1, 1, "media") for x in (p, q, p, q)))
            assert results.count("convert") == 1
            await p.set(1, 1, "translate", ("text",), ttl=5)
            now[0] += 5
            assert await q.take(1, 1, "text") == "expired"
            assert await p.take(1, 1, "text") is None
            await p.set(1, 1, "lyrics", ("text",))
            await db.close()
            assert await q.take(1, 1, "text") == "lyrics"
        finally:
            await other.close()
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("kind", ["daily", "monthly", "user", "calls", "concurrency"])
def test_translation_reservation_races(tmp_path, kind):
    async def go():
        cfg, db, now, guard = await environment(tmp_path)
        other = Database()
        await other.connect(tmp_path / "ui.sqlite")
        g2 = Guard(other, cfg, clock=lambda: now[0])
        try:
            if kind == "daily":
                cfg.translate_global_daily_chars = 10
            if kind == "monthly":
                cfg.translate_global_monthly_chars = 10
            if kind == "user":
                cfg.translate_user_daily_chars = 10
            if kind == "calls":
                cfg.translate_user_daily_calls = 1
            users = [1] * 8 if kind in ("user", "calls") else range(1, 9)
            results = await asyncio.gather(
                *((guard if i % 2 else g2).reserve(uid, 10) for i, uid in enumerate(users)), return_exceptions=True
            )
            assert sum(isinstance(x, int) for x in results) == 1
            assert (await guard.snapshot())[:2] == (10, 10)
        finally:
            await other.close()
            await db.close()

    asyncio.run(go())


def test_translation_rollover_refund_cooldown_lease_and_breaker(tmp_path):
    async def go():
        cfg, db, now, guard = await environment(tmp_path)
        now[0] = MID_MONTH
        try:
            rid = await guard.reserve(1, 10)
            await guard.settle(rid)
            await guard.settle(rid)
            assert (await guard.snapshot())[:2] == (0, 0)
            with pytest.raises(UserFacingError):
                await guard.reserve(1, 1)
            now[0] += 21
            rid = await guard.reserve(1, 12)
            await guard.uploading(rid)
            await guard.settle(rid)
            now[0] += 86400
            assert (await guard.snapshot())[:2] == (0, 12)
            now[0] += 32 * 86400
            assert (await guard.snapshot())[:2] == (0, 0)
            rid = await guard.reserve(1, 3)
            now[0] += cfg.translate_timeout * 40 + 121
            rid2 = await guard.reserve(2, 4)
            await guard.uploading(rid2)
            await guard.settle(rid2)
            assert (await guard.snapshot())[0] == 7  # expired lease retains conservative reservation
            await guard.result(401)
            await guard.result()  # success cannot close a racing open breaker
            with pytest.raises(BreakerOpen):
                await guard.reserve(3, 1)
            await db.close()
            await db.connect(tmp_path / "ui.sqlite")
            assert (await guard.snapshot())[2]
            now[0] += cfg.translate_auth_cooldown + 1
            await guard.reserve(3, 1)
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), "1", None, 30001])
def test_translation_bad_reservations(tmp_path, value):
    async def go():
        _, db, _, g = await environment(tmp_path)
        try:
            with pytest.raises(UserFacingError):
                await g.reserve(1, value)
            assert (await g.snapshot())[:2] == (0, 0)
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("change", ["expired", "zero_day", "zero_month", "user_cap", "calls_cap"])
def test_translation_access_and_caps(tmp_path, change):
    async def go():
        cfg, db, now, g = await environment(tmp_path)
        try:
            if change == "expired":

                async def tx(conn):
                    await _run(conn, "UPDATE users SET access_until=0 WHERE id=1")

                await db._tx(tx)
            if change == "zero_day":
                cfg.translate_global_daily_chars = 0
            if change == "zero_month":
                cfg.translate_global_monthly_chars = 0
            if change == "user_cap":
                cfg.translate_user_daily_chars = 0
            if change == "calls_cap":
                cfg.translate_user_daily_calls = 0
            with pytest.raises(UserFacingError):
                await g.reserve(1, 1)
            assert (await g.snapshot())[:2] == (0, 0)
        finally:
            await db.close()

    asyncio.run(go())


def test_translation_recheck_revocation_and_alert_persistence(tmp_path):
    async def go():
        cfg, db, now, g = await environment(tmp_path)
        alert = AsyncMock()
        g.alert = alert
        try:
            rid = await g.reserve(1, 1)

            async def tx(conn):
                await _run(conn, "UPDATE users SET access_until=0 WHERE id=1")

            await db._tx(tx)
            with pytest.raises(UserFacingError):
                await g.uploading(rid)
            await g.settle(rid)
            assert (await g.snapshot())[:2] == (0, 0)
            for _ in range(3):
                await g.result(500)
            assert alert.await_count == 1
            await g.result(500)
            await db.close()
            await db.connect(tmp_path / "ui.sqlite")
            await g.result(500)
            assert alert.await_count == 1
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("cap", ["daily", "monthly", "user", "calls"])
def test_settled_translation_still_counts_against_caps(tmp_path, cap):
    async def go():
        cfg, db, now, g = await environment(tmp_path)
        try:
            rid = await g.reserve(1, 10)
            await g.uploading(rid)
            await g.settle(rid)
            now[0] += 21
            if cap == "daily":
                cfg.translate_global_daily_chars = 10
            if cap == "monthly":
                cfg.translate_global_monthly_chars = 10
            if cap == "user":
                cfg.translate_user_daily_chars = 10
            if cap == "calls":
                cfg.translate_user_daily_calls = 1
            with pytest.raises(UserFacingError):
                await g.reserve(1, 1)
            assert (await g.snapshot())[:2] == (10, 10)
            if cap in ("daily", "monthly"):
                with pytest.raises(UserFacingError):
                    await g.reserve(99, 1)
            else:
                await g.reserve(99, 1)  # admins exempt only from personal caps
        finally:
            await db.close()

    asyncio.run(go())


def test_translation_cancel_waits_for_http_and_keeps_reservation(tmp_path):
    async def go():
        cfg, db, now, g = await environment(tmp_path)
        started, finish = threading.Event(), threading.Event()

        def call(cfg, payload, target):
            started.set()
            finish.wait(3)
            return payload

        try:
            task = asyncio.create_task(api.translate(db, cfg, 1, "hello", "nl", call=call))
            while not started.is_set():
                await asyncio.sleep(0.001)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            with pytest.raises(UserFacingError):
                await g.reserve(2, 1)
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await g.snapshot())[:2] == (5, 5)
            await g.reserve(2, 1)
        finally:
            finish.set()
            await db.close()

    asyncio.run(go())


def test_srt_round_trip_many_cues_and_chunking(tmp_path):
    async def go():
        cfg, db, _, g = await environment(tmp_path)
        text = "\n\n".join(f"{i}\n00:00:01,250 --> 00:00:03,500\nKeep <b>this</b> line." for i in range(1, 301)) + "\n"
        seen = []

        def call(cfg, payload, target):
            seen.extend(payload)
            assert all("-->" not in p for p in payload)
            return [p.replace("Keep", "Bewaar") for p in payload]

        try:
            out = await api.translate(db, cfg, 1, text, "nl", call=call)
            assert out == text.replace("Keep", "Bewaar")
            assert len(seen) == 300
            pieces, work = api.batches("a " * 14000)
            for group in work:
                for index, value in group:
                    pieces[index] = value
            assert "".join(pieces) == "a " * 14000
            assert len(work) <= 40
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("failure", ["http", "json", "long", "redirect", "bad_count", "truncated"])
def test_translation_http_redaction_and_contract(monkeypatch, failure):
    cfg = config()
    secret = "test-sensitive-provider-detail"
    requests = []

    class Response(io.BytesIO):
        def read1(self, n):
            return self.read(n)

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            if failure in ("http", "redirect"):
                raise urllib.error.HTTPError(request.full_url, 401 if failure == "http" else 302, secret, {}, None)
            if failure == "long":
                return Response(b"x" * (api.MAX_RESPONSE + 1))
            if failure == "json":
                return Response(secret.encode())
            return Response(
                json.dumps(
                    {
                        "choices": [
                            {
                                "finish_reason": "length" if failure == "truncated" else "stop",
                                "message": {"content": "[]"},
                            }
                        ]
                    }
                ).encode()
            )

    monkeypatch.setattr(api.urllib.request, "build_opener", lambda *args: Opener())
    with pytest.raises(api.APIError) as exc:
        api.complete(cfg, ["hello"], "nl")
    assert secret not in "".join(traceback.format_exception(exc.value))
    assert requests[0].full_url == cfg.translate_api_url
    body = json.loads(requests[0].data)
    assert body["model"] == cfg.translate_model and body["temperature"] == 0
    assert body["messages"][1]["content"] == '["hello"]'
    assert api.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test") is None


def test_translation_invalid_endpoint_no_budget_or_http(tmp_path):
    async def go():
        cfg, db, _, g = await environment(tmp_path)
        call = AsyncMock()
        cfg.translate_api_url = "http://plain-http.test/v1/chat/completions"
        try:
            with pytest.raises(UserFacingError):
                await api.translate(db, cfg, 1, "hi", "nl", call=call)
            assert (await g.snapshot())[:2] == (0, 0)
            call.assert_not_called()
        finally:
            await db.close()

    asyncio.run(go())


def test_translation_toggle_same_message_plain_mode_and_owner(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.client.edit_message_text = AsyncMock()
        ctx.client.edit_message_media = AsyncMock()
        sid, card = await flow.translations.deliver(user, "Original <b>text</b>")
        card.translated = "Переклад <script>"
        app = App()
        ctx.gate = AsyncMock(return_value=user)
        register_translations(app, ctx, flow)
        q = NS(
            from_user=user, message=NS(id=card.message_id, chat=NS(id=user.id)), data=f"tt:{sid}:t", answer=AsyncMock()
        )
        await app.handlers["toggle"](ctx.client, q)
        args = ctx.client.edit_message_text.await_args
        assert args.args == (user.id, card.message_id, card.translated)
        assert args.kwargs["parse_mode"].value == "disabled"
        q.data = f"tt:{sid}:o"
        await app.handlers["toggle"](ctx.client, q)
        assert ctx.client.edit_message_text.await_args.args[2] == card.original
        ctx.client.edit_message_text.reset_mock()
        q.message.id += 1
        await app.handlers["toggle"](ctx.client, q)
        ctx.client.edit_message_text.assert_not_awaited()
        assert q.answer.await_args.kwargs["show_alert"]
        _, doc = await flow.translations.deliver(user, "long " * 4000)
        await flow.translations.render(user.id, "12345678", doc, "translated", edit=True)
        assert ctx.client.edit_message_media.await_args.args[:2] == (user.id, doc.message_id)

    asyncio.run(go())


def test_translation_callback_cancellation_preserves_handler_worker(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.cfg.translate_max_chars = 30000
        ctx.gate = AsyncMock(return_value=user)
        entered = asyncio.Event()
        workers = []

        async def translated(user, card, job):
            workers.append(asyncio.current_task())
            entered.set()
            await asyncio.Event().wait()

        flow.translations.translated = translated
        sid, card = await flow.translations.deliver(user, "Hello")
        app = App()
        register_translations(app, ctx, flow)
        q = NS(from_user=user, message=NS(id=card.message_id, chat=NS(id=1)), data=f"tt:{sid}:go", answer=AsyncMock())
        handler = asyncio.current_task()
        await app.handlers["toggle"](ctx.client, q)
        await asyncio.wait_for(entered.wait(), 2)
        assert workers[0] is not handler and card.working
        await app.handlers["toggle"](ctx.client, q)
        assert q.answer.await_args.kwargs["show_alert"]
        assert ctx.user_jobs.cancel_user(1) == 1
        await asyncio.gather(*list(ctx.tasks), return_exceptions=True)
        assert not handler.cancelling() and not card.working and ctx.user_jobs.count() == 0
        flow.pipe.consume.assert_not_awaited()

    asyncio.run(go())


def test_pending_text_dispatch_is_background_work(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        db = Database()
        await db.connect(tmp_path / "dispatch.sqlite")
        flow.nav.pending = Pending(db, "default")
        entered = asyncio.Event()
        tasks = []

        async def run(*args):
            tasks.append(asyncio.current_task())
            entered.set()

        flow.translations.run = run
        try:
            await flow.nav.pending.set(1, 1, "translate", ("text",))
            assert await flow.nav.text(user, NS(text="Hello", id=10, chat=NS(id=1)))
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.gather(*list(ctx.tasks))
            assert tasks[0] is not asyncio.current_task()
        finally:
            await db.close()

    asyncio.run(go())


def test_free_youtube_caption_before_api(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = setup(tmp_path)
        user.settings.translate_to = "nl"
        sess = NS(url=URL)
        flow.features.info = AsyncMock(return_value=info({"automatic_captions": {"nl": [{"ext": "vtt", "url": URL}]}}))

        async def worker(task, timeout):
            return await task

        ctx.wait_for_worker = worker
        monkeypatch.setattr(api, "translate", AsyncMock())
        from bot import transcripts as tr

        monkeypatch.setattr(tr, "fetch", lambda *args: b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHallo\n")
        _, card = flow.translations.remember(user, "Hello", source=sess)
        assert await flow.translations.translated(user, card, NS()) == "Hallo"
        api.translate.assert_not_awaited()

    asyncio.run(go())


def test_srt_free_caption_timeline_change_uses_guarded_fallback(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = setup(tmp_path)
        user.settings.translate_to = "nl"
        sess = NS(url=URL)
        flow.features.info = AsyncMock(return_value=info({"automatic_captions": {"nl": [{"ext": "vtt", "url": URL}]}}))

        async def worker(task, timeout):
            return await task

        ctx.wait_for_worker = worker
        from bot import transcripts as tr

        monkeypatch.setattr(tr, "fetch", lambda *args: b"WEBVTT\n\n00:00:10.000 --> 00:00:11.000\nHallo\n")
        monkeypatch.setattr(api, "translate", AsyncMock(return_value="guarded"))
        original = "1\n00:00:01,000 --> 00:00:02,000\nHello\n"
        _, card = flow.translations.remember(user, original, srt=True, source=sess)
        job = NS()
        assert await flow.translations.translated(user, card, job) == "guarded"
        assert api.translate.await_args.args[3] == original

    asyncio.run(go())


def test_translation_health_snapshot_and_secrets_repr(tmp_path):
    async def go():
        cfg, db, now, g = await environment(tmp_path)
        from bot.tg.health import Health

        ctx = NS(db=db, cfg=cfg, downloader=NS(version="test"))
        health = Health(ctx)
        health.run_once = AsyncMock(return_value=[])
        try:
            rid = await g.reserve(1, 12)
            await g.uploading(rid)
            await g.settle(rid)
            assert "Translation: 12/500000 chars today" in await health.report()
            assert not next(f for f in dataclasses.fields(Settings) if f.name == "translate_api_key").repr
        finally:
            await db.close()

    asyncio.run(go())


def test_telegram_commands_metadata_and_owner_menu():
    async def go():
        languages = ("en", "nl")
        client = NS(set_bot_commands=AsyncMock(), invoke=AsyncMock(), resolve_peer=AsyncMock(return_value="self-peer"))
        await configure_navigation(client, NS(languages=languages, owner_id=42))
        calls = client.set_bot_commands.await_args_list
        user_menus = [c for c in calls if "scope" not in c.kwargs]
        owner_menus = [c for c in calls if "scope" in c.kwargs]
        assert [c.kwargs.get("language_code") for c in user_menus] == ["", *languages]
        assert [c.kwargs.get("language_code") for c in owner_menus] == [None, *languages]
        for call in calls:
            assert {"tools", "convert", "song", "transcribe", "translate"} <= {c.command for c in call.args[0]}
            assert "premium" not in {c.command for c in call.args[0]}
        for call in owner_menus:
            assert call.kwargs["scope"].chat_id == 42
            assert {"grant", "revoke", "users", "cookies", "doctor"} <= {c.command for c in call.args[0]}
        assert not {"grant", "revoke", "doctor"} & {c.command for call in user_menus for c in call.args[0]}
        assert next(c.description for c in owner_menus[-1].args[0] if c.command == "doctor") == (
            "Controleer de lokale installatie"
        )
        metadata = [c.args[0] for c in client.invoke.await_args_list[:-1]]
        assert all(len(m.description) <= 512 and len(m.about) <= 120 for m in metadata)
        assert client.invoke.await_args.args[0].user_id == "self-peer"

    asyncio.run(go())


def test_pending_navigation_does_not_capture_labels_commands_or_unmatched_media(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        db = Database()
        await db.connect(tmp_path / "pending.sqlite")
        flow.nav.pending = Pending(db, "default")
        try:
            await flow.nav.pending.set(1, 1, "translate", ("text",))
            for text in ("/help", LABELS["tools"]):
                assert not await flow.nav.text(user, NS(text=text, chat=NS(id=1)))
            assert await flow.nav.pending.take(1, 1, "text") == "translate"
            await flow.nav.pending.set(1, 1, "convert", ("video",))
            assert not await flow.nav.text(user, NS(text="my song", chat=NS(id=1)))
            flow.uploads.metadata_limits = lambda media: None
            ctx.send.reset_mock()
            flow.uploads.conversions.show = AsyncMock()
            assert await flow.nav.media(user, message("video"))
            flow.uploads.conversions.show.assert_awaited_once()
            assert not await flow.nav.media(user, message("video"))  # existing reactive path remains caller's fallback
            await flow.nav.pending.set(1, 1, "compress", TOOLS["compress"][2])
            assert not await flow.nav.media(user, message("voice"))
            assert await flow.nav.pending.take(1, 1, "video") == "compress"
            await flow.nav.pending.set(1, 1, "translate", ("text",), ttl=-1)
            assert await flow.nav.text(user, NS(text="expired input", chat=NS(id=1)))
            assert "expired" in ctx.send.await_args.args[1]
        finally:
            await db.close()

    asyncio.run(go())


def test_hub_arms_input_in_place_and_cancel(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        db = Database()
        await db.connect(tmp_path / "hub.sqlite")
        flow.nav.pending = Pending(db, "default")
        for key, value in vars(config()).items():
            setattr(ctx.cfg, key, value)
        ctx.gate = AsyncMock(return_value=user)
        app = App()
        register_navigation(app, ctx, flow)
        msg = NS(id=10, chat=NS(id=1))
        try:
            for tool in TOOLS:
                q = NS(from_user=user, message=msg, data="ui:tool:" + tool, answer=AsyncMock())
                await app.handlers["hub_cb"](ctx.client, q)
                assert await flow.nav.pending.take(1, 1, TOOLS[tool][2][0]) == tool
                text = ctx.edit.await_args.args[2]
                assert text.startswith(TOOLS[tool][0]) and TOOLS[tool][1] in text
                q.data = "ui:go:" + tool
                await app.handlers["hub_cb"](ctx.client, q)
                from pyrogram.types import ForceReply

                assert not ctx.send.await_count and not isinstance(ctx.edit.await_args.args[3], ForceReply)
                q.data = "ui:cancel"
                await app.handlers["hub_cb"](ctx.client, q)
                assert await flow.nav.pending.take(1, 1, TOOLS[tool][2][0]) is None
        finally:
            await db.close()

    asyncio.run(go())


def test_language_change_restores_keyboard_and_target_stays_separate(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.cfg.languages = ("en", "nl")
        ctx.gate = AsyncMock(return_value=user)
        ctx.save_settings = AsyncMock()
        user.plan.name = "granted"
        app = App()
        register_user_handlers(app, ctx, flow)
        q = NS(from_user=user, message=NS(id=10, chat=NS(id=1)), data="st:setl:nl", answer=AsyncMock())
        with use_lang("en"):
            await app.handlers["settings_cb"](ctx.client, q)
            assert user.lang == "nl" and user.settings.translate_to == ""
            assert ctx.send.await_args.args[2].keyboard[0][0] == load_catalog("nl")["🧰 Tools"]
            q.data = "st:settarget:fr"
            await app.handlers["settings_cb"](ctx.client, q)
            assert user.lang == "nl" and user.settings.translate_to == "fr"
            q.data = "st:keyboard"
            await app.handlers["settings_cb"](ctx.client, q)
            assert not user.settings.keyboard

    asyncio.run(go())


def test_deep_links_and_commands_open_tool_screens(tmp_path):
    async def go():
        ctx, flow, user = setup(tmp_path)
        ctx.gate = AsyncMock(return_value=user)
        flow.nav.screen = AsyncMock()
        flow.nav.restore = AsyncMock()
        app = App()
        register_user_handlers(app, ctx, flow)
        register_navigation(app, ctx, flow)
        for tool in ("tools", "convert", "song", "translate"):
            m = NS(from_user=user, chat=NS(id=1), command=["start", tool])
            await app.handlers["start_cmd"](ctx.client, m)
            flow.nav.screen.assert_awaited_with(user, 1, None if tool == "tools" else tool)
        for tool in ("tools", "convert", "song", "transcribe", "translate"):
            m.command = [tool]
            await app.handlers["tool_cmd"](ctx.client, m)
            flow.nav.screen.assert_awaited_with(user, 1, None if tool == "tools" else tool)

    asyncio.run(go())


def test_new_strings_present_in_every_catalog():
    from tools.i18n_extract import extract, problems

    source = set(extract())
    for lang in ("nl",):
        catalog = load_catalog(lang)
        assert set(catalog) == source
        assert all(not problems(k, v) for k, v in catalog.items())


def test_lyrics_text_search_uses_existing_client():
    async def go():
        paths = []

        def get(path):
            paths.append(path)
            return [
                {"trackName": "Title", "artistName": "Artist", "plainLyrics": "Words"},
                {"trackName": "Title", "artistName": "Artist", "plainLyrics": "Words"},
                {"trackName": "No lyrics", "artistName": "Artist", "instrumental": True},
            ]

        client = lyrics.Client(get=get, clock=lambda: 100)
        assert await client.search("some lyric phrase") == [{"title": "Title", "artist": "Artist"}]
        assert paths == ["search?q=some+lyric+phrase"]

    asyncio.run(go())
