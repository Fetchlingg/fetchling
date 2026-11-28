import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import App

from bot import updater
from bot.tg import handlers_admin


def test_update_smoke_runs_in_a_fresh_offline_process():
    async def exercise():
        assert await updater.smoke_test(gallery=False)

    asyncio.run(exercise())


def fake_env(monkeypatch, installed, upgrade_to):
    """A pretend environment: `installed` changes when the fake pip upgrades, uninstalls or restores."""
    versions = dict(installed)
    original = dict(installed)

    async def pip(*args):
        if "--dry-run" in args:
            return True
        if args[:2] == ("install", "--upgrade"):
            versions.update(upgrade_to)
        elif args[0] == "uninstall":
            for name in args[2:]:
                versions.pop(name, None)
        elif "--force-reinstall" in args:
            for pin in args:
                if "==" in pin:
                    name, ver = pin.split("==")
                    versions[name] = ver
        return True

    def installed_versions(names=None):
        wanted = names or updater.TARGETS
        return {n: v for n, v in versions.items() if n in wanted}

    commands = AsyncMock(side_effect=pip)
    monkeypatch.setattr(updater, "installed_versions", installed_versions)
    monkeypatch.setattr(updater, "_pip", commands)
    monkeypatch.setattr(updater, "_plan_changes", AsyncMock(return_value=set(upgrade_to)))
    return versions, original, commands


def test_failed_smoke_reinstalls_pins_from_saved_wheels(monkeypatch):
    async def exercise():
        before = {"yt-dlp": "1.2", "gallery-dl": "1.3"}
        upgrade = {"yt-dlp": "2.0", "gallery-dl": "2.1", "bgutil-ytdlp-pot-provider": "2.2"}
        versions, _original, commands = fake_env(monkeypatch, before, upgrade)
        monkeypatch.setattr(updater, "smoke_test", AsyncMock(side_effect=[False, True]))
        result = await updater.update_downloaders()
        assert result == updater.Update("restored", before, before)
        download, upgrade_call, uninstall, rollback = [call.args for call in commands.await_args_list]
        assert download[0] == "download" and "--no-deps" in download
        assert upgrade_call[:2] == ("install", "--upgrade")
        assert uninstall == ("uninstall", "-y", "bgutil-ytdlp-pot-provider")
        assert "--no-index" in rollback
        assert rollback[rollback.index("--find-links") + 1] == download[download.index("--dest") + 1]
        assert set(rollback[-2:]) == {"yt-dlp==1.2", "gallery-dl==1.3"}

    asyncio.run(exercise())


def test_rollback_also_restores_changed_dependencies(monkeypatch):
    async def exercise():
        installed = {"yt-dlp": "1.2", "gallery-dl": "1.3", "websockets": "12.0"}
        upgrade = {"yt-dlp": "2.0", "websockets": "15.0", "brotli": "1.1"}
        versions, original, commands = fake_env(monkeypatch, installed, upgrade)
        monkeypatch.setattr(updater, "smoke_test", AsyncMock(side_effect=[False, True]))
        result = await updater.update_downloaders()
        assert result.status == "restored"
        assert versions == original  # the dependency is back too, and the added one is gone
        download = commands.await_args_list[0].args
        assert "websockets==12.0" in download

    asyncio.run(exercise())


def test_update_stops_before_pip_install_when_copy_fails(monkeypatch):
    async def exercise():
        monkeypatch.setattr(updater, "installed_versions", lambda names=None: {"yt-dlp": "1.2"})
        monkeypatch.setattr(updater, "_plan_changes", AsyncMock(return_value={"yt-dlp"}))
        pip = AsyncMock(return_value=False)
        monkeypatch.setattr(updater, "_pip", pip)
        assert (await updater.update_downloaders()).status == "prepare_failed"
        assert pip.await_count == 1 and pip.await_args.args[0] == "download"

    asyncio.run(exercise())


def test_update_stops_when_pip_cannot_plan(monkeypatch):
    async def exercise():
        monkeypatch.setattr(updater, "installed_versions", lambda names=None: {"yt-dlp": "1.2"})
        monkeypatch.setattr(updater, "_plan_changes", AsyncMock(return_value=None))
        pip = AsyncMock(return_value=True)
        monkeypatch.setattr(updater, "_pip", pip)
        assert (await updater.update_downloaders()).status == "prepare_failed"
        pip.assert_not_awaited()

    asyncio.run(exercise())


@pytest.mark.parametrize("status", ["changed", "current", "restored", "restore_failed", "prepare_failed"])
def test_update_handler_only_restarts_after_a_checked_upgrade(monkeypatch, status):
    async def exercise():
        tasks = []
        ctx = NS(
            cfg=NS(admin_ids={5}),
            restart_requested=asyncio.Event(),
            load_user=AsyncMock(return_value=NS(lang="en")),
            send=AsyncMock(return_value=NS(id=10)),
            edit=AsyncMock(return_value=True),
            spawn=lambda coro, _: tasks.append(asyncio.create_task(coro)),
        )
        before = {"yt-dlp": "1.0", "gallery-dl": "1.0"}
        after = {"yt-dlp": "2.0", "gallery-dl": "2.0"}
        monkeypatch.setattr(
            handlers_admin, "update_downloaders", AsyncMock(return_value=updater.Update(status, before, after))
        )
        app = App()
        handlers_admin.register_admin_handlers(app, ctx)
        await app.handlers["update_cmd"](app, NS(chat=NS(id=5), from_user=NS(id=5)))
        await tasks[0]
        assert ctx.restart_requested.is_set() == (status == "changed")
        ctx.edit.assert_awaited_once()

    asyncio.run(exercise())
