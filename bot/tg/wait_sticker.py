"""The "working on it" sticker, sent while a download runs and deleted after.

Default: the UtyaDuck duck with the 4 GB folder and the elephant, picked by its emoji set (🦆💪🦸🐘🏋📁), so no
file_id has to be hard-coded. WAIT_STICKER_PACK picks another pack (its first sticker is used) or turns it off.
It's looked up once per process; any failure just means no sticker.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)

PACK = "UtyaDuck"
WANTED = ("🦆", "💪", "🦸", "🐘", "🏋", "📁")


def _norm(e: str) -> str:
    return "".join(ch for ch in e if ch not in "️‍" and not 0x1F3FB <= ord(ch) <= 0x1F3FF and ch not in "♀♂")


def pick_document(packs: list[tuple[str, list[int]]]) -> int | None:
    """Document id that appears under the most WANTED emoji (ties: the first). None if nothing matches 2+."""
    score: dict[int, int] = {}
    order: list[int] = []
    wanted = {_norm(w) for w in WANTED}
    for emoticon, docs in packs:
        if _norm(emoticon) in wanted:
            for d in docs:
                if d not in score:
                    order.append(d)
                score[d] = score.get(d, 0) + 1
    if not score:
        return None
    best = max(order, key=lambda d: score[d])
    return best if score[best] >= 2 else None


class WaitSticker:
    def __init__(self, client: Any, pack: str = PACK) -> None:
        self.client = client
        self.pack = pack
        self._file_id: str | None = None
        self._tried = False
        self._lock = asyncio.Lock()

    async def file_id(self) -> str | None:
        if self._tried:
            return self._file_id
        async with self._lock:
            if self._tried:
                return self._file_id
            self._tried = True
            try:
                from pyrogram import raw
                from pyrogram.file_id import FileId, FileType

                res = await self.client.invoke(
                    raw.functions.messages.GetStickerSet(
                        stickerset=raw.types.InputStickerSetShortName(short_name=self.pack), hash=0
                    )
                )
                doc_id = (
                    pick_document([(p.emoticon, list(p.documents)) for p in res.packs]) if self.pack == PACK else None
                )
                doc = next((d for d in res.documents if d.id == doc_id), None) or (
                    res.documents[0] if res.documents else None
                )
                if doc is None:
                    log.warning("wait sticker: no sticker in %s", self.pack)
                    return None
                self._file_id = FileId(
                    file_type=FileType.STICKER,
                    dc_id=doc.dc_id,
                    media_id=doc.id,
                    access_hash=doc.access_hash,
                    file_reference=doc.file_reference,
                ).encode()
                log.info("wait sticker: using a sticker from %s", self.pack)
            except Exception:  # noqa: BLE001
                log.warning("wait sticker lookup failed", exc_info=True)
            return self._file_id

    async def send(self, chat_id: int) -> int | None:
        fid = await self.file_id()
        if not fid:
            return None
        try:
            msg = await self.client.send_sticker(chat_id, fid)
            return getattr(msg, "id", None)
        except Exception:  # noqa: BLE001
            log.debug("wait sticker send failed", exc_info=True)
            return None
