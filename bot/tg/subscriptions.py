"""Follow a channel / playlist and get its new uploads automatically.

How it works:
* Following stores the feed's current entries as "already seen", so nothing old is re-sent.
* A background loop checks each followed feed about every SUBS_CHECK_MINUTES (one feed at a time, with a short
  random gap between feeds so we never hammer a site). Entries not seen before are new uploads.
* Each new upload is delivered to every follower through the normal pipeline (cache, quota, file limits), as a
  "quiet" job: if one item can't be fetched the user isn't spammed with errors. At most SUBS_MAX_NEW_PER_CHECK
  uploads per feed per check are sent; anything beyond that is marked seen (protects against floods when a
  channel re-orders or bulk-uploads).
* Works for anything yt-dlp lists as a playlist: YouTube channels/playlists, TikTok/Instagram profiles,
  SoundCloud, Bandcamp... and Spotify playlists/albums (matched to YouTube like normal Spotify links).
* Followers who lost access (their access ended or was revoked) are skipped until access is back.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import random
import re
import time
from typing import TYPE_CHECKING, Any

from pyrogram.types import ForceReply

from .. import spotify
from ..downloader import MediaInfo
from ..redact import redact_urls
from . import texts
from .ctx import access_lost
from .follow_targets import DestinationUnavailable, allowed_chat, targets_enabled
from .i18n import _, use_lang
from .util import BLOCKED_ERRORS, normalize_url

if TYPE_CHECKING:  # pragma: no cover
    from .ctx import Ctx, UserCtx
    from .pipeline import Pipeline

log = logging.getLogger(__name__)

FEED_GAP = (4.0, 9.0)  # pause between two feed checks (seconds)
LOOP_TICK = 60.0  # how often the loop looks for due feeds
FAILS_BEFORE_WARN = 12  # ~6 h of failures at the default 30-min interval -> tell the admin once
MAX_QUEUED_PER_CHECK = 50  # new uploads queued per feed per check (the rest are marked seen)
MAX_DELIVERY_ATTEMPTS = 6  # ~3 h of retries at the default interval, then the upload is skipped for that follower

_YT_CHANNEL = re.compile(
    r"^https?://(?:www\.|m\.)?youtube\.com/(@[\w.\-]+|channel/[\w\-]+|c/[\w\-]+|user/[\w\-]+)/?$", re.IGNORECASE
)


def feed_url(url: str) -> str:
    """Canonical feed URL. A bare YouTube channel page lists its *tabs*; its uploads live under /videos."""
    url = normalize_url(url).rstrip("/")
    m = _YT_CHANNEL.match(url)
    if m:
        return f"https://www.youtube.com/{m.group(1)}/videos"
    return url


def entry_id(entry: dict) -> str:
    """Stable id of a playlist entry (Spotify track id, else the extractor id, else its URL)."""
    track = entry.get("spotify")
    if track is not None:
        src = getattr(track, "src", "spotify")
        prefix = (
            "sp" if src == "spotify" or (src == "apple" and str(getattr(track, "id", "")).startswith("apple:")) else src
        )
        return f"{prefix}:{getattr(track, 'id', '') or getattr(track, 'label', '')}"
    return str(entry.get("id") or entry.get("url") or entry.get("webpage_url") or "")


def new_entries(entries: list[dict], seen: list[str]) -> list[dict]:
    """Entries not seen before, oldest first (feeds list newest first)."""
    known = set(seen)
    # Accept watermarks written by the already-deployed sprint as well as pre-sprint IDs.
    known.update("sp:" + value[6:] for value in seen if value.startswith("apple:apple:"))
    fresh = [e for e in entries if entry_id(e) and entry_id(e) not in known]
    return list(reversed(fresh))


class Subscriptions:
    def __init__(self, ctx: "Ctx", pipe: "Pipeline") -> None:
        self.ctx, self.pipe = ctx, pipe
        self._warned: set[str] = set()

    # ------------------------------------------------------------------ user actions
    async def follow(self, user: "UserCtx", url: str, info: MediaInfo, kind: str) -> str:
        """Follow the feed behind a playlist card. Returns the (translated) message to show."""
        ctx = self.ctx
        if access_lost(ctx, user) or not user.plan.playlists:
            return texts.no_access()
        if not ctx.cfg.subs_enabled:
            return texts.follow_disabled()
        if not info.is_playlist:
            return texts.follow_not_feed()
        limit = 0 if user.plan.is_admin else ctx.cfg.subs_max_per_user
        furl = feed_url(info.webpage_url or url) if info.extractor != "Spotify" else url
        entries = info.entries
        if furl != (info.webpage_url or url) and info.extractor != "Spotify":
            # e.g. a channel page: list its uploads tab so "seen" matches what the checker will see
            try:
                fresh = await ctx.run_extraction(lambda: ctx.downloader.extract(furl), 120)
                entries = fresh.entries if fresh.is_playlist else entries
            except Exception:  # noqa: BLE001
                log.info("follow: could not list %s, using the card's entries", furl, exc_info=True)
        seen = [entry_id(e) for e in entries if entry_id(e)]
        added = await ctx.db.sub_add(user.id, furl, kind, info.title, seen, limit=limit)
        if added is None:
            return texts.follow_limit(limit)
        if not added:
            return texts.follow_already()
        log.info("new follow (%s)", kind)
        return texts.follow_ok(info.title, kind, ctx.cfg.subs_check_minutes)

    # ------------------------------------------------------------------ background loop
    async def loop(self) -> None:
        while True:
            try:
                await self.check_due()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("subscription check failed")
            await asyncio.sleep(LOOP_TICK)

    async def check_due(self) -> int:
        """Check every feed whose last check is older than the interval. Returns how many were checked."""
        ctx = self.ctx
        if not ctx.cfg.subs_enabled or ctx.draining:
            return 0
        due = await ctx.db.feeds_due(
            int(time.time()) - ctx.cfg.subs_check_minutes * 60, owners=frozenset(ctx.cfg.admin_ids)
        )
        for i, feed in enumerate(due):
            if i:
                await asyncio.sleep(random.uniform(*FEED_GAP))
            await self.check_feed(feed)
        return len(due)

    async def _list(self, url: str) -> tuple[str | None, list[dict]]:
        if spotify.is_spotify_url(url):
            coll = await self.ctx.run_extraction(lambda: asyncio.to_thread(spotify.fetch, url), 60)
            return coll.title, [{"title": t.label, "spotify": t} for t in coll.tracks]
        info = await self.ctx.run_extraction(lambda: self.ctx.downloader.extract(url), 150)
        if not info.is_playlist:
            return info.title, []
        return info.title, info.entries

    async def check_feed(self, feed: dict) -> int:
        """One feed: find new entries, deliver them to followers. Returns the number of new entries found."""
        ctx = self.ctx
        url = feed["url"]
        if ctx.draining:
            return 0
        try:
            title, entries = await self._list(url)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if ctx.draining:
                return 0
            await ctx.db.feed_update(url, failed=True)
            fails = int(feed.get("fails") or 0) + 1
            log.info("feed check failed (%d in a row) %s: %s", fails, url, exc)
            if fails >= FAILS_BEFORE_WARN and url not in self._warned:
                self._warned.add(url)
                for chat in ctx.admin_targets():
                    ctx.spawn(
                        ctx.send(
                            chat,
                            f"🔔⚠️ A followed feed on <code>{texts.esc(redact_urls(url))}</code> "
                            f"keeps failing ({fails}×).",
                        ),
                        "feed-warn",
                    )
            await self._drain(url)
            return 0
        self._warned.discard(url)
        seen = list(feed.get("seen") or [])
        fresh = new_entries(entries, seen)
        # Queue every new upload (bounded); SUBS_MAX_NEW_PER_CHECK limits how many go out per check, in _drain.
        send = fresh[:MAX_QUEUED_PER_CHECK]  # oldest first: newer uploads stay at the top of the listing
        later = {entry_id(e) for e in fresh[MAX_QUEUED_PER_CHECK:]}
        # uploads over the bound stay unseen, so the next check queues them instead of skipping them
        all_ids = [entry_id(e) for e in entries if entry_id(e) and entry_id(e) not in later]
        known = set(all_ids)
        merged = all_ids + [s for s in seen if s not in known]
        followers = await ctx.db.feed_subscribers(url)
        deliveries = []
        for f in followers:
            follower = await ctx.user_by_id(int(f["user_id"]))
            if follower is None or access_lost(ctx, follower):
                continue  # access ended: nothing piles up for them
            for e in send:
                payload = dict(e)
                if payload.get("spotify") is not None:
                    payload["spotify"] = dataclasses.asdict(payload["spotify"])
                deliveries.append((int(f["user_id"]), entry_id(e), payload, f.get("kind") or "video"))
        # Queue rows and feed watermark commit together: no restart gap can lose a new upload.
        await ctx.db.feed_stage(url, merged, title, deliveries)
        await self._drain(url)
        return len(fresh)

    async def _drain(self, url):
        blocked = set()
        sent: dict[int, int] = {}
        per_check = max(1, int(getattr(self.ctx.cfg, "subs_max_new_per_check", 3) or 3))
        for row in await self.ctx.db.feed_pending(url):
            uid = row["user_id"]
            if uid in blocked or sent.get(uid, 0) >= per_check:
                continue  # the rest go out on the next check
            user = await self.ctx.user_by_id(uid)
            if (
                user is None
                or access_lost(self.ctx, user)
                or not await self.ctx.db.still_following(uid, url)
                or not await self._still_member(user)
            ):
                await self.ctx.db.feed_ack(uid, url, row["entry_id"])  # access ended / unfollowed / left: drop it
                continue
            sent[uid] = sent.get(uid, 0) + 1
            e = json.loads(row["entry"])
            if isinstance(e.get("spotify"), dict):
                e["spotify"] = spotify.Track(**e["spotify"])
            target = row.get("target_chat_id")
            if target is None:
                result = await self._deliver(user, row["title"], [e], row["kind"])
            else:
                result = await self._deliver(user, row["title"], [e], row["kind"], target=(row["sub_id"], target))
            if result:
                await self.ctx.db.feed_ack(uid, url, row["entry_id"])
            elif result is None:
                blocked.add(uid)  # out of quota: everything waits, and no try is used up
            elif await self.ctx.db.feed_failed(uid, url, row["entry_id"], MAX_DELIVERY_ATTEMPTS):
                log.warning("feed %s: gave up on one upload after %d tries", url, MAX_DELIVERY_ATTEMPTS)
            # A failed item must not hold back newer uploads: carry on with this follower's next one.

    async def _deliver(
        self, user: "UserCtx", feed_title: str, entries: list[dict], kind: str, *, target=None
    ) -> bool | None:
        """True = delivered, False = failed (uses up a try), None = out of quota (wait, no try used)."""
        from .pipeline import Req, spotify_meta  # local import: pipeline imports this module's users

        pipe, ctx = self.pipe, self.ctx
        with use_lang(user.lang):
            for e in entries:
                try:
                    if ctx.draining or await pipe.quota_blocked(user, cached=False):
                        return None  # restart pending / out of quota: wait, no try used
                    if access_lost(ctx, user):
                        return False
                    track = e.get("spotify")
                    if track is not None:
                        yt = await pipe.spotify_match(track)
                        if not yt:
                            return False
                        req = Req(
                            user, user.id, yt, pipe.spotify_choice(user, track), meta=spotify_meta(track), quiet=True
                        )
                    else:
                        url = e.get("url") or e.get("webpage_url")
                        if not url:
                            return False
                        req = Req(user, user.id, normalize_url(url), pipe.make_choice(user, kind=kind), quiet=True)
                    delivered = await self.deliver_request(req, kind, target)
                    if not delivered:
                        return None if ctx.draining or await pipe.quota_blocked(user, cached=False) else False
                except BLOCKED_ERRORS:
                    log.info("a follower blocked the bot; skipping")
                    return False
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    log.warning("a subscription delivery failed", exc_info=True)
                    return False
                await asyncio.sleep(random.uniform(1.0, 3.0))
        return True

    async def _still_member(self, user) -> bool:
        """The JOIN_CHANNEL rule also covers background deliveries. Asked fresh (not from the 10-minute cache),
        because whoever left the channel must stop receiving uploads right away."""
        join = getattr(self.ctx, "join_check", None)
        if join is None or join.channel is None:
            return True
        join.forget(user.id)
        return await join.is_member(user.id)

    async def deliver_request(self, req, kind, target):
        ctx, user = self.ctx, req.user
        if not await self._still_member(user):
            return False
        if target is None:
            return await self.pipe.request(req)
        sub_id, chat_id = target
        for _attempt in range(3):  # the person may move the target while an item is on its way

            async def verify(chat_id=chat_id):
                current = await ctx.db.sub_get(user.id, sub_id)
                if (
                    current is None
                    or current["target_chat_id"] != chat_id
                    or not await self._still_member(user)
                    or not await allowed_chat(ctx, user, chat_id, kind)
                ):
                    raise DestinationUnavailable()

            try:
                await verify()
                return await self.pipe.request(dataclasses.replace(req, chat_id=chat_id, check_destination=verify))
            except DestinationUnavailable:
                if access_lost(ctx, user) or not await self._still_member(user):
                    return False
                current = await ctx.db.sub_get(user.id, sub_id)
                if current is None:
                    return False
                if current["target_chat_id"] is None:  # they switched back to their private chat themselves
                    return await self.pipe.request(req)
                if current["target_chat_id"] != chat_id:  # moved to another chat: deliver there instead
                    chat_id = current["target_chat_id"]
                    continue
                if await ctx.db.sub_set_target(user.id, sub_id, None, previous=chat_id):
                    if access_lost(ctx, user):
                        return False
                    await ctx.send(
                        user.id, _("🔔 I can no longer send to the chosen chat. I'll send new uploads here.")
                    )
                return await self.pipe.request(req)
        return False

    async def prompt_target(self, user, sub_id):
        if not targets_enabled(self.ctx, user) or not await self.ctx.db.sub_get(user.id, sub_id):
            return
        prompt = await self.ctx.send(
            user.id,
            _(
                "Reply with the group's or channel's @username or numeric chat ID. You must be an admin and the bot must be able to send files there."
            ),
            ForceReply(selective=True),
        )
        if prompt:
            self.ctx.sessions.put(sub_id, sid=f"target:{user.id}:{prompt.id}")

    async def target_reply(self, user, message):
        reply = getattr(message, "reply_to_message_id", None)
        if message.chat.id != user.id or not reply:
            return False
        ctx = self.ctx
        sid = f"target:{user.id}:{reply}"
        sub_id = ctx.sessions.get(sid)
        if sub_id is None:
            return False
        if not user.settings.advanced or not targets_enabled(ctx, user):
            return True
        text = (message.text or "").strip()
        sub = await ctx.db.sub_get(user.id, sub_id)
        if sub is None:
            ctx.sessions.drop(sid)
            await ctx.send(user.id, _("You're no longer following that feed."), reply_to=message.id)
            return True
        chat = None
        if re.fullmatch(r"@[A-Za-z0-9_]{3,32}|-\d{1,16}", text):
            ref = int(text) if text.startswith("-") else text
            chat = await allowed_chat(ctx, user, ref, sub["kind"])
        if access_lost(ctx, user):
            return True
        if chat is None or not await ctx.db.sub_set_target(user.id, sub_id, chat.id):
            await ctx.send(
                user.id, _("I can't send files there. Check the chat and our permissions."), reply_to=message.id
            )
            return True
        ctx.sessions.drop(sid)
        await ctx.send(user.id, _("🔔 I'll send new uploads to your chosen chat."), reply_to=message.id)
        return True

    async def list_text(self, user: "UserCtx") -> tuple[str, Any]:
        from . import keyboards as kb

        subs = await self.ctx.db.sub_list(user.id)
        limit = 0 if user.plan.is_admin else self.ctx.cfg.subs_max_per_user
        targets = bool(getattr(user.settings, "advanced", False)) and targets_enabled(self.ctx, user)
        return texts.subs_list(subs, limit, targets=targets), kb.subs_kb(subs, targets=targets)
