"""Concurrency primitives: priority Scheduler, Inflight dedupe, ProgressReporter, UserJobs, SessionStore."""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TypeVar

from pyrogram import errors as tg_errors

from . import texts
from .util import BLOCKED_ERRORS, flood_seconds

log = logging.getLogger(__name__)

T = TypeVar("T")

PRIORITY_OWNER = 0
PRIORITY_GRANTED = 1
PRIORITY_NONE = 2


# --------------------------------------------------------------------------- Scheduler

class Ticket:
    """A place in the Scheduler queue. Use as `async with scheduler.slot(prio) as ticket:`."""

    def __init__(self, sched: "Scheduler", priority: int, seq: int) -> None:
        self._sched = sched
        self.priority = priority
        self.seq = seq
        self.acquired = False
        self.cancelled = False
        self._fut: asyncio.Future[None] | None = None

    @property
    def position(self) -> int:
        """0 when running (or not queued), else 1-based place in the waiting line."""
        return self._sched.position_of(self)

    async def __aenter__(self) -> "Ticket":
        await self._sched.acquire(self)
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._sched.release(self)


class Scheduler:
    """`slots` global download slots; lower priority number goes first, FIFO within a priority."""

    def __init__(self, slots: int) -> None:
        self.slots = max(1, slots)
        self._free = self.slots
        self._heap: list[tuple[int, int, Ticket]] = []
        self._seq = itertools.count()

    @property
    def running(self) -> int:
        return self.slots - self._free

    @property
    def waiting(self) -> int:
        return sum(1 for _, _, t in self._heap if not t.cancelled)

    def slot(self, priority: int) -> Ticket:
        return Ticket(self, priority, next(self._seq))

    def queue_position(self, ticket: Ticket) -> int:
        return self.position_of(ticket)

    def position_of(self, ticket: Ticket) -> int:
        if ticket.acquired or ticket.cancelled or ticket._fut is None:
            return 0
        key = (ticket.priority, ticket.seq)
        return 1 + sum(1 for p, s, t in self._heap if not t.cancelled and (p, s) < key)

    async def acquire(self, ticket: Ticket) -> None:
        if self._free > 0 and not self._heap:
            self._free -= 1
            ticket.acquired = True
            return
        ticket._fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (ticket.priority, ticket.seq, ticket))
        self._dispatch()
        try:
            await ticket._fut
        except asyncio.CancelledError:
            if ticket.acquired:
                self.release(ticket)
            else:
                ticket.cancelled = True
            raise

    def release(self, ticket: Ticket) -> None:
        if ticket.acquired:
            ticket.acquired = False
            self._free += 1
            self._dispatch()

    def _dispatch(self) -> None:
        while self._free > 0 and self._heap:
            _, _, ticket = heapq.heappop(self._heap)
            if ticket.cancelled:
                continue
            fut = ticket._fut
            if fut is None or fut.done():
                continue
            self._free -= 1
            ticket.acquired = True
            fut.set_result(None)


# --------------------------------------------------------------------------- Inflight

class Inflight:
    """Dedupe identical work: concurrent callers with the same key share one execution."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Future[Any]] = {}

    def is_running(self, key: str) -> bool:
        return key in self._tasks

    def __len__(self) -> int:
        return len(self._tasks)

    async def run(self, key: str, coro_factory: Callable[[], Awaitable[T]], *,
                  on_join: Callable[[], Awaitable[None]] | None = None) -> T:
        fut = self._tasks.get(key)
        if fut is None:
            fut = asyncio.ensure_future(coro_factory())
            self._tasks[key] = fut
            fut.add_done_callback(lambda f, k=key: self._finished(k, f))
        elif on_join is not None:
            await on_join()
        # shield: a cancelled caller (e.g. a follower pressing Cancel) must not kill the shared work
        return await asyncio.shield(fut)

    def _finished(self, key: str, fut: asyncio.Future[Any]) -> None:
        if self._tasks.get(key) is fut:
            del self._tasks[key]
        if not fut.cancelled():
            fut.exception()  # mark retrieved, followers re-raise it themselves


# --------------------------------------------------------------------------- UserJobs

@dataclass
class Job:
    id: str
    user_id: int
    chat_id: int
    cancel: threading.Event = field(default_factory=threading.Event)
    created: float = field(default_factory=time.monotonic)
    on_cancel: Callable[[], None] | None = None
    lang: str = "en"          # the user's language, for messages sent outside their update (restart notice)
    quiet: bool = False       # background delivery (subscriptions): never message the user about it
    resume: Any = None        # the Req that started this job: saved for a restart to run again

    def request_cancel(self) -> None:
        self.cancel.set()
        if self.on_cancel is not None:
            try:
                self.on_cancel()
            except Exception:  # noqa: BLE001
                log.debug("on_cancel failed", exc_info=True)


class UserJobs:
    """Registry of running jobs, with a per-user concurrency limit."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}

    def start(self, user_id: int, chat_id: int, limit: int) -> Job | None:
        if limit > 0 and self.count(user_id) >= limit:
            return None
        job = Job(id=secrets.token_hex(3), user_id=user_id, chat_id=chat_id)
        self._jobs[job.id] = job
        return job

    def finish(self, job: Job) -> None:
        self._jobs.pop(job.id, None)

    def count(self, user_id: int | None = None) -> int:
        if user_id is None:
            return len(self._jobs)
        return sum(1 for j in self._jobs.values() if j.user_id == user_id)

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def cancel(self, job_id: str, user_id: int | None = None) -> bool:
        job = self._jobs.get(job_id)
        if job is None or (user_id is not None and job.user_id != user_id):
            return False
        job.request_cancel()
        return True

    def cancel_user(self, user_id: int) -> int:
        jobs = [j for j in self._jobs.values() if j.user_id == user_id]
        for job in jobs:
            job.request_cancel()
        return len(jobs)


