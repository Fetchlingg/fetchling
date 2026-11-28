"""Hostile-input, bounded parser, argv, menu, lifecycle and Unix socket contracts."""

import asyncio
import os
import re
import struct
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import INFO, SID, context

from bot import conversion as cv
from bot import convert_worker as cw
from bot import media_tools as mt
from bot.errors import UserFacingError
from bot.tg.conversions import CALLBACK_RE, format_menu
from bot.tg.handlers_media import UploadSession
from tools import convert_service as svc

# The converter sandbox (rlimits, process groups, Unix sockets, nice) only exists on Linux.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs Linux")


CAPS = {"pixels": 10000, "pages": 3, "input": mt.MB, "output": mt.MB, "frames": 3, "interval": 5}


@pytest.mark.parametrize(
    "signature,fmt",
    [
        (b"%PDF-1.7", "pdf"),
        (b"\xff\xd8\xff", "jpg"),
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"GIF89a", "gif"),
        (b"RIFF1234WEBP", "webp"),
        (b"0000ftypavif", "avif"),
        (b"0000ftypheic", "heic"),
        (b"ID3", "media"),
    ],
)
def test_magic_overrides_wrong_extension(tmp_path, signature, fmt):
    p = tmp_path / "--filter=evil.docx"
    p.write_bytes(signature)
    assert cv.detect(p, p.name) == fmt


@pytest.mark.parametrize(
    "name,data",
    [
        ("x.png", b"hello"),
        ("x.md", b"\x00bad"),
        ("x.txt", b"\xff\xff"),
        ("x.doc", b"hello"),
        ("x.epub", b"PK\x03\x04broken"),
    ],
)
def test_wrong_extensions_and_binary_text_rejected(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    with pytest.raises((UserFacingError, zipfile.BadZipFile)):
        cv.detect(p, name)


def test_archive_bomb_never_extracted(tmp_path):
    p = tmp_path / "bomb.docx"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"0" * (2 * mt.MB))
        z.writestr("[Content_Types].xml", "x")
        z.writestr("../../escape", "secret")
    with pytest.raises(UserFacingError, match="convert_limit"):
        cv.detect(p, p.name)
    assert not (tmp_path.parent / "escape").exists()


def test_plaintext_requires_extension_and_html_magic(tmp_path):
    p = tmp_path / "source"
    p.write_text("<html><body>hello</body></html>")
    assert cv.detect(p, "wrong.md") == "html"
    with pytest.raises(UserFacingError):
        cv.detect(p, "binary.exe")


def test_cfb_stream_and_extension_both_required(tmp_path):
    p = tmp_path / "legacy"
    p.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "Workbook".encode("utf-16le"))
    assert cv.detect(p, "book.xls") == "xls"
    with pytest.raises(UserFacingError):
        cv.detect(p, "book.doc")
    with pytest.raises(ValueError):
        svc.validate(p, "doc")


@pytest.mark.parametrize("fmt", sorted(cv.IMAGES | set(cv.OFFICE) | set(cv.PANDOC_INPUT) | {"video", "audio", "pdf"}))
def test_menu_only_registry_pairs_callback_contract(fmt):
    for office in (True, False):
        markup = format_menu(SID, fmt, office=office)
        data = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data.startswith("cf:")]
        assert data == [f"cf:{SID}:{target}" for target in cv.targets(fmt, office=office)]
        assert all(len(d.encode()) <= 64 and re.fullmatch(CALLBACK_RE, d) for d in data)
    assert "csv" not in cv.targets("xlsx", office=False)
    assert not cv.targets("pdf", pdfium=False)
    assert not cv.targets("jpg", pillow=False)
    assert not cv.targets("md", pandoc=False)


@pytest.mark.parametrize("target", cv.VIDEO_TARGETS + cv.AUDIO_TARGETS)
def test_argv_options_are_fixed_and_names_are_positional(tmp_path, target):
    p = tmp_path / "--filter=evil;$(touch bad).mp4"
    out = tmp_path / ("converted." + cv.output_ext(target))
    argv = cv.media_argv("ffmpeg", p, out, target, INFO, mt.MB)
    assert isinstance(argv, list) and argv[:3] == ["nice", "-n", "15"]
    assert argv[argv.index("-i") + 1] == str(p)
    assert argv[argv.index("-protocol_whitelist") + 1] == "file,pipe"
    assert argv[argv.index("-format_whitelist") + 1] == mt.DEMUXERS
    assert argv[argv.index("-threads") + 1] == "1" and argv[-1] == str(out)
    assert "-fs" in argv
    if target != "gif":
        assert argv[argv.index("-map_metadata") + 1] == "-1"


