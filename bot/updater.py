"""Check a downloader update before restarting the bot."""

import asyncio
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from tempfile import TemporaryDirectory

from .errors import UserFacingError
from .media_tools import process

TARGETS = {
    "yt-dlp": "yt-dlp[default,curl-cffi]",
    "gallery-dl": "gallery-dl",
    "bgutil-ytdlp-pot-provider": "bgutil-ytdlp-pot-provider",
}
SMOKE_TEST = """
import socket
import sys

def offline(*args, **kwargs):
    raise RuntimeError("The update check runs offline")

socket.getaddrinfo = socket.create_connection = offline
socket.socket.connect = socket.socket.connect_ex = offline

from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.version import __version__ as yt_dlp_version

url = "https://www.youtube.com/watch?v=BaW_jenozKc"
assert yt_dlp_version and YoutubeIE.suitable(url)
assert YoutubeIE.get_temp_id(url) == "BaW_jenozKc"

if sys.argv[1] == "gallery":
    from gallery_dl import extractor
    from gallery_dl.version import __version__ as gallery_version

    assert gallery_version and extractor.find("https://imgur.com/a/abc123")
"""


@dataclass(frozen=True)
class Update:
    status: str
    before: dict[str, str]
    after: dict[str, str]


def installed_versions() -> dict[str, str]:
    versions = {}
    for name in TARGETS:
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            pass
    return versions


async def _run(*args: str, timeout: float = 180) -> bool:
    try:
        await process([sys.executable, "-B", *args], timeout)
    except (OSError, TimeoutError, UserFacingError):
        return False
    return True


async def _pip(*args: str) -> bool:
    return await _run("-m", "pip", "--disable-pip-version-check", "--no-input", "-q", *args)


async def smoke_test(*, gallery: bool = True) -> bool:
    return await _run("-I", "-c", SMOKE_TEST, "gallery" if gallery else "yt-dlp", timeout=30)


async def _restore(wheels: str, pins: list[str], before: dict[str, str]) -> bool:
    added = [name for name in installed_versions() if name not in before]
    removed = not added or await _pip("uninstall", "-y", *added)
    restored = await _pip("install", "--force-reinstall", "--no-deps", "--no-index", "--find-links", wheels, *pins)
    return removed and restored and installed_versions() == before and await smoke_test(gallery="gallery-dl" in before)


async def update_downloaders() -> Update:
    before = installed_versions()
    pins = [f"{name}=={ver}" for name, ver in before.items()]
    with TemporaryDirectory(prefix="fetchling-update-") as wheels:
        if "yt-dlp" not in before or not await _pip(
            "download", "--only-binary=:all:", "--no-deps", "--dest", wheels, *pins
        ):
            return Update("prepare_failed", before, before)
        try:
            upgraded = await _pip("install", "--upgrade", *TARGETS.values())
            if upgraded and await smoke_test():
                after = installed_versions()
                if {"yt-dlp", "gallery-dl"} <= after.keys():
                    return Update("changed" if after != before else "current", before, after)
        except asyncio.CancelledError:
            await _restore(wheels, pins, before)
            raise
        restored = await _restore(wheels, pins, before)
    return Update("restored" if restored else "restore_failed", before, installed_versions())
