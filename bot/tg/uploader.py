"""Sending downloaded files to Telegram and extracting the file_ids needed for the cache."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from pyrogram import StopTransmission

from ..errors import UserFacingError
from .util import with_flood_retry

if TYPE_CHECKING:  # pragma: no cover
    from pyrogram import Client

    from ..downloader import DownloadResult, ProgressState

log = logging.getLogger(__name__)

_MEDIA_ATTRS = ("video", "audio", "document", "animation", "photo", "voice", "video_note")
_TYPE_OF = {"video_note": "video", "voice": "audio"}


@dataclass
class Sent:
    message: Any
    media: dict  # cache entry: {"file_id", "type", "chat_id", "msg_id", ...}


def media_of(message: Any) -> tuple[str, str] | None:
    """(file_id, type) of the media in a sent Message, or None."""
    for attr in _MEDIA_ATTRS:
        obj = getattr(message, attr, None)
        if obj is not None and getattr(obj, "file_id", None):
            return obj.file_id, _TYPE_OF.get(attr, attr)
    return None


def safe_filename(title: str, suffix: str) -> str:
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title or "").strip(" .")
    base = re.sub(r"\s+", " ", base)[:80].strip() or "file"
    return base + suffix


class UploadProgress:
    """Async progress callback for send_*; feeds a ProgressState and honours cancellation."""

    def __init__(
        self,
        state: "ProgressState",
        cancel: threading.Event | None = None,
        part: int = 1,
        parts: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.state, self.cancel, self.part, self.parts, self._clock = state, cancel, part, parts, clock
        self._t0 = clock()
        self._mark = (self._t0, 0)
        self._speed: float | None = None

    async def __call__(self, current: int, total: int) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise StopTransmission()
        now = self._clock()
        st = self.state
        st.phase, st.item_index, st.item_count = "uploading", self.part, self.parts
        st.downloaded, st.total = current, total
        t, b = self._mark
        if now - t >= 1.0:
            inst = (current - b) / (now - t)
            self._speed = inst if self._speed is None else 0.6 * self._speed + 0.4 * inst
            self._mark = (now, current)
        st.speed = self._speed
        st.eta = int((total - current) / self._speed) if self._speed and total else None


def _kind(result: "DownloadResult", as_document: bool) -> str:
    return "document" if as_document or result.kind == "document" else result.kind


async def _send_one(
    client: "Client",
    chat_id: int,
    path: Path,
    result: "DownloadResult",
    kind: str,
    caption: str,
    progress: UploadProgress | None,
    markup: Any,
    reply_to: int | None,
) -> Any:
    from pyrogram.types import ReplyParameters

    thumb = str(result.thumb) if result.thumb and Path(result.thumb).exists() else None
    reply = ReplyParameters(message_id=reply_to) if reply_to else None
    name = safe_filename(result.title, path.suffix)
    # Pass the bound coroutine method: Kurigram awaits only callbacks that inspect.iscoroutinefunction()
    # accepts, and an instance with an async __call__ fails that test (never awaited: no progress, no cancel).
    common: dict[str, Any] = dict(
        caption=caption,
        reply_markup=markup,
        reply_parameters=reply,
        progress=progress.__call__ if progress is not None else None,
        thumb=thumb,
    )
    if kind == "video":
        return await client.send_video(
            chat_id,
            str(path),
            supports_streaming=True,
            duration=int(result.duration or 0),
            width=int(result.width or 0),
            height=int(result.height or 0),
            file_name=name,
            no_sound=False,
            **common,
        )
    if kind == "audio":
        return await client.send_audio(
            chat_id,
            str(path),
            title=result.title or None,
            performer=result.performer,
            duration=int(result.duration or 0),
            file_name=name,
            **common,
        )
    return await client.send_document(chat_id, str(path), file_name=name, force_document=True, **common)


async def send_result(
    client: "Client",
    chat_id: int,
    result: "DownloadResult",
    *,
    caption_for: Callable[[int, int], str],
    as_document: bool = False,
    state: "ProgressState | None" = None,
    cancel: threading.Event | None = None,
    markup: Any = None,
    reply_to: int | None = None,
    check: Callable[[], Awaitable[None]] | None = None,
) -> list[Sent]:
    """Upload every file of `result` to `chat_id`; markup goes on the last part only. Returns cache entries."""
    kind = _kind(result, as_document)
    files = list(result.files)
    out: list[Sent] = []
    for i, path in enumerate(files, 1):
        progress = UploadProgress(state, cancel, i, len(files)) if state is not None else None
        is_last = i == len(files)

        async def send():
            if check is not None:
                await check()
            return await _send_one(
                client,
                chat_id,
                path,
                result,
                kind,
                caption_for(i, len(files)),
                progress,
                markup if is_last else None,
                reply_to,
            )

        msg = await with_flood_retry(send)
        if msg is None:
            raise UserFacingError("cancelled", "upload stopped")
        ref = media_of(msg)
        if ref is None:
            raise UserFacingError("generic", "sent message has no media")
        file_id, mtype = ref
        entry = {"file_id": file_id, "type": mtype, "chat_id": None, "msg_id": None}
        out.append(Sent(msg, entry))
    return out