# --------------------------------------------------------------------------- sessions

class SessionStore:
    """Short-lived in-memory objects referenced from callback_data by a short id."""

    def __init__(self, ttl: float = 3600.0, max_items: int = 5000) -> None:
        self.ttl = ttl
        self.max_items = max_items
        self._items: dict[str, tuple[float, Any]] = {}

    def put(self, obj: Any, sid: str | None = None) -> str:
        """Store `obj`; returns its id. `sid` re-registers an existing id (reviving buttons after a restart)."""
        self._purge()
        sid = sid or secrets.token_urlsafe(6)
        self._items[sid] = (time.monotonic(), obj)
        return sid

    def get(self, sid: str) -> Any | None:
        item = self._items.get(sid)
        if item is None:
            return None
        if time.monotonic() - item[0] > self.ttl:
            del self._items[sid]
            return None
        return item[1]

    def drop(self, sid: str) -> None:
        self._items.pop(sid, None)

    def __len__(self) -> int:
        return len(self._items)

    def _purge(self) -> None:
        now = time.monotonic()
        if len(self._items) >= self.max_items:
            for sid in [s for s, (t, _) in self._items.items() if now - t > self.ttl]:
                del self._items[sid]
            while len(self._items) >= self.max_items:  # still full: drop oldest
                del self._items[next(iter(self._items))]


# --------------------------------------------------------------------------- ProgressReporter

class ProgressReporter:
    """Periodically edits a status message from a ProgressState.

    `edit(text)` performs the actual Telegram edit and may raise pyrogram errors; MessageNotModified is
    ignored, FloodWait backs off, a dead message (deleted/blocked) stops the reporter.
    """

    def __init__(
        self,
        edit: Callable[[str], Awaitable[Any]],
        state: Any,
        *,
        header: str = "",
        ticket: Ticket | None = None,
        min_interval: float = 3.0,
        tick: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._edit = edit
        self.state = state
        self.header = header
        self.ticket = ticket
        self.min_interval = min_interval
        self.tick = tick
        self._clock = clock
        self._last_text = ""
        self._next_edit = clock() + min_interval
        self._dead = False
        self._task: asyncio.Task[None] | None = None

    def render(self) -> str:
        pos = self.ticket.position if self.ticket is not None else 0
        return texts.render_status(self.state, self.header, pos)

    def mark_sent(self, text: str | None = None) -> None:
        self._last_text = text if text is not None else self.render()
        self._next_edit = self._clock() + self.min_interval

    async def refresh(self, force: bool = False) -> bool:
        """Edit now if the text changed and the throttle allows it. Returns True if an edit was made."""
        if self._dead:
            return False
        text = self.render()
        if text == self._last_text:
            return False
        now = self._clock()
        if not force and now < self._next_edit:
            return False
        try:
            await self._edit(text)
        except tg_errors.MessageNotModified:
            pass
        except tg_errors.FloodWait as exc:
            self._next_edit = now + flood_seconds(exc) + 1
            return False
        except (tg_errors.MessageIdInvalid, *BLOCKED_ERRORS):
            self._dead = True
            return False
        except Exception:  # noqa: BLE001
            log.debug("status edit failed", exc_info=True)
            self._next_edit = now + self.min_interval
            return False
        self._last_text = text
        self._next_edit = now + self.min_interval
        return True

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.tick)
            await self.refresh()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
