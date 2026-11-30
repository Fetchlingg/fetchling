"""Cloud speech-to-text (Google AI Studio / OpenAI-compatible): no network; real SQLite races, fake HTTP."""

import asyncio
import dataclasses
import io
import json
import re
import socket
import ssl
import threading
import time
import traceback
import urllib.error
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import SID, URL, info, message, setup

from bot import media_tools as mt
from bot import speech
from bot import stt_api as api
from bot.config import Settings
from bot.db import Database, _run
from bot.errors import UserFacingError
from bot.stt_guard import BreakerOpen, Guard
from bot.tg.handlers_media import CALLBACK_RE, UploadSession
from bot.tg.pipeline import Session


def config():
    fields = {f.name: f.default for f in dataclasses.fields(Settings) if f.name.startswith("stt_")}
    return NS(
        **(
            fields
            | dict(
                stt_api_key="test-only-credential",
                admin_ids=frozenset({99}),
                ai_provider="openai",
                stt_api_url="https://api.example.test/v1/audio/transcriptions",
                stt_model="whisper-1",
                whisper_model="",
                whisper_timeout=60,
                whisper_max_duration=600,
                media_timeout=30,
            )
        )
    )


# The rollover tests jump ahead a day and expect the same month, so they start mid-month
# instead of today (which fails on the last day of a month).
MID_MONTH = 1_768_046_400.0  # 2026-01-10 12:00 UTC


async def environment(tmp_path):
    cfg, db, now = config(), Database(), [time.time()]
    await db.connect(tmp_path / "stt.sqlite")
    for uid in range(1, 10):
        await db.upsert_user(uid, None, None)

        async def tx(conn):
            await _run(conn, "UPDATE users SET access_until=? WHERE id=?", (now[0] + 1e8, uid))

        await db._tx(tx)
    alert = AsyncMock()
    return cfg, db, now, Guard(db, cfg, clock=lambda: now[0], alert=alert), alert


async def paid(guard, uid, duration):
    rid = await guard.reserve(uid, duration)
    await guard.uploading(rid)
    await guard.settle(rid)
    await guard.budget_alert()
    return rid


@pytest.mark.parametrize("duration", [0, -1, 601, float("nan"), float("inf"), None, "10"])
def test_refuse_invalid_duration_before_reservation(tmp_path, duration):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        try:
            with pytest.raises(UserFacingError):
                await guard.reserve(1, duration)
            assert (await guard.snapshot())[:2] == (0, 0)
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("limit", ["minutes", "calls", "global_day", "global_month"])
def test_caps_and_admin_exemption(tmp_path, limit):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        try:
            if limit == "minutes":
                cfg.stt_user_daily_minutes = 1
            if limit == "calls":
                cfg.stt_user_daily_calls = 1
            if limit == "global_day":
                cfg.stt_global_daily_minutes = 1
            if limit == "global_month":
                cfg.stt_global_monthly_minutes = 1
            await paid(guard, 1, 60)
            now[0] += 30
            with pytest.raises(UserFacingError):
                await guard.reserve(1, 1)
            if limit.startswith("global"):
                with pytest.raises(UserFacingError):
                    await guard.reserve(99, 1)
                assert alert.await_count == 1
            else:
                await paid(guard, 99, 61)
                assert (await guard.snapshot())[0] == pytest.approx(121 / 60)
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("limit", ["global", "user", "concurrency", "same_user"])
def test_atomic_reservations_gather_across_connections(tmp_path, limit):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        other = Database()
        await other.connect(tmp_path / "stt.sqlite")
        guard2 = Guard(other, cfg, clock=lambda: now[0], alert=alert)
        try:
            if limit == "global":
                cfg.stt_global_daily_minutes = 1
            if limit == "user":
                cfg.stt_user_daily_minutes = 0
            users = [1] * 8 if limit in ("user", "same_user") else range(1, 9)
            results = await asyncio.gather(
                *((guard if i % 2 else guard2).reserve(uid, 40) for i, uid in enumerate(users)), return_exceptions=True
            )
            success = [r for r in results if isinstance(r, int)]
            assert len(success) == {"global": 1, "user": 0, "concurrency": 2, "same_user": 1}[limit]
            assert (await guard.snapshot())[0] == pytest.approx(len(success) * 40 / 60)
        finally:
            await other.close()
            await db.close()

    asyncio.run(go())


