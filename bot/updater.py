"""Check a downloader update before restarting the bot."""

import asyncio
import json
import os
import re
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


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def installed_versions(names=None) -> dict[str, str]:
    """Installed versions of `names` (default: the downloaders); missing packages are left out."""
    versions = {}
    for name in names or TARGETS:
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


async def _plan_changes(workdir: str) -> set[str] | None:
    """Every distribution the upgrade would install or change, dependencies included (pip's dry run).
    None = pip couldn't tell, so nothing is touched."""
    report = os.path.join(workdir, "plan.json")
    if not await _pip("install", "--dry-run", "--upgrade", "--report", report, *TARGETS.values()):
        return None
    try:
        with open(report, encoding="utf-8") as f:
            items = json.load(f).get("install") or []
        return {_canonical(item["metadata"]["name"]) for item in items}
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def _restore(wheels: str, pins: list[str], affected: list[str], snapshot: dict[str, str]) -> bool:
    """Put every affected distribution back exactly as it was (and remove the ones the upgrade added)."""
    added = [name for name in installed_versions(affected) if name not in snapshot]
    removed = not added or await _pip("uninstall", "-y", *added)
    restored = await _pip("install", "--force-reinstall", "--no-deps", "--no-index", "--find-links", wheels, *pins)
    return (
        removed
        and restored
        and installed_versions(affected) == snapshot
        and await smoke_test(gallery="gallery-dl" in snapshot)
    )


async def update_downloaders() -> Update:
    before = installed_versions()
    with TemporaryDirectory(prefix="fetchling-update-") as workdir:
        changes = await _plan_changes(workdir) if "yt-dlp" in before else None
        if changes is None:
            return Update("prepare_failed", before, before)
        # Not only the downloaders: their dependencies may change too, and a rollback must undo those as well.
        affected = sorted(set(TARGETS) | changes)
        snapshot = installed_versions(affected)
        pins = [f"{name}=={ver}" for name, ver in snapshot.items()]
        wheels = os.path.join(workdir, "wheels")
        if not await _pip("download", "--only-binary=:all:", "--no-deps", "--dest", wheels, *pins):
            return Update("prepare_failed", before, before)
        try:
            upgraded = await _pip("install", "--upgrade", *TARGETS.values())
            if upgraded and await smoke_test():
                after = installed_versions()
                if {"yt-dlp", "gallery-dl"} <= after.keys():
                    return Update("changed" if after != before else "current", before, after)
        except asyncio.CancelledError:
            await _restore(wheels, pins, affected, snapshot)
            raise
        restored = await _restore(wheels, pins, affected, snapshot)
    return Update("restored" if restored else "restore_failed", before, installed_versions())
