"""Shared application context for all handlers (no global mutable state elsewhere)."""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, TypeVar

from pyrogram import errors as tg_errors
from pyrogram.types import LinkPreviewOptions, ReplyParameters

from ..errors import UserFacingError
from . import keyboards as kb
from . import texts
from .i18n import _, pick_lang, set_lang, use_lang
from .jobs import PRIORITY_GRANTED, PRIORITY_NONE, PRIORITY_OWNER, Inflight, Job, Scheduler, SessionStore, UserJobs
from .site_defaults import load_defaults
from .util import BLOCKED_ERRORS, with_flood_retry

if TYPE_CHECKING:  # pragma: no cover
    from pyrogram import Client

    from ..config import Settings
    from ..cookies import CookieManager
    from ..db import Database
    from ..downloader import Downloader

log = logging.getLogger(__name__)

T = TypeVar("T")
UNLIMITED_HEIGHT = 99999
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


# --------------------------------------------------------------------------- plan & settings


def access_lost(ctx: Any, user: Any) -> bool:
    """True when this person may no longer use the bot: never had access, /revoke'd since start, or the grant ran out.
    Checked again after every wait (quota lock, queue) so queued work for a revoked person never runs."""
    plan = user.plan
    if user.id in getattr(getattr(ctx, "cfg", None), "admin_ids", ()):
        return False
    if not plan.has_access or user.id in getattr(ctx, "revoked", ()):
        return True
    return getattr(plan, "name", "") == "granted" and (getattr(plan, "until", 0) or 0) <= time.time()


@dataclass(frozen=True)
class Plan:
    name: str  # "owner" | "granted" | "none"
    is_admin: bool  # True for the owner
    until: int  # granted users: access ends at this unix time (0 = no access)
    max_height: int  # UNLIMITED_HEIGHT when uncapped
    max_bytes: int
    daily_limit: int  # 0 = unlimited
    playlists: bool
    extra_args: bool
    priority: int
    max_jobs: int
    has_access: bool = True  # False for everyone the owner hasn't /grant-ed
    allow_any_filetype: bool = False  # True for the owner: the file-type whitelist is lifted


def build_plan(cfg: "Settings", user_id: int, access_until: int, now: float | None = None) -> Plan:
    """The owner can do everything; people the owner granted get the same features; nobody else gets anything."""
    now = time.time() if now is None else now
    max_bytes = cfg.max_filesize_mb * 1024 * 1024
    if user_id in cfg.admin_ids:
        return Plan(
            "owner",
            True,
            access_until,
            UNLIMITED_HEIGHT,
            max_bytes,
            0,
            True,
            True,
            PRIORITY_OWNER,
            max(cfg.max_jobs_per_user, 3),
            has_access=True,
            allow_any_filetype=True,
        )
    if access_until > now:
        return Plan(
            "granted",
            False,
            access_until,
            UNLIMITED_HEIGHT,
            max_bytes,
            cfg.daily_limit,
            True,
            True,
            PRIORITY_GRANTED,
            cfg.max_jobs_per_user,
            has_access=True,
        )
    return Plan(
        "none", False, access_until, UNLIMITED_HEIGHT, max_bytes, 0, False, False, PRIORITY_NONE, 1, has_access=False
    )


