"""Unix socket Office worker that only serves the bot's own user (--allow-uid). Stdlib only; deploy to /opt/fetchling-convert.

Protocol v1: !I JSON length (1..4096), JSON, exact size raw body; same framing
for response. No client paths/options. Disconnect kills the whole soffice group.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import struct
import tempfile
import zipfile
from pathlib import Path

MB = 1024**2
PAIRS = {
    "docx": ("pdf", "odt"),
    "doc": ("pdf",),
    "odt": ("pdf", "docx"),
    "rtf": ("pdf",),
    "xlsx": ("pdf", "ods", "csv"),
    "xls": ("pdf",),
    "ods": ("pdf", "xlsx"),
    "pptx": ("pdf", "odp"),
    "ppt": ("pdf",),
    "odp": ("pdf", "pptx"),
}
FILTERS = {
    "pdf": {
        "docx": "writer_pdf_Export",
        "doc": "writer_pdf_Export",
        "odt": "writer_pdf_Export",
        "rtf": "writer_pdf_Export",
        "xlsx": "calc_pdf_Export",
        "xls": "calc_pdf_Export",
        "ods": "calc_pdf_Export",
        "pptx": "impress_pdf_Export",
        "ppt": "impress_pdf_Export",
        "odp": "impress_pdf_Export",
    },
    "docx": "Office Open XML Text",
    "odt": "writer8",
    "xlsx": "Calc MS Excel 2007 XML",
    "ods": "calc8",
    "pptx": "Impress MS PowerPoint 2007 XML",
    "odp": "impress8",
    "csv": "Text - txt - csv (StarCalc):44,34,76,1",
}


async def header(reader):
    n = struct.unpack("!I", await reader.readexactly(4))[0]
    if not 0 < n <= 4096:
        raise ValueError("header")
    obj = json.loads(await reader.readexactly(n))
    if not isinstance(obj, dict) or obj.get("v") != 1:
        raise ValueError("version")
    return obj


async def reply(writer, obj):
    raw = json.dumps({"v": 1, **obj}).encode()
    writer.write(struct.pack("!I", len(raw)) + raw)
    await writer.drain()


def validate(source, fmt):
    with source.open("rb") as f:
        head = f.read(8)
    if fmt == "rtf":
        if not head.startswith(b"{\\rtf"):
            raise ValueError("type")
    elif fmt in ("doc", "xls", "ppt"):
        if head != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            raise ValueError("type")
        expected = {"doc": "WordDocument", "xls": "Workbook", "ppt": "PowerPoint Document"}[fmt]
        with source.open("rb") as f:
            if expected.encode("utf-16le") not in f.read(4 * MB):
                raise ValueError("stream")
    else:
        with zipfile.ZipFile(source) as z:
            entries = z.infolist()
            if (
                len(entries) > 2048
                or sum(i.file_size for i in entries) > 100 * MB
                or any(
                    i.flag_bits & 1
                    or i.file_size > 40 * MB
                    or (i.file_size > MB and i.file_size > max(1, i.compress_size) * 200)
                    for i in entries
                )
            ):
                raise ValueError("archive cap")
            names = set(z.namelist())
            expected = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
            if fmt in expected:
                if expected[fmt] not in names or "[Content_Types].xml" not in names:
                    raise ValueError("type")
            else:
                tail = {"odt": "text", "ods": "spreadsheet", "odp": "presentation"}[fmt]
                if z.read("mimetype") != ("application/vnd.oasis.opendocument." + tail).encode():
                    raise ValueError("type")


def argv(soffice, source, root, fmt, target):
    filt = FILTERS[target][fmt] if target == "pdf" else FILTERS[target]
    return [
        soffice,
        "-env:UserInstallation=" + (root / "profile").as_uri(),
        "--headless",
        "--nologo",
        "--nodefault",
        "--nofirststartwizard",
        "--norestore",
        "--convert-to",
        target + ":" + filt,
        "--outdir",
        str(root / "out"),
        str(source),
    ]


class Service:
    def __init__(self, soffice="/usr/bin/soffice", timeout=75, input_cap=40 * MB, output_cap=100 * MB):
        self.soffice, self.timeout, self.input_cap, self.output_cap = soffice, timeout, input_cap, output_cap
        self.lock = asyncio.Lock()
        self.allowed = frozenset({0})  # peer uids allowed to submit (main() sets --allow-uid)

    async def convert(self, source, root, fmt, target, reader):
        # Dedicated fresh profile: disable macros, external links and automatic updates.
        profile = root / "profile" / "user"
        profile.mkdir(parents=True)
        (profile / "registrymodifications.xcu").write_text("""<?xml version="1.0"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