def test_pandoc_has_no_user_options_filters_or_media_extraction(tmp_path):
    argv = cv.pandoc_argv(tmp_path / "--lua-filter=evil.md", tmp_path / "out.html", "md", "html")
    assert "--sandbox" in argv and "--extract-media" not in argv
    assert argv[-1].startswith("/") and argv[-1].endswith("--lua-filter=evil.md")
    assert not any(a.startswith(("--filter", "--lua", "--pdf-engine")) for a in argv)


def test_image_bomb_and_own_pixel_cap(tmp_path):
    from PIL import Image

    p = tmp_path / "bomb.png"
    Image.new("RGB", (101, 100)).save(p)
    with pytest.raises((UserFacingError, Image.DecompressionBombWarning, Image.DecompressionBombError)):
        cw.run(p, "bomb.png", tmp_path / "out.jpg", "jpg", CAPS)
    with pytest.raises(UserFacingError):
        cw.dimensions(2, 1e12, 20000000)
    with pytest.raises(UserFacingError):
        cw.dimensions(float("nan"), 10, 20000000)


def test_exif_orientation_metadata_and_static_gif(tmp_path):
    from PIL import Image

    im = Image.new("RGB", (40, 20), "red")
    exif = Image.Exif()
    exif[274] = 6
    exif[315] = "Private Author"
    src = tmp_path / "photo.jpg"
    im.save(src, exif=exif)
    out = tmp_path / "out.png"
    cw.image(src, out, "png", CAPS)
    with Image.open(out) as result:
        assert result.size == (20, 40) and not result.getexif() and "exif" not in result.info
    cw.image(src, tmp_path / "out.gif", "gif", CAPS)
    with Image.open(tmp_path / "out.gif") as result:
        assert getattr(result, "n_frames", 1) == 1


def test_pdf_page_limit_before_render_and_text_caps(tmp_path, monkeypatch):
    class Document:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def __len__(self):
            return 10000000

        def __getitem__(self, k):
            pytest.fail("page must not load")

    import pypdfium2

    monkeypatch.setattr(pypdfium2, "PdfDocument", Document)
    with pytest.raises(UserFacingError, match="convert_limit"):
        cw.pdf(tmp_path / "bomb.pdf", tmp_path / "out.zip", "pngs", CAPS)


def test_pdf_real_text_and_page_images(tmp_path):
    from PIL import Image

    src = tmp_path / "input.pdf"
    Image.new("RGB", (30, 20), "white").save(src)
    for target in ("txt", "pngs", "jpgs"):
        out = tmp_path / target
        cw.pdf(src, out, target, CAPS)
        if target != "txt":
            with zipfile.ZipFile(out) as z:
                assert z.namelist() == ["page-001." + target[:3]]


def test_album_pdf_orientation_metadata_and_aggregate_cap(tmp_path):
    import pypdfium2
    from PIL import Image

    paths = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in paths:
        Image.new("RGB", (80, 80), "red").save(p)
    with pytest.raises(UserFacingError, match="convert_limit"):
        cw.album(paths, tmp_path / "out.pdf", "pdf", CAPS)
    for p in paths:
        Image.new("RGB", (40, 40), "red").save(p)
    cw.album(paths, tmp_path / "out.pdf", "pdf", CAPS)
    with pypdfium2.PdfDocument(tmp_path / "out.pdf") as doc:
        assert len(doc) == 2
    assert cv.targets("album") == ("pdf",)


def test_pandoc_sandbox_cannot_include_local_file(tmp_path):
    async def go():
        ctx, _, _ = context(tmp_path)
        secret = tmp_path / "secret.txt"
        secret.write_text("DO_NOT_COPY_THIS_SECRET")
        src = tmp_path / "include.rst"
        src.write_text("Title\n=====\n\n.. include:: " + str(secret) + "\n")
        out = tmp_path / "out.txt"
        try:
            await cv.local(src, "include.rst", out, "txt", ctx.cfg)
        except UserFacingError:
            pass
        assert not out.exists() or "DO_NOT_COPY_THIS_SECRET" not in out.read_text()

    asyncio.run(go())


def test_silent_video_hides_audio_targets():
    menu = format_menu(SID, "video", has_audio=False)
    data = [b.callback_data for row in menu.inline_keyboard for b in row]
    assert f"cf:{SID}:mp4" in data and f"cf:{SID}:mp3" not in data
    assert cv.targets("pdf", pillow=False) == ("txt",)


def test_reactive_document_card_only_offers_convert():
    from bot.tg.handlers_media import menu

    markup = menu(SID, "file", stt=True)
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert data == [f"uf:{SID}:convert", "ui:home", "xx"]