@dataclass
class UserSettings:
    mode: str = "quick"  # quick | ask
    quality: int = 1080  # 0 = best
    audio: str = "m4a"
    doc: bool = False
    sb: bool = False
    subs: bool = False
    keyboard: bool = True
    translate_to: str = ""
    lang: str = ""  # "" = follow the Telegram app language
    advanced: bool = False  # show the extra options (codec, audio language, formats list...)
    codec: str = ""  # "" (best for Telegram, H.264) | av1 | vp9
    audio_lang: str = ""  # preferred dubbed audio language, "" = the original
    sub_langs: str = ""  # subtitle languages, "" = English + the original

    site_defaults: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict | None) -> "UserSettings":
        d = data or {}
        s = cls()
        if d.get("mode") in ("quick", "ask"):
            s.mode = d["mode"]
        if d.get("quality") in kb.QUALITY_STEPS:
            s.quality = int(d["quality"])
        if d.get("audio") in kb.AUDIO_FORMATS:
            s.audio = d["audio"]
        s.doc, s.sb, s.subs = bool(d.get("doc")), bool(d.get("sb")), bool(d.get("subs"))
        if isinstance(d.get("lang"), str) and len(d["lang"]) <= 5:
            s.lang = d["lang"]
        s.keyboard = bool(d.get("keyboard", True))
        s.translate_to = d.get("translate_to", "") if isinstance(d.get("translate_to", ""), str) else ""
        s.advanced = bool(d.get("advanced"))
        s.codec = d.get("codec") if d.get("codec") in kb.CODECS else ""
        s.audio_lang = d.get("audio_lang") if d.get("audio_lang") in kb.AUDIO_LANGS else ""
        s.sub_langs = d.get("sub_langs") if d.get("sub_langs") in kb.SUB_LANGS else ""
        s.site_defaults = load_defaults(d.get("site_defaults"))
        return s

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "quality": self.quality,
            "audio": self.audio,
            "doc": self.doc,
            "sb": self.sb,
            "subs": self.subs,
            "lang": self.lang,
            "keyboard": self.keyboard,
            "translate_to": self.translate_to,
            "advanced": self.advanced,
            "codec": self.codec,
            "audio_lang": self.audio_lang,
            "sub_langs": self.sub_langs,
            "site_defaults": self.site_defaults.copy(),
        }

    def effective_quality(self, plan: Plan) -> int:
        """Quality shown to / used for this user: capped by plan; 0 (best) only if uncapped."""
        if plan.max_height >= UNLIMITED_HEIGHT:
            return self.quality
        return min(self.quality or plan.max_height, plan.max_height)


@dataclass
class UserCtx:
    id: int
    first_name: str | None
    username: str | None
    row: dict
    plan: Plan
    settings: UserSettings
    lang: str = "en"  # resolved language for this user on this bot


# --------------------------------------------------------------------------- flood guard


class FloodGuard:
    def __init__(self, limit: int = 10, window: float = 10.0) -> None:
        self.limit, self.window = limit, window
        self._hits: dict[int, deque[float]] = {}

    def allow(self, user_id: int, now: float | None = None, *, limit: int | None = None) -> bool:
        now = time.monotonic() if now is None else now
        cap = self.limit if limit is None else limit
        q = self._hits.setdefault(user_id, deque())
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= cap:
            return False
        q.append(now)
        if len(self._hits) > 5000:
            for uid in [u for u, d in self._hits.items() if not d or now - d[-1] > self.window]:
                del self._hits[uid]
        return True


# --------------------------------------------------------------------------- error reporting


class ErrorReporter:
    """Log unexpected exceptions (they show up in /logs). Nothing is posted to any chat."""

    def __init__(self, ctx: "Ctx") -> None:
        self._ctx = ctx
        self._last: dict[str, float] = {}

    @staticmethod
    def signature(exc: BaseException) -> str:
        frames = traceback.extract_tb(exc.__traceback__)
        where = (
            f"{frames[-1].filename.rsplit('/', 1)[-1].rsplit(chr(92), 1)[-1]}:{frames[-1].lineno}" if frames else "?"
        )
        return f"{type(exc).__name__}@{where}"

    async def report(self, exc: BaseException, where: str = "") -> None:
        log.error("unexpected error in %s (%s)", where or "handler", self.signature(exc), exc_info=exc)


# --------------------------------------------------------------------------- context