def test_refund_cooldown_idempotence_and_fraction_rounding(tmp_path):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        try:
            rid = await guard.reserve(1, 1.01)
            assert (await guard.snapshot())[0] == 2 / 60
            await guard.settle(rid)
            await guard.settle(rid)
            assert (await guard.snapshot())[0] == 0
            with pytest.raises(UserFacingError) as err:
                await guard.reserve(1, 2)
            assert err.value.code == "stt_busy"
            now[0] += 20
            await paid(guard, 1, 1.01)
            assert (await guard.snapshot())[0] == 2 / 60
        finally:
            await db.close()

    asyncio.run(go())


def test_day_rollover_month_budget_restart_and_crash_leases(tmp_path):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        now[0] = MID_MONTH
        cfg.stt_global_monthly_minutes = 1
        try:
            rid = await guard.reserve(1, 60)
            await guard.uploading(rid)
            await db.close()
            await db.connect(tmp_path / "stt.sqlite")
            assert (await guard.snapshot())[:2] == (1, 1)
            now[0] += 86400
            assert (await guard.snapshot())[:2] == (0, 1)
            with pytest.raises(UserFacingError):
                await guard.reserve(2, 1)
            now[0] += 32 * 86400
            assert (await guard.snapshot())[:2] == (0, 0)
            # Expired crash lease no longer blocks the user, but old spend was never refunded.
            await paid(guard, 1, 60)
            old = await db._read("SELECT * FROM stt_usage ORDER BY day")
            assert [r["seconds"] for r in old] == [60, 60]
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("status", [0, 401, 402, 403, 429, 500, 503])
def test_breaker_opens_persists_alerts_once_and_recovers(tmp_path, status):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        try:
            count = 1 if status in (401, 402, 403) else 3
            for _ in range(count):
                await guard.result(status)
            assert (await guard.snapshot())[2]
            with pytest.raises(BreakerOpen):
                await guard.reserve(1, 1)
            await db.close()
            await db.connect(tmp_path / "stt.sqlite")
            with pytest.raises(BreakerOpen):
                await guard.reserve(1, 1)
            assert alert.await_count == 1
            await guard.result()  # racing success cannot close a freshly opened breaker
            assert (await guard.snapshot())[2]
            now[0] += (3600 if status in (401, 402, 403) else 600) + 1
            await paid(guard, 1, 1)
            await guard.result()
            assert not (await guard.snapshot())[2]
        finally:
            await db.close()

    asyncio.run(go())


@pytest.mark.parametrize("access", ["expired", "unknown", "revoked_after_reserve"])
def test_access_is_current_in_database_at_reserve_and_upload(tmp_path, access):
    async def go():
        cfg, db, now, guard, alert = await environment(tmp_path)
        try:
            rid = await guard.reserve(1, 10) if access == "revoked_after_reserve" else None

            async def tx(conn):
                await _run(conn, "UPDATE users SET access_until=0 WHERE id=1")

            await db._tx(tx)
            with pytest.raises(UserFacingError):
                if rid:
                    await guard.uploading(rid)
                else:
                    await guard.reserve(123 if access == "unknown" else 1, 10)
            if rid:
                await guard.settle(rid)
            assert (await guard.snapshot())[0] == 0
        finally:
            await db.close()

    asyncio.run(go())


def test_multipart_has_only_model_response_format_and_file(tmp_path):
    file = tmp_path / "private-user-123.mp3"
    file.write_bytes(b"FAKE_AUDIO")
    body, content_type = api.multipart(file, "whisper-1")
    assert content_type.startswith("multipart/form-data; boundary=stt-")
    assert re.findall(rb'name="([^"]+)";', body) == [b"file"]
    assert body.count(b"Content-Disposition:") == 3
    assert b"whisper-1" in body and b"FAKE_AUDIO" in body and b'filename="audio.mp3"' in body
    assert b"private-user" not in body and b"audioUrl" not in body and b"language" not in body
    assert body.endswith(b"--\r\n")


