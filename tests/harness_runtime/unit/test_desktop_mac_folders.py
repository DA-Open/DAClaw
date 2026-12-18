"""Exercise the macOS bridge arguments without opening the user's Finder."""

import asyncio
import os
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from scripts.harness import desktop_local_runtime, local_folder_tree, personal_device_bridge


@pytest.mark.parametrize("answer", ["", "/Users/验收/中文项目/"])
def test_mac_picker_uses_native_dialog_and_keeps_cancel_distinct(monkeypatch, answer):
    monkeypatch.setattr(personal_device_bridge, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(personal_device_bridge, "Path", PurePosixPath)

    def run(args, **options):
        command, option, script = args
        assert (command, option) == ("/usr/bin/osascript", "-e")
        assert "choose folder" in script and 'if errNumber is -128 then return ""' in script
        assert options["check"] and options["timeout"] == 90
        return SimpleNamespace(stdout=(answer + "\n").encode("utf-8"))

    monkeypatch.setattr(personal_device_bridge.subprocess, "run", run)
    assert personal_device_bridge.pick_folder() == (PurePosixPath(answer) if answer else None)


def test_mac_picker_only_normalizes_the_standard_tmp_and_var_aliases(monkeypatch):
    class SystemPath(PurePosixPath):
        targets = {"/tmp": "private/tmp", "/var": "/private/var", "/Documents": "/Other"}

        def is_symlink(self):
            return str(self) in self.targets

        def readlink(self):
            return PurePosixPath(self.targets[str(self)])

    monkeypatch.setattr(personal_device_bridge, "Path", SystemPath)
    normalize = personal_device_bridge._mac_selected_path
    assert normalize(SystemPath("/tmp/中文项目")) == PurePosixPath("/private/tmp/中文项目")
    assert normalize(SystemPath("/var/中文项目")) == PurePosixPath("/private/var/中文项目")
    assert normalize(SystemPath("/Documents/中文项目")) == PurePosixPath("/Documents/中文项目")
    monkeypatch.setitem(SystemPath.targets, "/tmp", "/Redirected")
    assert normalize(SystemPath("/tmp/中文项目")) == PurePosixPath("/tmp/中文项目")


def test_mac_reveal_only_passes_one_validated_absolute_path_to_finder(monkeypatch):
    called = []
    monkeypatch.setattr(local_folder_tree.subprocess, "run", lambda args, **opts: called.append((args, opts)))
    path = PurePosixPath('/Users/验收/项目 $(touch unexpected)')
    local_folder_tree._mac_open_folder(path)
    args, options = called[0]
    assert args == ["/usr/bin/open", "-R", os.fspath(path)]
    assert not options.get("shell") and options["check"] and options["timeout"] == 5


@pytest.mark.asyncio
async def test_mac_desktop_postmaster_binds_loopback_without_public_socket_and_stops(tmp_path, monkeypatch):
    runtime = desktop_local_runtime
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    calls = []
    process = SimpleNamespace(returncode=None)
    database = tmp_path / "本机 数据库"

    async def init_database(bin_dir, folder, password):
        assert folder == tmp_path
        return database

    async def native(bin_dir, command, *args):
        calls.append((command, args))
        return process

    async def connect(dsn, **options):
        assert "@127.0.0.1:" in dsn

        async def close():
            pass

        return SimpleNamespace(close=close)

    async def native_checked(bin_dir, command, *args, timeout):
        calls.append((command, args))
        process.returncode = 0

    async def wait():
        assert process.returncode == 0

    process.wait = wait
    monkeypatch.setattr(runtime, "_init_database", init_database)
    monkeypatch.setattr(runtime, "_native", native)
    monkeypatch.setattr(runtime, "_native_checked", native_checked)
    monkeypatch.setattr(runtime.asyncpg, "connect", connect)
    async with runtime._database(tmp_path.with_name("postgres-bin"), tmp_path, "synthetic", asyncio.Event()):
        command, options = calls[0]
        assert command == "postgres" and options[:4] == ("-D", database, "-h", "127.0.0.1")
        assert "unix_socket_directories=" in options
    assert calls[1] == ("pg_ctl", ("stop", "-D", database, "-m", "fast", "-w", "-t", 10))