</oor:items>""")
        (root / "out").mkdir()
        proc = await asyncio.create_subprocess_exec(
            *argv(self.soffice, source, root, fmt, target),
            cwd=root,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(root),
                "TMPDIR": str(root),
                "SAL_USE_VCLPLUGIN": "svp",
                "OMP_NUM_THREADS": "1",
                "LANG": "C.UTF-8",
            },
        )
        done = asyncio.create_task(proc.wait())
        gone = asyncio.create_task(reader.read(1))
        try:
            finished, _ = await asyncio.wait((done, gone), timeout=self.timeout, return_when=asyncio.FIRST_COMPLETED)
            if done not in finished or proc.returncode != 0 or gone in finished:
                raise ValueError("timeout/disconnect/process")
            output = root / "out" / ("input." + target)
            if not output.is_file() or not 0 < output.stat().st_size <= self.output_cap:
                raise ValueError("output")
            return output
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            gone.cancel()
            await asyncio.gather(gone, done, return_exceptions=True)

    async def handle(self, reader, writer):
        try:
            # Only the bot's own user (--allow-uid, default root) may submit documents, even though the
            # socket mode is 0666 so it can be reached across private network namespaces.
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1] not in self.allowed:
                raise ValueError("peer")
            async with asyncio.timeout(120):
                request = await header(reader)
                if request.get("op") == "ping":
                    await reply(writer, {"ok": True})
                    return
                fmt, target, n = request.get("format"), request.get("target"), request.get("size")
                if (
                    request.get("op") != "convert"
                    or target not in PAIRS.get(fmt, ())
                    or type(n) is not int
                    or not 0 < n <= self.input_cap
                ):
                    raise ValueError("request")
                # Refuse queued connections: at most one body and soffice process on this host.
                if self.lock.locked():
                    raise ValueError("busy")
                async with self.lock:
                    with tempfile.TemporaryDirectory(prefix="office-") as temp:
                        root = Path(temp)
                        source = root / ("input." + fmt)
                        with source.open("wb") as f:
                            while n:
                                chunk = await reader.readexactly(min(n, 65536))
                                f.write(chunk)
                                n -= len(chunk)
                        validate(source, fmt)
                        output = await self.convert(source, root, fmt, target, reader)
                        await reply(writer, {"ok": True, "size": output.stat().st_size})
                        with output.open("rb") as f:
                            while chunk := f.read(65536):
                                writer.write(chunk)
                                await writer.drain()
        except (Exception, asyncio.CancelledError):
            try:
                await reply(writer, {"ok": False})
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", default="/run/fetchling-convert/convert.sock")
    parser.add_argument(
        "--allow-uid",
        type=int,
        action="append",
        default=None,
        help="user id of the bot process allowed to convert (repeatable; default: 0 = root)",
    )
    args = parser.parse_args()
    path = Path(args.socket)
    path.unlink(missing_ok=True)
    service = Service()
    service.allowed = frozenset(args.allow_uid or [0])
    server = await asyncio.start_unix_server(service.handle, path=str(path), backlog=2, limit=8192)
    path.chmod(0o666)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