@pytest.mark.parametrize("size", [0, api.MAX_UPLOAD, api.MAX_UPLOAD + 1])
def test_multipart_refuses_oversize_or_empty(tmp_path, size):
    file = tmp_path / "audio.mp3"
    file.write_bytes(b"x" * size)
    with pytest.raises(api.APIError):
        api.multipart(file, "whisper-1")


class Response(io.BytesIO):
    status = 200


@pytest.mark.parametrize(
    "case", ["ok", "auth", "balance", "redirect", "5xx", "timeout", "bad_json", "oversize", "202", "echo_key"]
)
def test_http_contract_safe_errors_no_key_in_tracebacks_or_logs(monkeypatch, caplog, case):
    cfg = config()
    observed = []

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == cfg.stt_api_url and request.method == "POST"
            assert request.headers["Authorization"] == "Bearer " + cfg.stt_api_key
            assert "User-agent" in request.headers and timeout == 120
            assert request.data == b"body"
            if case in ("auth", "balance", "redirect", "5xx"):
                code = {"auth": 401, "balance": 402, "redirect": 302, "5xx": 503}[case]
                raise urllib.error.HTTPError(request.full_url, code, cfg.stt_api_key, {}, io.BytesIO(b"private audio"))
            if case in ("timeout", "echo_key"):
                raise TimeoutError(cfg.stt_api_key)
            response = Response(
                b'{"text":"hello", "duration":10}'
                if case == "ok"
                else b"x" * (api.MAX_RESPONSE + 1)
                if case == "oversize"
                else b"bad"
            )
            if case == "202":
                response.status = 202
            return response

    def build(*handlers):
        observed.extend(handlers)
        return Opener()

    monkeypatch.setattr(api.urllib.request, "build_opener", build)
    if case == "ok":
        assert api.upload(cfg, b"body", "multipart/form-data")["text"] == "hello"
    else:
        with pytest.raises(api.APIError) as error:
            api.upload(cfg, b"body", "multipart/form-data")
        detail = "".join(traceback.format_exception(error.value))
        assert cfg.stt_api_key not in detail and "private audio" not in detail
        assert cfg.stt_api_key not in caplog.text
        if case in ("auth", "balance", "redirect", "5xx"):
            assert error.value.status == {"auth": 401, "balance": 402, "redirect": 302, "5xx": 503}[case]
    assert any(isinstance(h, api.NoRedirect) and h.redirect_request(None) is None for h in observed)
    tls = next(h for h in observed if isinstance(h, api.urllib.request.HTTPSHandler))
    assert tls._context.verify_mode == ssl.CERT_REQUIRED and tls._context.check_hostname
    assert next(h for h in observed if isinstance(h, api.urllib.request.ProxyHandler)).proxies == {}


@pytest.mark.parametrize(
    "change",
    [
        dict(stt_api_url="http://api.example.test/v1/audio/transcriptions"),
        dict(stt_api_url=""),
        dict(stt_api_key=""),
        dict(stt_model=""),
        dict(ai_provider=""),
        dict(ai_provider="other"),
    ],
)
def test_unconfigured_or_plain_http_never_uploads(monkeypatch, change):
    cfg = config()
    for name, value in change.items():
        setattr(cfg, name, value)
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda *a: pytest.fail("unexpected network"))
    with pytest.raises(api.APIError) as error:
        api.upload(cfg, b"body", "multipart/form-data")
    assert not error.value.uploaded


def test_google_ai_studio_sends_audio_in_a_chat_message(tmp_path, monkeypatch):
    import base64

    file = tmp_path / "private-user-123.mp3"
    file.write_bytes(b"FAKE_AUDIO")
    cfg = config()
    cfg.ai_provider = "google"
    cfg.stt_model = "gemini-flash-latest"
    cfg.stt_api_url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    body, content_type = api.request_body(cfg, file)
    payload = json.loads(body)
    assert content_type == "application/json" and payload["model"] == "gemini-flash-latest"
    parts = payload["messages"][0]["content"]
    assert parts[0]["type"] == "text" and "Transcribe" in parts[0]["text"]
    assert parts[1] == {
        "type": "input_audio",
        "input_audio": {"data": base64.b64encode(b"FAKE_AUDIO").decode(), "format": "mp3"},
    }
    assert b"private-user" not in body

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == cfg.stt_api_url
            assert request.headers["Authorization"] == "Bearer " + cfg.stt_api_key
            return Response(b'{"choices":[{"message":{"content":"  hallo wereld  "},"finish_reason":"stop"}]}')

    monkeypatch.setattr(api.urllib.request, "build_opener", lambda *a: Opener())
    assert api.upload(cfg, body, content_type) == {"text": "hallo wereld"}


