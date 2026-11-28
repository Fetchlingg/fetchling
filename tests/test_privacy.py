"""Privacy guarantees: revocations stick, logs and stats never keep full links, strangers aren't stored."""

import asyncio
import logging
from types import SimpleNamespace as NS

from bot.db import Database
from bot.redact import RedactingFormatter, redact_urls
from bot.tg import handlers_admin as owner
from bot.tg.ctx import Ctx


def test_redact_urls_keeps_only_the_site():
    text = "download ok https://user:pw@www.youtube.com/watch?v=secret123&t=4 and http://x.com/a/status/9"
    out = redact_urls(text)
    assert "secret123" not in out and "status/9" not in out and "pw" not in out
    assert "https://www.youtube.com/…" in out and "http://x.com/…" in out
    record = logging.LogRecord("bot", logging.INFO, __file__, 1, "ok %s", ("https://t.me/c/1/2?token=abc",), None)
    assert "token=abc" not in RedactingFormatter("%(message)s").format(record)


def test_revoke_survives_a_stale_grants_mirror(tmp_path):
    async def go():
        path = tmp_path / "bot.db"
        db = Database()
        await db.connect(path)
        await db.grant_access(5, 30)
        stale = (tmp_path / "grants.json").read_text(encoding="utf-8")
        ctx = NS(
            cfg=NS(admin_ids=frozenset({1})),
            db=db,
            invalidate_user=lambda uid: None,
            user_jobs=NS(cancel_user=lambda uid: None),
        )
        await owner.revoke(ctx, 5)
        await db.close()
        (tmp_path / "grants.json").write_text(stale, encoding="utf-8")  # crash left the old mirror behind
        db = Database()
        await db.connect(path)
        try:
            assert not await db.has_access(5)
        finally:
            await db.close()
        # a lost database is still restored from the mirror
        path.unlink()
        for extra in tmp_path.glob("bot.db-*"):
            extra.unlink()
        db = Database()
        await db.connect(path)
        try:
            assert await db.has_access(5)
        finally:
            await db.close()

    asyncio.run(go())


def test_download_stats_keep_no_user_or_link(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "bot.db")
        try:
            await db.log_download(
                7, "https://www.instagram.com/p/PRIVATE123/?igsh=tok", "instagram:PRIVATE123|v720", False, True, None
            )
            rows = await db._read("SELECT user_id, url, key FROM downloads")
            assert rows == [{"user_id": None, "url": "https://www.instagram.com/", "key": "instagram:"}]
        finally:
            await db.close()

    asyncio.run(go())


def test_strangers_are_not_stored_but_the_owner_is(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "bot.db")
        try:
            cfg = NS(
                admin_ids=frozenset({1}),
                owner_id=1,
                max_filesize_mb=2000,
                max_jobs_per_user=3,
                daily_limit=0,
                languages=("en",),
            )
            ctx = Ctx.__new__(Ctx)
            ctx.cfg, ctx.db, ctx._user_rows = cfg, db, {}
            stranger = await ctx.load_user(NS(id=42, username="nosy", first_name="N", language_code="en"))
            assert not stranger.plan.has_access
            assert await db.get_user(42) is None
            me = await ctx.load_user(NS(id=1, username="me", first_name="Me", language_code="en"))
            assert me.plan.has_access and (await db.get_user(1))["username"] == "me"
        finally:
            await db.close()

    asyncio.run(go())


def test_revoke_drops_follows_and_live_waits(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "bot.db")
        try:
            await db.grant_access(5, 30)
            await db.sub_add(5, "https://www.youtube.com/@chan", "channel", "Chan", [])
            ctx = NS(
                cfg=NS(admin_ids=frozenset({1})),
                db=db,
                invalidate_user=lambda uid: None,
                user_jobs=NS(cancel_user=lambda uid: None),
            )
            await owner.revoke(ctx, 5)
            assert await db.sub_list(5) == []
        finally:
            await db.close()

    asyncio.run(go())


def test_cookie_upload_never_replaces_the_readme(tmp_path):
    from bot.cookies import CookieManager

    (tmp_path / "cookies").mkdir()
    (tmp_path / "cookies" / "README.txt").write_text("how to add cookies", encoding="utf-8")
    jar = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2000000000\tSID\tabc\n"
    out = CookieManager(tmp_path / "cookies", tmp_path / "data").save_upload("README.txt", jar.encode())
    assert (tmp_path / "cookies" / "README.txt").read_text(encoding="utf-8") == "how to add cookies"
    assert "cookies_README" in out


