import asyncio
import json
import subprocess
import sys

import pytest

from harness.tools import local_process
from harness.tools.connectors import data_profile, data_sql


@pytest.mark.parametrize("module", ["data_sql", "data_profile"])
def test_data_child_avoids_unrelated_connector_dependencies(module, tmp_path):
    probe = """
import importlib
import sys

unrelated = {"httpx", "sqlalchemy"}
assert not unrelated.intersection(sys.modules)
importlib.import_module("harness.tools.connectors." + sys.argv[1])
loaded = sorted(unrelated.intersection(sys.modules))
assert not loaded, loaded
"""
    result = subprocess.run(
        [sys.executable, "-B", "-s", "-c", probe, module],
        cwd=tmp_path, env=local_process._environment(), capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_duckdb_progress_does_not_corrupt_worker_stdout(tmp_path):
    probe = """
import json
from harness.tools.connectors.data import open_readonly

with open_readonly([]) as con:
    # Trigger the slow-query display immediately, without a timing dependency.
    con.execute("SET progress_bar_time = 0")
    print(json.dumps(con.execute("SELECT sum(i) FROM range(5) t(i)").fetchone()))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-s", "-c", probe],
        cwd=tmp_path, env=local_process._environment(), capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [10]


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
    monkeypatch.setenv("ARROW_DEFAULT_MEMORY_POOL", "untrusted")
    spawn = asyncio.create_subprocess_exec

    async def inspect(executable, *args, **kwargs):
        assert args == ("-B", "-s", "-m", "harness.tools.connectors.data_profile")
        assert executable == sys.executable
        probe = """
import json
import os
import sys

sys.stdin.buffer.readline()
print(json.dumps({"environment": dict(os.environ), "no_user_site": sys.flags.no_user_site}))
"""
        return await spawn(executable, *args[:2], "-c", probe, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", inspect)
    observed = await data_profile._profile_dataset(tmp_path / "sales.csv")
    inherited = observed["environment"]
    assert "DARAOS_HARNESS_DATABASE_DSN" not in inherited and "OPENAI_API_KEY" not in inherited
    assert str(tmp_path) not in inherited["PYTHONPATH"]
    assert inherited["PYTHONNOUSERSITE"] == "1"
    assert inherited.get("ARROW_DEFAULT_MEMORY_POOL") == ("system" if sys.platform == "linux" else None)
    assert observed["no_user_site"] == 1


@pytest.mark.asyncio
async def test_local_module_does_not_write_bytecode_to_its_source_tree(monkeypatch, tmp_path):
    source = tmp_path / "installed-source"
    source.mkdir()
    monkeypatch.setattr(local_process, "__file__", str(source / "harness/tools/local_process.py"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    (source / "fixture_dependency.py").write_text("VALUE = 73\n", encoding="utf-8")
    (source / "fixture_worker.py").write_text(
        "import json, sys\n"
        "from fixture_dependency import VALUE\n"
        "request = json.loads(sys.stdin.buffer.readline())\n"
        "print(json.dumps({'value': VALUE, 'input': request['value']}))\n",
        encoding="utf-8",
    )
    result = await local_process.run_local_module("fixture_worker", {"value": 4}, timeout=5, prefix="test-pyc-")
    assert result == {"value": 73, "input": 4}
    assert not list(source.rglob("*.pyc"))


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