class Ctx:
    def __init__(
        self,
        cfg: "Settings",
        db: "Database",
        downloader: "Downloader",
        cookies: "CookieManager",
        *,
        client: "Client | None" = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.downloader = downloader
        self.cookies = cookies
        self.client = client
        self.scheduler = Scheduler(cfg.max_concurrent_jobs)
        self.inflight = Inflight()
        self.sessions = SessionStore()
        self._tags: dict[tuple[int, str], tuple[float, list[str]]] = {}  # (user, url) -> #tags, 30 min
        self.user_jobs = UserJobs()
        self.flood = FloodGuard(limit=cfg.flood_ungranted, window=cfg.flood_window)
        self.errors = ErrorReporter(self)
        self.started_at = time.time()
        self.tasks: set[asyncio.Task[Any]] = set()
        self.restart_requested = asyncio.Event()
        self.draining = False
        self.drain_finished = False
        self._activities = 0
        self._workers: set[asyncio.Task[Any]] = set()
        self.working_dirs: set[Path] = set()
        self.subs: Any = None  # Subscriptions, set by app.build_app
        self.health: Any = None  # Health, set by app.build_app
        self._user_rows: dict[int, tuple[float, dict]] = {}
        self.revoked: set[int] = set()  # /revoke'd since start: queued work for them is refused
        self._cut_wait: dict[int, tuple[str, str, int, float]] = {}  # uid -> (url, kind, msg id, expiry monotonic)

    # ---- "Clip" button: the user's next message with a time range cuts this link -------------
    def set_tags(self, user_id: int, url: str, tags: list[str]) -> None:
        now = time.monotonic()
        self._tags = {k: v for k, v in self._tags.items() if now - v[0] < 1800}
        if tags:
            self._tags[(user_id, url)] = (now, list(tags))
        else:  # the same link sent again without #tags: its old tags no longer apply
            self._tags.pop((user_id, url), None)

    def tags_for(self, user_id: int, url: str) -> list[str]:
        hit = self._tags.get((user_id, url))
        return hit[1] if hit and time.monotonic() - hit[0] < 1800 else []

    def set_cut_wait(
        self, user_id: int, url: str, kind: str, msg_id: int, ttl: float = 600.0
    ) -> tuple[str, str, int, float]:
        item = self._cut_wait[user_id] = (url, kind, msg_id, time.monotonic() + ttl)
        if len(self._cut_wait) > 5000:
            now = time.monotonic()
            self._cut_wait = {u: v for u, v in self._cut_wait.items() if v[3] > now}
        return item

    def bind_cut_prompt(self, user_id: int, pending: tuple[str, str, int, float], msg_id: int | None) -> None:
        if self._cut_wait.get(user_id) is pending:
            if msg_id is None:
                self.clear_cut_wait(user_id)
            else:
                self._cut_wait[user_id] = (pending[0], pending[1], msg_id, pending[3])

    def get_cut_wait(self, user_id: int) -> tuple[str, str, int] | None:
        item = self._cut_wait.get(user_id)
        if item is None:
            return None
        if time.monotonic() > item[3]:
            self._cut_wait.pop(user_id, None)
            return None
        return (item[0], item[1], item[2]) if item[2] else None

    def clear_cut_wait(self, user_id: int) -> None:
        self._cut_wait.pop(user_id, None)

    # ---- restarts --------------------------------------------------------------------------
    @asynccontextmanager
    async def track_activity(self):
        self._activities += 1
        try:
            yield
        finally:
            self._activities -= 1

    def active_work(self) -> int:
        return self.user_jobs.count() + len(self.inflight) + self._activities + len(self._workers)

    def check_extraction_allowed(self) -> None:
        if self.draining:
            raise UserFacingError("restarting")

    async def run_extraction(self, start: Callable[[], Coroutine[Any, Any, T]], timeout: float) -> T:
        async def extract() -> T:
            self.check_extraction_allowed()
            return await start()

        self.check_extraction_allowed()
        return await self.wait_for_worker(extract(), timeout)

    async def wait_for_worker(
        self,
        work: Coroutine[Any, Any, T],
        timeout: float,
        *,
        abandon: Callable[[], None] | None = None,
        cleanup: Callable[[], None] | None = None,
    ) -> T:
        # A thread can keep running after its caller stops waiting. Retain the actual task until
        # the worker returns. An abandoned directory belongs to that task until it finishes.
        task = asyncio.create_task(work)
        self._workers.add(task)

        def finished(done: asyncio.Task) -> None:
            self._workers.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            if abandon is not None:
                abandon()
            if cleanup is not None:
                task.add_done_callback(lambda done: None if done.cancelled() else cleanup())
            raise

    async def save_pending(self, req: Any) -> bool:
        """Remember a request that a restart refused or cut off, so the bot starts it again once it is back."""
        if getattr(req, "quiet", False) or getattr(req, "quiet_deadline", 0) or self.db is None:
            return False
        try:
            await self.db.pending_add(
                req.user.id, req.chat_id, req.url, req.choice.token(), req.reply_to, req.extra_opts, req.meta
            )
            if hasattr(req, "resaved"):
                req.resaved = True
            return True
        except Exception:  # noqa: BLE001
            log.debug("could not save the request for after the restart", exc_info=True)
            return False

    async def drain(self, max_wait: float | None = None) -> int:
        """A restart is coming: stop starting new downloads and wait (up to `max_wait` seconds) for the running
        ones. Cached files are still served meanwhile. Whoever is still mid-download at the end is told to send
        the link again. Returns how many jobs were cut off."""
        self.draining = True
        wait = float(self.cfg.restart_wait_seconds if max_wait is None else max_wait)
        deadline = time.monotonic() + wait
        if self.active_work():
            log.info("restart requested: waiting up to %.0fs for active work", wait)
        while self.active_work() and time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        self.drain_finished = True
        left = self.user_jobs.all()

        async def notify(job: Job) -> None:
            try:
                saved = job.resume is not None and await self.save_pending(job.resume)
                with use_lang(job.lang):
                    await asyncio.wait_for(
                        self.send(job.chat_id, texts.error_text("interrupted_resume" if saved else "interrupted")), 10
                    )
            except Exception:  # noqa: BLE001
                log.debug("could not tell someone about the interrupted job", exc_info=True)

        for job in left:
            job.request_cancel()
        await asyncio.gather(*(notify(job) for job in left if not job.quiet))
        if left:
            log.warning("restart: %d job(s) still running after %.0fs were cut off", len(left), wait)
        return len(left)

    # ---- misc ------------------------------------------------------------------------------
    @property
    def bot_username(self) -> str:
        me = getattr(self.client, "me", None)
        return getattr(me, "username", None) or ""

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.cfg.admin_ids

    def spawn(self, coro: Coroutine[Any, Any, Any], where: str = "task") -> "asyncio.Task[Any]":
        """Run a handler's long work in the background, keeping a reference and reporting crashes."""
        task = asyncio.create_task(self._guard(coro, where))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def _guard(self, coro: Coroutine[Any, Any, Any], where: str) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except BLOCKED_ERRORS:
            log.debug("user unreachable in %s", where)
        except Exception as exc:  # noqa: BLE001
            await self.errors.report(exc, where)

    # ---- users -----------------------------------------------------------------------------
    async def load_user(self, tg_user: Any) -> UserCtx:
        """Return the user's context. Upserts names; rows are cached for 20 s."""
        uid = int(tg_user.id)
        username = getattr(tg_user, "username", None)
        first = getattr(tg_user, "first_name", None)
        hit = self._user_rows.get(uid)
        row: dict | None = hit[1] if hit and time.monotonic() - hit[0] < 20 else None
        if row is None:
            row = await self.db.get_user(uid)
            if row is None and uid not in self.cfg.admin_ids:
                row = {}  # never granted: don't store a stranger's name (the access gate refuses them)
            elif row is None or row.get("username") != username or row.get("first_name") != first:
                await self.db.upsert_user(uid, username, first)
                row = await self.db.get_user(uid)
            self._user_rows[uid] = (time.monotonic(), row or {})
            if len(self._user_rows) > 10000:
                self._user_rows.clear()
        row = row or {}
        plan = build_plan(self.cfg, uid, int(row.get("access_until") or 0))
        settings = UserSettings.from_dict(row.get("settings"))
        lang = pick_lang(settings.lang, getattr(tg_user, "language_code", None), self.cfg.languages)
        return UserCtx(uid, first, username, row, plan, settings, lang)

    def invalidate_user(self, user_id: int) -> None:
        self._user_rows.pop(user_id, None)

    async def save_settings(self, user: UserCtx) -> None:
        await self.db.set_settings(user.id, user.settings.to_dict())
        self.invalidate_user(user.id)

    async def usage_today(self, user: UserCtx) -> int:
        return await self.db.get_usage_today(user.id)

    # ---- telegram wrappers -----------------------------------------------------------------
    def _client(self) -> "Client":
        if self.client is None:
            raise RuntimeError("client not ready")
        return self.client

    async def send(self, chat_id: int, text: str, markup: Any = None, reply_to: int | None = None) -> Any:
        """send_message with HTML, no link preview, flood retry; drops the reply if the target vanished."""
        client = self._client()

        async def go(reply: int | None) -> Any:
            return await with_flood_retry(
                lambda: client.send_message(
                    chat_id,
                    text,
                    reply_markup=markup,
                    link_preview_options=_NO_PREVIEW,
                    reply_parameters=ReplyParameters(message_id=reply) if reply else None,
                )
            )

        try:
            return await go(reply_to)
        except tg_errors.MessageIdInvalid:
            return await go(None) if reply_to else None
        except BLOCKED_ERRORS:
            return None

    async def edit(self, chat_id: int, msg_id: int, text: str, markup: Any = None) -> bool:
        client = self._client()
        try:
            await with_flood_retry(
                lambda: client.edit_message_text(
                    chat_id, msg_id, text, reply_markup=markup, link_preview_options=_NO_PREVIEW
                )
            )
            return True
        except tg_errors.MessageNotModified:
            return True
        except (tg_errors.MessageIdInvalid, *BLOCKED_ERRORS):
            return False
        except tg_errors.RPCError:
            log.debug("edit failed", exc_info=True)
            return False

    async def delete(self, chat_id: int, msg_id: int | None) -> None:
        if not msg_id:
            return
        try:
            await self._client().delete_messages(chat_id, msg_id)
        except Exception:  # noqa: BLE001
            log.debug("delete failed", exc_info=True)

    async def send_error(
        self,
        chat_id: int,
        code: str,
        *,
        reply_to: int | None = None,
        edit_msg_id: int | None = None,
        text: str | None = None,
        markup: Any = None,
    ) -> None:
        """Show a friendly error (with the given buttons, if any), editing a status message if given.

        Blocks that the owner's own cookies usually fix ("sign in", rate limits...) get a cookie tip underneath."""
        body = text or texts.error_text(code)
        if text is None and code in texts.COOKIE_CODES:
            body += "\n\n" + texts.cookie_hint(chat_id in self.cfg.admin_ids)
        if edit_msg_id and await self.edit(chat_id, edit_msg_id, body, markup):
            return
        await self.send(chat_id, body, markup, reply_to)

    def error_code(self, exc: BaseException, where: str = "") -> str:
        """Map any exception to a user-facing code; unexpected ones are logged + alerted, never shown."""
        if isinstance(exc, UserFacingError):
            if exc.code == "generic" or exc.code not in texts.ERRORS:
                log.warning("generic user error (%s): %s", where, getattr(exc, "detail", ""))
            return exc.code if exc.code in texts.ERRORS else "generic"
        if isinstance(exc, asyncio.TimeoutError):
            log.warning("timeout in %s", where)
            return "timeout"
        self.spawn(self.errors.report(exc, where), "error-report")
        return "generic"

    async def gate(self, tg_user: Any, query: Any = None) -> UserCtx | None:
        """Common entry check: user row, then a plan-aware flood limit. None => ignore update.

        The owner and granted users get cfg.flood_granted; everyone else the stricter cfg.flood_ungranted.
        The user row is cached ~20 s, so a flooder's repeat messages stay cheap. Also sets the language for
        everything this update does. Pass the CallbackQuery as `query` so a rate-limited button tap gets a
        visible "slow down" toast instead of a spinner that silently does nothing.
        """
        if tg_user is None:
            return None
        user = await self.load_user(tg_user)
        set_lang(user.lang)
        limit = self.cfg.flood_granted if user.plan.has_access else self.cfg.flood_ungranted
        if not self.flood.allow(user.id, limit=limit):
            if query is not None:
                try:
                    await query.answer(_("⏳ Too fast. Wait a few seconds, then tap again."))
                except Exception:  # noqa: BLE001
                    log.debug("flood toast failed", exc_info=True)
            return None
        return user

    async def user_by_id(self, user_id: int) -> UserCtx | None:
        """A UserCtx for background work (subscriptions, resumed downloads) built from the stored row."""
        row = await self.db.get_user(user_id) or {}

        class _U:  # minimal stand-in for a Telegram user object
            id = user_id
            username = row.get("username")
            first_name = row.get("first_name")
            language_code = None

        return await self.load_user(_U())

    def admin_targets(self) -> list[int]:
        """Where owner alerts go: the owner's private chat."""
        return sorted(self.cfg.admin_ids)