def test_signed_links_keep_their_query_bytes():
    from bot.tg.util import normalize_url

    url = "https://cdn.example.com/f.mp4?X-Sig=AbC%2Bd%3D&utm_source=x&Expires=1"
    assert normalize_url(url) == url  # unknown site: the query stays exactly as sent
    assert normalize_url("https://www.youtube.com/watch?v=a&utm_source=x") == "https://www.youtube.com/watch?v=a"
    assert normalize_url("https://User:PW@Example.COM/a").startswith("https://User:PW@example.com/")


def test_unresolvable_hosts_are_refused(monkeypatch):
    import socket

    import pytest

    from bot import netguard
    from bot.errors import UserFacingError

    def boom(*a, **k):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(netguard.socket, "getaddrinfo", boom)
    with pytest.raises(UserFacingError):
        netguard.guard_url("https://nowhere.invalid/x")


def test_feeds_of_expired_or_revoked_people_are_not_polled(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "bot.db")
        try:
            await db.grant_access(5, 30)
            await db.sub_add(5, "https://www.youtube.com/@a", "channel", "A", [])
            await db.sub_add(1, "https://www.youtube.com/@b", "channel", "B", [])  # the owner
            await db._tx(lambda c: c.execute("UPDATE users SET access_until = 1 WHERE id = 5"))  # grant ran out
            due = await db.feeds_due(2**40, owners=frozenset({1}))
            assert [f["url"] for f in due] == ["https://www.youtube.com/@b"]
            await db.forget_follows(5)
            assert len(await db.feeds_due(2**40)) == 1  # the orphan feed row is gone too
        finally:
            await db.close()

    asyncio.run(go())


def test_saved_requests_survive_a_second_crash(tmp_path):
    async def go():
        db = Database()
        await db.connect(tmp_path / "bot.db")
        try:
            for i in range(60):
                await db.pending_add(5, 5, f"https://youtu.be/v{i}", "v720", None, None, None)
            first = await db.pending_peek(0)
            assert len(first) == 50
            await db.pending_remove(first[0]["id"])  # started one, then crashed
            assert len(await db.pending_peek(0)) == 50  # the rest are still there
            assert len(await db.pending_peek(first[-1]["id"])) == 10  # and the batch after 50 is reachable
        finally:
            await db.close()

    asyncio.run(go())


def test_access_lost_checks_revoke_and_expiry():
    import time as _t

    from bot.tg.pipeline import access_lost

    ctx = NS(cfg=NS(admin_ids=frozenset({1})), revoked={7})
    plan = lambda **k: NS(has_access=True, name="granted", until=_t.time() + 60, **k)  # noqa: E731
    assert not access_lost(ctx, NS(id=1, plan=NS(has_access=True, name="owner", until=0)))
    assert not access_lost(ctx, NS(id=5, plan=plan()))
    assert access_lost(ctx, NS(id=7, plan=plan()))
    assert access_lost(ctx, NS(id=5, plan=NS(has_access=True, name="granted", until=_t.time() - 1)))


def test_every_ffmpeg_input_is_local_media_only():
    from bot.downloader import harden_inputs

    cmd = harden_inputs(["ffmpeg", "-y", "-i", "a.mp4", "-i", "cover.jpg", "out.mp4"])
    assert cmd.count("-protocol_whitelist") == 2 and cmd.count("-format_whitelist") == 2
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"
    again = harden_inputs(cmd)
    assert again == cmd  # already hardened inputs are left alone


def test_shared_address_ranges_are_not_public():
    from bot.netguard import _ip_is_public

    assert not _ip_is_public("100.64.1.2") and not _ip_is_public("10.0.0.1") and _ip_is_public("8.8.8.8")


def test_feed_burst_is_queued_not_dropped(tmp_path):
    from unittest.mock import AsyncMock as AM

    from bot.tg.subscriptions import Subscriptions

    async def go():
        db = Database()
        await db.connect(tmp_path / "bot.db")
        try:
            url = "https://example.com/feed"
            await db.sub_add(5, url, "video", "Feed", ["old"])
            u = NS(id=5, lang="en", plan=NS(has_access=True, name="granted", until=2**40))
            ctx = NS(db=db, cfg=NS(subs_max_new_per_check=3), draining=False, user_by_id=AM(return_value=u))
            subs = Subscriptions(ctx, None)
            subs._list = AM(
                return_value=(
                    "Feed",
                    [{"id": f"n{i}", "url": f"https://example.com/{i}"} for i in range(5)]
                    + [{"id": "old", "url": "https://example.com/o"}],
                )
            )
            subs._deliver = AM(return_value=True)
            await subs.check_feed((await db.feeds_due(2**40))[0])
            assert subs._deliver.await_count == 3  # the per-check limit
            assert len(await db.feed_pending(url)) == 2  # the other two wait for the next check
        finally:
            await db.close()

    asyncio.run(go())