def test_settings_build_google_and_openai_endpoints(monkeypatch, tmp_path):
    from bot import config as config_module

    for key in (
        "AI_PROVIDER",
        "AI_API_KEY",
        "AI_BASE_URL",
        "STT_MODEL",
        "TRANSLATE_MODEL",
        "SPEECH_TO_TEXT",
        "TRANSLATION",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AI_PROVIDER", "google")
    monkeypatch.setenv("AI_API_KEY", "k")
    ai = config_module._ai()
    assert ai["stt_api_url"] == config_module.GOOGLE_BASE_URL + "/chat/completions"
    assert ai["translate_api_url"] == config_module.GOOGLE_BASE_URL + "/chat/completions"
    assert ai["stt_model"] == ai["translate_model"] == "gemini-flash-latest"
    monkeypatch.setenv("AI_PROVIDER", "openai")
    monkeypatch.setenv("AI_BASE_URL", "https://nano-gpt.com/api/v1/")
    ai = config_module._ai()
    assert ai["stt_api_url"] == "https://nano-gpt.com/api/v1/audio/transcriptions"
    assert ai["translate_api_url"] == "https://nano-gpt.com/api/v1/chat/completions"
    monkeypatch.setenv("AI_BASE_URL", "http://insecure.test/v1")
    with pytest.raises(config_module._ConfigError):
        config_module._ai()
    monkeypatch.setenv("AI_BASE_URL", "https://nano-gpt.com/api/v1")
    monkeypatch.setenv("SPEECH_TO_TEXT", "false")
    assert config_module._ai()["stt_api_key"] == "" and config_module._ai()["translate_api_key"] == "k"
    monkeypatch.setenv("AI_API_KEY", "")
    assert config_module._ai()["ai_provider"] == ""


async def cloud_context(tmp_path, monkeypatch):
    cfg, db, now, guard, alert = await environment(tmp_path)
    ctx, flow, user = setup(tmp_path)
    for key, value in vars(cfg).items():
        setattr(ctx.cfg, key, value)
    ctx.db = db

    async def process(argv, timeout, **kwargs):
        assert mt.FFMPEG_SLOT.locked()
        from bot import media_tools as _mt

        assert argv[: len(_mt.NICE)] == _mt.NICE and "-protocol_whitelist" in argv
        Path(argv[-1]).write_bytes(b"encoded")

    monkeypatch.setattr(mt, "FFMPEG_SLOT", asyncio.Semaphore(1))
    monkeypatch.setattr(mt, "process", AsyncMock(side_effect=process))
    monkeypatch.setattr(mt, "probe", AsyncMock(return_value={"duration": 10, "audio": "mp3"}))
    monkeypatch.setattr(api, "upload", lambda *a: {"text": "Hello world"})
    return ctx, flow, user, guard


def test_consent_is_explicit_and_once_per_request_for_both_paths(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        try:
            sess = UploadSession(1, mt.media_from_message(message("voice")), 10)
            await flow.features.uploaded_transcript(user, SID, sess, message("voice"))
            ctx.client.download_media.assert_not_awaited()
            notice = ctx.send.await_args
            assert "external speech service" in notice.args[1]
            callback = notice.args[2].inline_keyboard[0][0].callback_data
            assert re.fullmatch(CALLBACK_RE, callback) and len(callback.encode()) <= 64
            await flow.features.uploaded_transcript(user, SID, sess, message("voice"), confirmed=True)
            assert flow.pipe.consume.await_count == 1
            assert sum("external speech service" in c.args[1] for c in ctx.send.await_args_list) == 1
            await flow.features.transcript(user, SID, Session(1, URL, info()), message("video"))
            assert ctx.send.await_args.args[2].inline_keyboard[0][0].callback_data == f"ts:{SID}"
            assert not ctx.working_dirs
        finally:
            await ctx.db.close()

    asyncio.run(go())


@pytest.mark.parametrize(
    "case", ["private", "owner", "access", "quota", "drain", "expired", "duration", "zero", "oversize"]
)
def test_cloud_upload_gates_and_real_probe_limits(tmp_path, monkeypatch, case):
    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        # A sync transport runs in a thread; fail loudly if a forbidden path reaches it.
        monkeypatch.setattr(api, "upload", lambda *a: pytest.fail("forbidden cloud request"))
        sess = UploadSession(1, mt.media_from_message(message("voice")), 10)
        msg = message("voice")
        try:
            if case == "private":
                msg.chat.id = -100
            if case == "owner":
                sess.user_id = 2
            if case == "access":
                user.plan.has_access = False
            if case == "quota":
                flow.pipe.quota_blocked.return_value = True
            if case == "drain":
                ctx.draining = True
            if case == "expired":

                async def tx(conn):
                    await _run(conn, "UPDATE users SET access_until=0 WHERE id=1")

                await ctx.db._tx(tx)
            if case in ("duration", "zero"):
                mt.probe.return_value = {"duration": 601 if case == "duration" else 0, "audio": "mp3"}
            if case == "oversize":

                async def encode(argv, *a, **kw):
                    Path(argv[-1]).write_bytes(b"x" * api.MAX_UPLOAD)

                mt.process.side_effect = encode
            await flow.features.uploaded_transcript(user, SID, sess, msg, confirmed=True)
            flow.pipe.consume.assert_not_awaited()
            assert (await guard.snapshot())[0] == 0
            assert not ctx.working_dirs and not ctx.user_jobs.count()
        finally:
            await ctx.db.close()

    asyncio.run(go())


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("opened", [False, True])
def test_api_outage_local_fallback_only_when_configured(tmp_path, monkeypatch, fallback, opened):
    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        ctx.cfg.whisper_model = "tiny" if fallback else ""
        guard.cfg.whisper_model = ctx.cfg.whisper_model
        calls = []

        def fail(*args):
            calls.append(1)
            raise api.APIError(503)

        monkeypatch.setattr(api, "upload", fail)
        local = AsyncMock(return_value=[speech.Cue(0, 10, "local")])
        monkeypatch.setattr(speech, "transcribe", local)
        try:
            if opened:
                # Use wall-clock guard in the production flow; open far into the future.
                async def tx(conn):
                    await _run(conn, "UPDATE stt_state SET open_until=1e12 WHERE id=1")

                await ctx.db._tx(tx)
            sess = UploadSession(1, mt.media_from_message(message("voice")), 10)
            await flow.features.uploaded_transcript(user, SID, sess, message("voice"), confirmed=True)
            assert len(calls) == (0 if opened else 1)
            assert local.await_count == int(fallback)
            assert flow.pipe.consume.await_count == int(fallback)
            assert (await guard.snapshot())[0] == (0 if opened else 10 / 60)
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_feature_off_is_lazy_and_cloud_settings_hide_key():
    cfg = config()
    cfg.stt_api_key = ""
    assert not speech.enabled(cfg)
    cfg.whisper_model = "tiny"
    assert speech.enabled(cfg)
    field = next(f for f in dataclasses.fields(Settings) if f.name == "stt_api_key")
    assert not field.repr


def test_cancel_keeps_budget_and_concurrency_until_http_thread_finishes(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        entered, release = threading.Event(), threading.Event()

        def upload(*args):
            entered.set()
            release.wait(5)
            return {"text": "hello"}

        monkeypatch.setattr(api, "upload", upload)
        job = ctx.user_jobs.start(1, 1, 2)
        source = tmp_path / "source"
        source.write_bytes(b"audio")
        try:
            task = asyncio.create_task(flow.features.speech_file(user, source, job, 20, 1))
            await asyncio.to_thread(entered.wait, 3)
            assert entered.is_set()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            with pytest.raises(UserFacingError):
                await guard.reserve(1, 10)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await guard.snapshot())[0] == 10 / 60
            assert not (await ctx.db._read("SELECT * FROM stt_requests WHERE active=1"))
        finally:
            release.set()
            ctx.user_jobs.finish(job)
            await ctx.db.close()

    asyncio.run(go())


@pytest.mark.parametrize("reason", [socket.gaierror("redacted-test"), ConnectionRefusedError("redacted-test")])
def test_proven_connection_failure_is_refundable(monkeypatch, reason):
    class Opener:
        def open(self, *args, **kwargs):
            raise urllib.error.URLError(reason)

    monkeypatch.setattr(api.urllib.request, "build_opener", lambda *a: Opener())
    with pytest.raises(api.APIError) as error:
        api.upload(config(), b"audio", "multipart/form-data")
    assert not error.value.uploaded


@pytest.mark.parametrize("case", ["encode", "connect", "truncated", "unknown_output"])
def test_cloud_preupload_failures_refund_and_never_consume_download(tmp_path, monkeypatch, case):
    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        try:
            if case == "encode":
                mt.process.side_effect = UserFacingError("media_failed")
            if case == "connect":

                def fail(*a):
                    raise api.APIError(uploaded=False)

                monkeypatch.setattr(api, "upload", fail)
            if case in ("truncated", "unknown_output"):
                mt.probe.side_effect = [
                    {"audio": "aac", "duration": 10},
                    {"audio": "mp3", "duration": 1 if case == "truncated" else float("nan")},
                ]
            sess = UploadSession(1, mt.media_from_message(message("voice")), 10)
            await flow.features.uploaded_transcript(user, SID, sess, message("voice"), confirmed=True)
            assert (await guard.snapshot())[0] == 0
            flow.pipe.consume.assert_not_awaited()
            assert not await ctx.db._read("SELECT * FROM stt_requests WHERE active=1")
            assert not ctx.working_dirs
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_health_usage_and_alert_only_first_admin(tmp_path, monkeypatch):
    from bot.tg.health import Health

    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        try:
            ctx.cfg.admin_ids = frozenset({99, 100})
            await paid(guard, 1, 60)
            health = Health(ctx)
            health.run_once = AsyncMock(return_value=[])
            ctx.db.recent_downloads = AsyncMock(return_value=[])
            ctx.downloader.version = "test"
            report = await health.report()
            assert "STT: 1.0/300 min today; 1.0/3000 min month; breaker closed" in report
            await flow.features.stt_alert("budget")
            assert ctx.send.await_args.args[0] == 99
            assert ctx.send.await_count == 1
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_url_confirmation_runs_existing_downloader_and_actual_probe(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user, guard = await cloud_context(tmp_path, monkeypatch)
        try:

            async def download(url, choice, *, info, max_bytes, max_height, extra_opts, progress, cancel, job_dir):
                assert mt.FFMPEG_SLOT.locked() and choice.kind == "audio"
                source = job_dir / "source.m4a"
                source.write_bytes(b"audio")
                return NS(files=[source])

            ctx.downloader.download.side_effect = download
            await flow.features.transcript(user, SID, Session(1, URL, info()), message("video"), "ts")
            assert ctx.downloader.download.await_count == 1
            assert flow.pipe.consume.await_count == 1
            assert (await guard.snapshot())[0] == 10 / 60
            assert not ctx.working_dirs
        finally:
            await ctx.db.close()

    asyncio.run(go())


def test_no_key_hides_cloud_buttons_and_never_uploads(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = setup(tmp_path)
        monkeypatch.setattr(api, "upload", lambda *a: pytest.fail("feature off"))
        await flow.uploads.received(user, message("voice"))
        assert all(
            "transcript" not in b.callback_data for row in ctx.send.await_args.args[2].inline_keyboard for b in row
        )
        sess = UploadSession(1, mt.media_from_message(message("voice")), 10)
        await flow.features.uploaded_transcript(user, SID, sess, message("voice"), confirmed=True)
        ctx.client.download_media.assert_not_awaited()
        flow.pipe.consume.assert_not_awaited()

    asyncio.run(go())