def test_office_unavailable_explanation_even_without_other_pairs(tmp_path, monkeypatch):
    async def go():
        ctx, flow, user = context(tmp_path)
        conv = flow.uploads.conversions

        async def receive(sess, root, job):
            p = root / "in.xlsx"
            p.write_bytes(b"trusted mock")
            return p

        conv.receive = receive
        conv.inspect = AsyncMock(return_value=("xlsx", {}))
        monkeypatch.setattr(cv, "office_available", AsyncMock(return_value=False))
        sess = UploadSession(1, mt.Media("id", "file", "book.xlsx", 100), 10)
        await conv.show(user, SID, sess, 1)
        assert "Some document formats are unavailable" in ctx.send.await_args.args[1]
        assert [b.callback_data for row in ctx.send.await_args.args[2].inline_keyboard for b in row] == [
            f"uf:{SID}:back",
            "xx",
        ]
        assert not list(tmp_path.glob("convert-*"))

    asyncio.run(go())


def test_header_limits_types_and_truncation():
    async def go():
        for data in [struct.pack("!I", 5000), struct.pack("!I", 2) + b"[]", b"\x00\x00"]:
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            with pytest.raises((ValueError, asyncio.IncompleteReadError)):
                await cv.read_header(reader)

    asyncio.run(go())


def test_socket_real_client_server_fake_soffice(tmp_path):
    async def go():
        fake = tmp_path / "soffice"
        fake.write_text(
            "#!"
            + sys.executable
            + '\nimport pathlib,sys\na=sys.argv\nout=pathlib.Path(a[a.index("--outdir")+1])\nt=a[a.index("--convert-to")+1].split(":")[0]\n(out/("input."+t)).write_bytes(b"%PDF-test")\n'
        )
        fake.chmod(0o755)
        sock = tmp_path / "office.sock"
        service = svc.Service(str(fake), timeout=2)
        service.allowed = frozenset({os.getuid()})  # this test runs as a normal user too
        server = await asyncio.start_unix_server(service.handle, path=str(sock))
        src = tmp_path / "--filter=evil.rtf"
        src.write_bytes(b"{\\rtf1 hello}")
        async with server:
            assert await cv.office_call(str(sock), timeout=2)
            output = tmp_path / "out.pdf"
            assert await cv.office_call(str(sock), src, output, "rtf", "pdf", timeout=3)
            assert output.read_bytes() == b"%PDF-test"
            with pytest.raises(UserFacingError):
                await cv.office_call(str(sock), src, output, "rtf", "../../etc/passwd", timeout=2)
            with pytest.raises(UserFacingError):
                await cv.office_call(str(sock), src, output, "rtf", "pdf", cap=2, timeout=2)

    asyncio.run(go())


def test_socket_timeout_kills_whole_soffice_tree(tmp_path):
    async def go():
        pidfile = tmp_path / "pid"
        fake = tmp_path / "soffice"
        fake.write_text(
            "#!"
            + sys.executable
            + "\nimport os,time,pathlib\npid=os.fork()\nif pid==0: time.sleep(60)\nelse:\n pathlib.Path("
            + repr(str(pidfile))
            + ").write_text(str(pid))\n time.sleep(60)\n"
        )
        fake.chmod(0o755)
        sock = tmp_path / "office.sock"
        # 1.5 s, not 0.2 s: a loaded server can take longer than 0.2 s just to start the fake soffice and write its
        # pid file, which made this test fail about one run in ten without any bug in the service.
        service = svc.Service(str(fake), timeout=1.5)
        service.allowed = frozenset({os.getuid()})  # this test runs as a normal user too
        server = await asyncio.start_unix_server(service.handle, path=str(sock))
        src = tmp_path / "x.rtf"
        src.write_bytes(b"{\\rtf1 test}")
        async with server:
            with pytest.raises(UserFacingError):
                await cv.office_call(str(sock), src, tmp_path / "out.pdf", "rtf", "pdf", timeout=6)
        pid = int(pidfile.read_text())
        status = Path(f"/proc/{pid}/stat")

        def dead():
            try:
                return status.read_text().split()[2] == "Z"
            except FileNotFoundError:
                return True

        for _ in range(30):  # SIGKILL is async: a loaded box can still show the child as running for a moment
            if dead():
                break
            await asyncio.sleep(0.1)
        assert dead()
        assert not service.lock.locked()

    asyncio.run(go())


