"""Build the Kurigram Client, the shared Ctx and register every handler."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from pyrogram import Client, enums
from pyrogram.types import BotCommand, BotCommandScopeChat

from ..downloader import Choice
from .access_gate import register_access_gate
from .ctx import Ctx
from .doctor import register_doctor
from .fastclient import FastClient
from .handlers_admin import register_admin_handlers
from .handlers_download import DownloadFlow, register_download_handlers
from .handlers_user import register_user_handlers
from .health import Health
from .i18n import _, use_lang
from .pipeline import Req, access_lost
from .subscriptions import Subscriptions

if TYPE_CHECKING:  # pragma: no cover
    from ..config import Settings
    from ..cookies import CookieManager
    from ..db import Database
    from ..downloader import Downloader

log = logging.getLogger(__name__)


def user_commands():
    return [
        BotCommand("start", _("Start / welcome")),
        BotCommand("tools", _("🧰 Tools")),
        BotCommand("convert", _("🔄 Convert")),
        BotCommand("song", _("🎵 Find a song")),
        BotCommand("transcribe", _("📜 Transcript")),
        BotCommand("translate", _("🌐 Translate")),
        BotCommand("settings", _("⚙️ Settings")),
        BotCommand("status", _("👤 Account")),
        BotCommand("cut", _("✂️ Clip")),
        BotCommand("history", _("🕘 History")),
        BotCommand("following", _("🔔 Following")),
        BotCommand("waiting", _("Pending live streams")),
        BotCommand("cancel", _("✖ Cancel")),
        BotCommand("help", _("❓ Help")),
    ]


def owner_commands():
    """The owner's own menu: the normal commands plus the owner-only ones (shown only in the owner's chat)."""
    return user_commands() + [
        BotCommand("grant", "Give someone access: /grant <user_id> [days]"),
        BotCommand("revoke", "Take access away: /revoke <user_id>"),
        BotCommand("users", "Who has access"),
        BotCommand("cookies", "Cookie status (send a file with caption /cookies to add)"),
        BotCommand("admin", "Bot status"),
        BotCommand("health", "Site failures, cookies, disk"),
        BotCommand("doctor", _("Check the local setup")),
        BotCommand("update", _("Check and install downloader updates")),
        BotCommand("backup", "Send a database backup now"),
        BotCommand("logs", "Last 100 log lines"),
        BotCommand("uncache", "Forget a cached link: /uncache <url>"),
    ]


async def configure_navigation(client, cfg):
    from pyrogram import raw

    # Clear/default commands plus the translated languages this bot offers.
    for lang in ("", *cfg.languages):
        try:
            with use_lang(lang or "en"):
                await client.set_bot_commands(user_commands(), language_code=lang)
                description = _(
                    "Send a link, file, voice note or song name. Open Tools to convert, identify, transcribe or translate."
                )
                short = _("Downloads, music and a small toolbox.")
                await client.invoke(raw.functions.bots.SetBotInfo(lang_code=lang, description=description, about=short))
        except Exception:
            log.warning("Could not configure Telegram navigation for %s", lang or "default")
    try:
        await client.invoke(
            raw.functions.bots.SetBotMenuButton(
                user_id=await client.resolve_peer("me"), button=raw.types.BotMenuButtonCommands()
            )
        )
    except Exception:
        log.warning("Could not configure Telegram Menu button")
    try:
        await client.set_bot_commands(owner_commands(), scope=BotCommandScopeChat(cfg.owner_id))
        for lang in cfg.languages:
            with use_lang(lang):
                await client.set_bot_commands(
                    owner_commands(), scope=BotCommandScopeChat(cfg.owner_id), language_code=lang
                )
    except Exception:
        log.warning("Could not set the owner's command menu (send /start to the bot once, then restart it)")


class TgApp:
    def __init__(self, client: Client, ctx: Ctx, flow: DownloadFlow) -> None:
        self.client, self.ctx, self.flow = client, ctx, flow

    async def start(self) -> None:
        await self.client.start()
        me = self.client.me
        log.info("Telegram client started as @%s", getattr(me, "username", "?"))
        await configure_navigation(self.client, self.ctx.cfg)
        ctx = self.ctx
        if ctx.cfg.subs_enabled:
            ctx.spawn(ctx.subs.loop(), "subscriptions")
        if getattr(ctx.cfg, "quiet_hours", None):
            ctx.spawn(self.flow.scheduled.loop(), "scheduled-downloads")
        ctx.spawn(ctx.health.loop(), "health")
        ctx.spawn(ctx.health.restart_watch(), "restart-watch")
        ctx.spawn(self.resume_then_live(), "resume-live-waits")
        if ctx.cfg.backup_hours > 0:
            ctx.spawn(ctx.health.backup_loop(), "backup")

    async def resume_then_live(self):
        # Drain the old restart queue before live polling can add new requests to it.
        await self.resume_pending()
        await self.flow.live.loop()

    async def resume_pending(self) -> None:
        """Start again the downloads that the last restart refused or cut off (saved for up to 15 minutes)."""
        ctx = self.ctx
        await asyncio.sleep(3)
        last = 0
        while True:
            try:
                rows = await ctx.db.pending_peek(last)
            except Exception:  # noqa: BLE001
                log.warning("could not read the saved requests", exc_info=True)
                return
            if not rows:
                return
            for row in rows:
                last = max(last, int(row["id"]))
                await self._resume_one(row)

    async def _resume_one(self, row: dict) -> None:
        ctx = self.ctx
        try:
            user = await ctx.user_by_id(int(row["user_id"]))
            if user is None or access_lost(ctx, user):
                await ctx.db.pending_remove(row["id"])  # no longer allowed: drop it
                return
            req = Req(
                user,
                int(row["chat_id"]),
                row["url"],
                Choice.parse(row["choice"]),
                row.get("reply_to"),
                None,
                row.get("extra"),
                row.get("meta"),
            )
            try:
                with use_lang(user.lang):
                    await ctx.send(req.chat_id, _("▶️ I'm back. Starting your download again."), None, req.reply_to)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  the notice is optional; the download is not
                log.info("could not send the resume notice", exc_info=True)

            async def run_then_forget() -> None:
                # the saved row stays until the pipeline has handled it, so another crash before that loses nothing
                for _wait in range(120):  # their other downloads first: a "busy" refusal would lose this one
                    if ctx.draining or ctx.user_jobs.count(user.id) < max(1, user.plan.max_jobs):
                        break
                    await asyncio.sleep(5)
                else:
                    log.info("a resumed request is still waiting for a free slot; kept for the next start")
                    return
                ok = await self.flow.pipe.request(req)
                if not ok and ctx.draining and not req.resaved:
                    return  # refused by a restart, and saving it again failed: keep the original row
                # Delivered: forget it, even during a restart (keeping it would send it twice).
                # Refused during a restart: it was saved again as a new row, so this one goes.
                # Any other refusal (no access, quota, error) has already been told to the person.
                await ctx.db.pending_remove(row["id"])
                if not ok:
                    log.info("a resumed request was not delivered")

            ctx.spawn(run_then_forget(), "resume-request")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.warning("could not resume a saved request", exc_info=True)
        await asyncio.sleep(1)

    async def stop(self) -> None:
        for task in list(self.ctx.tasks):
            task.cancel()
        if self.ctx.tasks:
            await asyncio.gather(*self.ctx.tasks, return_exceptions=True)
        try:
            await self.client.stop()
        except Exception:  # noqa: BLE001
            log.debug("client stop failed", exc_info=True)


def register_self_guard(client: Client) -> None:
    """Drop the bot's own outgoing messages before any other handler sees them.

    If anything else sends messages as this bot (for example a script using the HTTPS Bot API with the same token),
    Telegram echoes them to this session as outgoing private messages. Without this guard the bot would answer its
    own text.
    """
    from pyrogram import filters
    from pyrogram.types import Message

    @client.on_message(filters.private & filters.outgoing, group=-100)
    async def _drop_own_messages(_client: Client, m: Message) -> None:
        m.stop_propagation()


def build_app(cfg: "Settings", db: "Database", downloader: "Downloader", cookies: "CookieManager") -> TgApp:
    client = FastClient(
        "bot",
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        bot_token=cfg.bot_token,
        workdir=str(cfg.data_dir),
        workers=32,
        max_concurrent_transmissions=4,
        parse_mode=enums.ParseMode.HTML,
        upload_connections=cfg.upload_connections,
    )
    ctx = Ctx(cfg, db, downloader, cookies, client=client)
    flow = DownloadFlow(ctx)
    ctx.subs = Subscriptions(ctx, flow.pipe)
    ctx.health = Health(ctx)
    from .wait_sticker import WaitSticker

    ctx.wait_sticker = WaitSticker(client, ctx.cfg.wait_sticker_pack) if ctx.cfg.wait_sticker_pack else None
    register_self_guard(client)
    register_admin_handlers(client, ctx)
    register_doctor(client, ctx)
    register_access_gate(client, ctx)  # not the owner and not granted -> "private bot" card, nothing else
    from .join_and_groups import register_join_and_groups

    register_join_and_groups(client, ctx, flow)  # optional JOIN_CHANNEL, ALLOWED_GROUPS
    register_user_handlers(client, ctx, flow)
    register_download_handlers(client, ctx, flow)
    flow.live.register(client)
    from .navigation import register_navigation
    from .translations import register_translations

    register_navigation(client, ctx, flow)
    register_translations(client, ctx, flow)
    return TgApp(client, ctx, flow)
