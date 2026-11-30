"""The state shared by download requests and playlists."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .. import spotify
from ..downloader import Choice, MediaInfo, ProgressState
from .ctx import UserCtx
from .jobs import Job, ProgressReporter

EXTRACT_TIMEOUT = 150.0


@dataclass
class Session:
    """What a short callback id points to."""

    user_id: int
    url: str
    info: MediaInfo | None = None
    results: list[dict] | None = None  # search results
    extra: Any = None
    current: int | None = None  # video height token of the delivered file (0 = best), else None
    music: dict | None = None  # song identity only; never lyrics text
    kind: str = "video"  # what the delivered file is: "video" | "audio" (for the Clip button)
    transcript: dict | None = None  # cleaned cues, bounded by the caption fetch size/session TTL
    alang: str = ""  # audio track picked in the quality grid ("" = original)
    tags: list[str] | None = None  # #tags of the message that opened this card (None = not from a message)


@dataclass
class Req:
    user: UserCtx
    chat_id: int
    url: str  # normalized
    choice: Choice
    reply_to: int | None = None
    info: MediaInfo | None = None
    extra_opts: dict | None = None
    meta: dict | None = None  # delivered-file overrides (Spotify): title, performer, caption
    quiet: bool = False  # background delivery (subscriptions): no error messages, just logs
    remembered: bool = False  # set once the history entry for this delivery was written
    tags: list[str] | None = None
    quiet_deadline: float = 0
    defer_until: int = 0
    quota_deferred: bool = False
    check_destination: Callable[[], Awaitable[None]] | None = None
    resaved: bool = False  # a restart refused it and saved it again for after the restart
    scheduled_id: int = 0  # a Tonight download: its row is marked delivered together with the quota charge


@dataclass
class Run:
    """Per-job runtime state shared by the helper coroutines."""

    req: Req
    job: Job
    state: ProgressState
    reporter: ProgressReporter
    status_id: int | None
    buttons: bool = True
    waiting_shown: bool = False
    delivered: list[int] = field(default_factory=list)  # message ids the user received (for history)
    t0: float = field(default_factory=time.monotonic)  # per-step timing (logged as "timing ...")
    last: float = 0.0
    steps: dict = field(default_factory=dict)
    via: str = "upload"  # upload | direct (Telegram fetched the link itself)

    def restart_clock(self) -> None:
        self.t0 = self.last = time.monotonic()
        self.steps = {}
        self.via = "upload"

    def mark(self, step: str) -> None:
        now = time.monotonic()
        self.steps[step] = self.steps.get(step, 0.0) + now - (self.last or self.t0)
        self.last = now


def spotify_meta(track: spotify.Track) -> dict:
    return {
        "title": track.title,
        "performer": track.performer or None,
        "caption": track.label,
        "album": track.album,
        "duration": track.duration_ms / 1000 or None,
    }
