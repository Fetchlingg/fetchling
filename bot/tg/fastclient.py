"""Faster uploads: send one file's parts over several MTProto connections at once.

Stock Kurigram uploads every file through ONE media connection (4 workers share it), so a single upload is
capped by what one TCP stream to Telegram can carry. Here big files (> 10 MB) are spread across a small pool
of extra media connections to the same DC (stock Kurigram even sends files under 10 MB one part at a time), each with a few parts in flight. The extra connections reuse the
bot's own auth key (exactly like Kurigram's own media session), they only carry upload.saveBigFilePart, and
they are opened once and reused.

Anything unexpected falls back to the stock uploader, so the worst case is the old speed, never a failed send.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

from pyrogram import Client, StopTransmission, raw
from pyrogram import errors as tg_errors

from .util import flood_seconds

log = logging.getLogger(__name__)

PART_SIZE = 512 * 1024  # Telegram's maximum part size
FAST_MIN_SIZE = 1 * 1024 * 1024  # tiny files (thumbnails...): the stock path is fine
BIG_FILE = 10 * 1024 * 1024  # above this Telegram wants SaveBigFilePart; below, SaveFilePart + md5
PART_RETRIES = 4


@dataclass(eq=False)
class UploadPool:
    sessions: list[Any] = field(default_factory=list)
    borrowers: int = 0


class FastClient(Client):
    def __init__(self, *args: Any, upload_connections: int = 4, parts_in_flight: int = 2, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.upload_connections = max(0, int(upload_connections))
        self.parts_in_flight = max(1, int(parts_in_flight))
        self._up_pool: dict[int, UploadPool] = {}
        self._up_retired: set[UploadPool] = set()
        self._up_lock = asyncio.Lock()
        self._up_closing = False

    # ------------------------------------------------------------------ connection pool
    @asynccontextmanager
    async def _upload_sessions(self, dc_id: int):
        async with self._up_lock:
            if self._up_closing:
                raise RuntimeError("upload pool is closing")
            pool = self._up_pool.get(dc_id)
            if pool is None:
                pool = UploadPool()
                self._up_pool[dc_id] = pool
                for _ in range(self.upload_connections):
                    try:
                        pool.sessions.append(await self.get_session(dc_id, is_media=True, temporary=True))
                    except Exception:  # noqa: BLE001
                        log.warning("could not open an extra upload connection", exc_info=True)
                        break
                log.info("fast upload: %d extra connection(s) to DC%s", len(pool.sessions), dc_id)
            pool.borrowers += 1
        try:
            yield pool.sessions
        except (StopTransmission, asyncio.CancelledError, ValueError):
            raise
        except Exception:
            async with self._up_lock:
                if self._up_pool.get(dc_id) is pool:
                    del self._up_pool[dc_id]
                    self._up_retired.add(pool)
            raise
        finally:
            async with self._up_lock:
                pool.borrowers -= 1
                if pool.borrowers == 0 and pool in self._up_retired:
                    await self._close_pool(pool)
                    self._up_retired.remove(pool)

    @staticmethod
    async def _close_pool(pool: UploadPool) -> None:
        for sess in pool.sessions:
            try:
                await sess.stop()
            except Exception:  # noqa: BLE001
                log.debug("upload session stop failed", exc_info=True)

    async def _close_upload_sessions(self) -> None:
        async with self._up_lock:
            self._up_closing = True
            for pool in (*self._up_pool.values(), *self._up_retired):
                await self._close_pool(pool)
            self._up_pool.clear()
            self._up_retired.clear()

    async def stop(self, *args: Any, **kwargs: Any) -> Any:
        await self._close_upload_sessions()
        return await super().stop(*args, **kwargs)

    # ------------------------------------------------------------------ save_file override
    async def save_file(
        self,
        path: Any,
        file_id: int | None = None,
        file_part: int = 0,
        progress: Callable | None = None,
        progress_args: tuple = (),
    ) -> Any:
        fast = (
            path is not None
            and file_id is None
            and file_part == 0
            and self.upload_connections > 1
            and isinstance(path, (str, os.PathLike))
        )
        if fast:
            try:
                fast = os.path.getsize(path) > FAST_MIN_SIZE
            except OSError:
                fast = False
        if not fast:
            return await super().save_file(path, file_id, file_part, progress, progress_args)
        try:
            return await self._fast_save(path, progress, progress_args)
        except (StopTransmission, asyncio.CancelledError):
            raise
        except ValueError:
            raise  # too big etc.: the stock path would say the same
        except Exception:  # noqa: BLE001
            log.warning("fast upload failed, retrying with the stock uploader", exc_info=True)
            return await super().save_file(path, file_id, file_part, progress, progress_args)

    async def _fast_save(self, path: Any, progress: Callable | None, progress_args: tuple) -> Any:
        size = os.path.getsize(path)
        limit_mib = 4000 if (self.me and self.me.is_premium) else 2000
        if size > limit_mib * 1024 * 1024:
            raise ValueError(f"Can't upload files bigger than {limit_mib} MiB")
        dc_id = await self.storage.dc_id()
        async with self.save_file_semaphore, self._upload_sessions(dc_id) as sessions:
            if len(sessions) < 2:
                raise RuntimeError("no extra upload connections")
            total_parts = math.ceil(size / PART_SIZE)
            big = size > BIG_FILE
            digest = hashlib.md5()  # small files carry an md5 (parts are read in order, so it's cheap)
            fid = self.rnd_id()
            queue: asyncio.Queue = asyncio.Queue(maxsize=len(sessions) * self.parts_in_flight)
            acked = 0
            t0 = time.monotonic()

            async def worker(sess: Any) -> None:
                nonlocal acked
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    idx, chunk = item
                    rpc = (
                        raw.functions.upload.SaveBigFilePart(
                            file_id=fid, file_part=idx, file_total_parts=total_parts, bytes=chunk
                        )
                        if big
                        else raw.functions.upload.SaveFilePart(file_id=fid, file_part=idx, bytes=chunk)
                    )
                    for attempt in range(PART_RETRIES):
                        try:
                            ok = await sess.invoke(rpc)
                            if ok is False:
                                raise RuntimeError(f"part {idx} rejected")
                            break
                        except tg_errors.FloodWait as e:
                            if attempt == PART_RETRIES - 1:
                                raise
                            await asyncio.sleep(flood_seconds(e) + 0.5)
                        except (
                            OSError,
                            TimeoutError,
                            asyncio.TimeoutError,
                            RuntimeError,
                            tg_errors.InternalServerError,
                        ):
                            if attempt == PART_RETRIES - 1:
                                raise
                            await asyncio.sleep(0.5 * (attempt + 1))
                    else:  # never reached break: the part was NOT stored (don't count it as uploaded)
                        raise RuntimeError(f"part {idx} not acknowledged")
                    acked += len(chunk)

            async def report(done: int) -> None:
                if progress is None:
                    return
                if inspect.iscoroutinefunction(progress):
                    await progress(done, size, *progress_args)
                else:
                    await asyncio.get_running_loop().run_in_executor(
                        self.executor, lambda: progress(done, size, *progress_args)
                    )

            async def producer() -> None:
                with open(path, "rb") as fp:
                    for idx in range(total_parts):
                        chunk = fp.read(PART_SIZE)
                        if not chunk:
                            raise RuntimeError("file shrank while uploading")
                        if not big:
                            digest.update(chunk)
                        await queue.put((idx, chunk))
                        await report(min(acked, size))
                for _ in workers:
                    await queue.put(None)

            per_conn = max(1, self.parts_in_flight)
            workers = [asyncio.create_task(worker(s)) for s in sessions for _ in range(per_conn)]
            prod = asyncio.create_task(producer())
            tasks = [prod, *workers]
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for t in done:
                    if not t.cancelled() and t.exception() is not None:
                        raise t.exception()  # type: ignore[misc]
                await asyncio.gather(*pending)
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await report(size)
            dt = max(time.monotonic() - t0, 1e-6)
            log.info(
                "upload %.1f MB in %.1fs (%.1f MB/s, %d conns)", size / 1048576, dt, size / 1048576 / dt, len(sessions)
            )
            name = os.path.basename(str(path))
            if big:
                return raw.types.InputFileBig(id=fid, parts=total_parts, name=name)
            return raw.types.InputFile(id=fid, parts=total_parts, name=name, md5_checksum=digest.hexdigest())