@pytest.mark.parametrize(
    "payload,body",
    [
        ({"v": 1, "op": "convert", "format": "rtf", "target": "pdf", "size": 999999999}, b""),
        ({"v": 1, "op": "convert", "format": "rtf", "target": "pdf", "size": True}, b""),
        ({"v": 1, "op": "convert", "format": "rtf", "target": "pdf", "size": 4}, b"evil"),
        ({"v": 2, "op": "ping"}, b""),
        ({"v": 1, "op": "convert", "format": "../../secret", "target": "pdf", "size": 1}, b"x"),
    ],
)
def test_socket_server_rejects_hostile_protocol_before_soffice(tmp_path, payload, body):
    async def go():
        sock = tmp_path / "test.sock"
        service = svc.Service("/must/not/execute")
        service.allowed = frozenset({os.getuid()})  # this test runs as a normal user too
        server = await asyncio.start_unix_server(service.handle, path=str(sock))
        async with server:
            reader, writer = await asyncio.open_unix_connection(str(sock))
            await cv.write_header(writer, payload)
            writer.write(body)
            await writer.drain()
            assert (await cv.read_header(reader))["ok"] is False
            writer.close()
            await writer.wait_closed()
        assert not service.lock.locked()

    asyncio.run(go())


@pytest.mark.parametrize("scenario", ["ok", "quota", "denied", "drain", "oversize", "cancel", "failed"])
def test_conversion_reuses_quota_cleanup_and_access(tmp_path, monkeypatch, scenario):
    async def go():
        ctx, flow, user = context(tmp_path)
        ctx.client.download_media.side_effect = lambda *a, **k: None

        async def receive(sess, root, job):
            source = root / "input.png"
            source.write_bytes(b"input")
            return source

        conv = flow.uploads.conversions
        conv.receive = AsyncMock(side_effect=receive)
        conv.inspect = AsyncMock(return_value=("png", {}))

        async def local(source, name, output, target, cfg):
            if scenario == "failed":
                raise UserFacingError("convert_failed")
            if scenario == "cancel":
                raise asyncio.CancelledError()
            output.write_bytes(b"x" * (user.plan.max_bytes + 1) if scenario == "oversize" else b"output")

        monkeypatch.setattr(cv, "local", local)
        monkeypatch.setattr(cv, "office_available", AsyncMock(return_value=False))
        if scenario == "denied":
            user.plan.has_access = False
        if scenario == "drain":
            ctx.draining = True
        if scenario == "quota":
            flow.pipe.quota_blocked.return_value = True
        sess = UploadSession(1, mt.Media("id", "file", "test.png", 10), 10)
        try:
            await conv.run(user, sess, 1, "jpg")
        except asyncio.CancelledError:
            assert scenario == "cancel"
        assert not list(tmp_path.glob("convert-*")) and not ctx.working_dirs
        assert not ctx.user_jobs.all()
        assert ctx.client.send_document.await_count == (1 if scenario == "ok" else 0)
        assert flow.pipe.consume.await_count == (1 if scenario == "ok" else 0)

    asyncio.run(go())


def test_optional_office_unreachable(tmp_path):
    async def go():
        assert not await cv.office_available(NS(converter_socket=str(tmp_path / "missing.sock")))

    asyncio.run(go())


def test_metadata_size_refused_before_download(tmp_path):
    async def go():
        ctx, flow, _ = context(tmp_path)
        sess = UploadSession(1, mt.Media("id", "video", "large.mp4", 41 * mt.MB), 10)
        with pytest.raises(UserFacingError, match="convert_limit"):
            await flow.uploads.conversions.receive(sess, tmp_path, NS(cancel=asyncio.Event()))
        ctx.client.download_media.assert_not_awaited()

    asyncio.run(go())


def test_unit_limits_and_bot_unit_minimal_changes():
    unit = Path("tools/systemd/fetchling-convert.service").read_text()
    for setting in (
        "PrivateNetwork=yes",
        "DynamicUser=yes",
        "MemoryMax=900M",
        "CPUQuota=100%",
        "TasksMax=64",
        "ProtectSystem=strict",
        "PrivateTmp=yes",
        "KillMode=control-group",
    ):
        assert setting in unit
    assert "ReadWritePaths=-/run/fetchling-convert" in Path("tools/systemd/fetchling.service").read_text()


def test_socket_refuses_other_users(tmp_path):
    if os.name == "nt":
        pytest.skip("Unix sockets")

    async def go():
        sock = tmp_path / "office.sock"
        service = svc.Service("/must/not/execute")
        service.allowed = frozenset({os.getuid() + 1})  # someone else
        server = await asyncio.start_unix_server(service.handle, path=str(sock))
        async with server:
            try:
                answered = await cv.office_call(str(sock), timeout=2)
            except (UserFacingError, OSError, asyncio.IncompleteReadError):
                answered = False
            assert not answered

    asyncio.run(go())
