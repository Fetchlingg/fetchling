"""Optional "working on it" sticker, sent while a download runs and deleted after.

Off unless WAIT_STICKER_PACK names a sticker pack. The pack's first sticker is used, so no file_id has to be
hard-coded. It's looked up once per process; any failure just means no sticker.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)


class WaitSticker:
    def __init__(self, client: Any, pack: str) -> None:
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
                res = await self.client.invoke(raw.functions.messages.GetStickerSet(
                    stickerset=raw.types.InputStickerSetShortName(short_name=self.pack), hash=0))
                doc = res.documents[0] if res.documents else None
                if doc is None:
                    log.warning("wait sticker: pack %s is empty", self.pack)
                    return None
                self._file_id = FileId(file_type=FileType.STICKER, dc_id=doc.dc_id, media_id=doc.id,
                                       access_hash=doc.access_hash, file_reference=doc.file_reference).encode()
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
