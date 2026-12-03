import asyncio
import sys

import pytest

from harness.tools import local_process
from harness.tools.connectors import data_profile, data_sql


def test_missing_seccomp_dependency_is_named(monkeypatch):
    def missing(name):
        assert name == "libseccomp.so.2"
        raise OSError("shared object was not found")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(local_process.ctypes, "CDLL", missing)
    with pytest.raises(OSError, match="libseccomp2"):
        data_sql.disable_network()


@pytest.mark.asyncio
async def test_profile_child_receives_only_trusted_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("DARAOS_HARNESS_DATABASE_DSN", "fixture-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-secret")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    spawn = asyncio.create_subprocess_exec

    async def inspect(executable, *args, **kwargs):
        assert args == ("-m", "harness.tools.connectors.data_profile")
        assert executable == sys.executable
        return await spawn(executable, "-c", "import json, os, sys; sys.stdin.buffer.readline(); print(json.dumps(dict(os.environ)))", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", inspect)
    inherited = await data_profile._profile_dataset(tmp_path / "sales.csv")
    assert "DARAOS_HARNESS_DATABASE_DSN" not in inherited and "OPENAI_API_KEY" not in inherited
    assert str(tmp_path) not in inherited["PYTHONPATH"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_local_process_exits_before_interrupt_returns(monkeypatch, interrupt):
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    process = None

    async def sleeping(executable, *args, **kwargs):
        nonlocal process
        process = await spawn(executable, "-c", "import time; time.sleep(60)", **kwargs)
        started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", sleeping)
    running = asyncio.create_task(local_process.run_local_module("fixture", {}, timeout=0.4, prefix="test-local-"))
    await asyncio.wait_for(started.wait(), 5)
    if interrupt == "cancel":
        running.cancel()
    with pytest.raises(asyncio.CancelledError if interrupt == "cancel" else TimeoutError):
        await running
    assert process.returncode is not None
