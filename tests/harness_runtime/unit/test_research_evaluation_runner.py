import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness import research_evaluation_runner as evaluation


_WORKBENCH = '''
import argparse
import json
import os
from pathlib import Path
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument("command", choices=["run"])
parser.add_argument("--root", required=True, type=Path)
parser.add_argument("--output", required=True, type=Path)
parser.add_argument("--cases", required=True, nargs="+")
args = parser.parse_args()
assert args.output.parent == args.root / "runs"
assert args.output.is_dir() and not any(args.output.iterdir())
assert os.environ["PYTHONPATH"].split(os.pathsep) == [str(Path.cwd() / "src"), str(Path.cwd())]
assert "DARA_EVAL_TEST_CANARY" not in os.environ
assert "local_devices" not in json.loads(os.environ["DARA_EVAL_PRODUCT_FEATURES"])["flags"]
assert "DARA_EVAL_ROOT" not in os.environ
assert ("DARA_EVAL_SOFFICE" in os.environ) == ("sheet" in args.cases)
child_home = Path.home()
assert child_home == Path(os.environ["HOME"]) == Path(os.environ["USERPROFILE"])
assert child_home.parent == args.output.parent and child_home != args.output
assert Path(os.environ["TEMP"]) == child_home
mode = (args.root / "mode").read_text()
if mode == "nonzero":
    print("local diagnostic with DARA-secret-canary", file=sys.stderr)
    sys.exit(5)
if mode == "hang":
    (args.root / "started").touch()
    time.sleep(45)
rows = []
for case in reversed(args.cases):
    rows.append(dict(id=case, status="delivered", verified=True, elapsed_ms=25, model_calls=1,
                     tool_actions=2, sha256="a" * 64, trace=[f"评测目录 {args.root.as_posix()}"],
                     detail=f"结果目录 {args.output}", extra="raw case data"))
if mode == "oversized":
    (args.output / "summary.json").write_bytes(b" " * 100_000)
    sys.exit()
if mode == "ids":
    rows[0]["id"] = "sheet"
if mode == "unverified_delivery_type":
    rows[0]["verified"] = "true"
result = dict(denominator=len(rows), official_judge=mode == "judge", model="scripted", cases=rows,
              extra="raw workbench metadata")
(args.output / "summary.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
'''


@pytest.fixture
def install_workbench(tmp_path, monkeypatch):
    repo = tmp_path / "repo with spaces"
    target = repo / "environments" / "benchmarks" / "harness_product" / "workbench.py"
    target.parent.mkdir(parents=True)
    target.write_text(_WORKBENCH, encoding="utf-8")
    root = tmp_path / "offline root"
    root.mkdir()
    (root / "mode").write_text("ok")
    monkeypatch.setenv("DARA_EVAL_ROOT", str(root))
    monkeypatch.setenv("DARA_EVAL_TEST_CANARY", "never inherits")
    monkeypatch.delenv("DARA_EVAL_SOFFICE", raising=False)
    return repo, root


def test_catalog_reports_disabled_and_checks_sheet_configuration(install_workbench, monkeypatch):
    repo, root = install_workbench
    runner = evaluation.EvaluationRunner(repo_root=repo)
    assert runner.catalog()["enabled"] is True
    cards = {card["id"]: card for card in runner.catalog()["cards"]}
    assert {card_id for card_id, card in cards.items() if card["available"]} == {"data", "memory", "events", "replan"}
    assert cards["sheet"]["reason"]
    assert not (root / "runs").exists()

    sheet = root / "spreadsheet" / "case.json"
    sheet.parent.mkdir()
    sheet.write_bytes(b"{}")
    exe = root / ("soffice.com" if os.name == "nt" else "soffice")
    exe.touch(mode=0o700)
    monkeypatch.setenv("DARA_EVAL_SOFFICE", str(exe))
    assert not evaluation.EvaluationRunner(repo_root=repo).catalog()["cards"][2]["available"]
    (sheet.parent / "input.xlsx").touch()
    assert all(card["available"] for card in evaluation.EvaluationRunner(repo_root=repo).catalog()["cards"])
    assert not evaluation.EvaluationRunner(repo_root=root).catalog()["enabled"]
    monkeypatch.delenv("DARA_EVAL_ROOT")
    disabled = evaluation.EvaluationRunner(repo_root=repo).catalog()
    assert not disabled["enabled"] and disabled["reason"]
    assert not any(card["available"] for card in disabled["cards"])


def test_office_lookup_rechecks_the_resolved_file_name(tmp_path, monkeypatch):
    rejected = tmp_path / "soffice.exe"
    rejected.touch(mode=0o700)
    monkeypatch.setattr(evaluation.shutil, "which", lambda _: str(rejected))
    assert evaluation._office("soffice") is None

    accepted = tmp_path / "soffice.com"
    accepted.touch(mode=0o700)
    monkeypatch.setattr(evaluation.shutil, "which", lambda _: str(accepted))
    assert evaluation._office("soffice") == accepted


@pytest.mark.asyncio
@pytest.mark.windows_process
@pytest.mark.skipif(os.name != "nt", reason="Windows process termination race")
async def test_windows_stop_reaps_child_after_termination_race(monkeypatch):
    child = SimpleNamespace(pid=123, returncode=None, wait=AsyncMock(side_effect=[TimeoutError, 0]),
                            kill=Mock(side_effect=PermissionError))
    terminator = SimpleNamespace(wait=AsyncMock(return_value=0))
    spawn = AsyncMock(return_value=terminator)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await evaluation._stop(child, {"SYSTEMROOT": r"C:\Windows"})
    terminator.wait.assert_awaited_once()
    child.kill.assert_called_once()
    assert child.wait.await_count == 2


@pytest.mark.asyncio
async def test_real_subprocess_isolates_environment_and_projects_receipt(install_workbench):
    repo, root = install_workbench
    result = await evaluation.EvaluationRunner(repo_root=repo).run(["data", "replan"])
    assert result["official_judge"] is False and result["model"] == "scripted" and result["denominator"] == 2
    assert [case["id"] for case in result["cases"]] == ["data", "replan"]
    assert result["cases"][0]["sha256"] == "a" * 64
    assert result["cases"][0]["trace"] == ["评测目录 [本地路径]"]
    assert result["cases"][0]["detail"] == "结果目录 [本地路径]"
    assert "extra" not in result and all("extra" not in case for case in result["cases"])
    stored = list((root / "runs").glob("eval-*/summary.json"))
    assert len(stored) == 1 and json.loads(stored[0].read_text(encoding="utf-8"))["extra"]
    assert not list(repo.rglob("*.pyc"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["judge", "ids", "unverified_delivery_type", "oversized", "nonzero"])
async def test_untrusted_receipt_or_child_failure_is_safe(install_workbench, mode):
    repo, root = install_workbench
    (root / "mode").write_text(mode)
    with pytest.raises(evaluation.EvaluationFailure) as error:
        await evaluation.EvaluationRunner(repo_root=repo).run(["events"])
    assert str(error.value) == ("离线验证执行失败，请稍后重试。" if mode == "nonzero" else "离线验证回执缺失或格式有误。")


@pytest.mark.asyncio
async def test_cancellation_and_timeout_reap_child(install_workbench, monkeypatch):
    repo, root = install_workbench
    (root / "mode").write_text("hang")
    spawn = asyncio.create_subprocess_exec
    children = []

    async def record(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        if args[0] == evaluation.sys.executable:
            children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    runner = evaluation.EvaluationRunner(repo_root=repo)
    task = asyncio.create_task(runner.run(["events"]))
    try:
        async with asyncio.timeout(10):
            while not (root / "started").exists():
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(children) == 1 and children[0].returncode is not None

    monkeypatch.setattr(evaluation, "_TIMEOUT", 0.1)
    with pytest.raises(evaluation.EvaluationTimeout):
        await runner.run(["events"])
    assert len(children) == 2 and children[1].returncode is not None


@pytest.mark.asyncio
async def test_invalid_card_fails_before_spawn(install_workbench):
    repo, root = install_workbench
    runner = evaluation.EvaluationRunner(repo_root=repo)
    for cards in (["events", "events"], ["--root"], [], ["data", "memory", "events"]):
        with pytest.raises(evaluation.EvaluationFailure, match="请选择"):
            await runner.run(cards)
    assert not (root / "runs").exists()


@pytest.mark.asyncio
async def test_escaping_output_fails_before_spawn(install_workbench, tmp_path):
    repo, root = install_workbench
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "runs").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating directory symlinks is unavailable")
    with pytest.raises(evaluation.EvaluationFailure, match="执行失败"):
        await evaluation.EvaluationRunner(repo_root=repo).run(["events"])
    assert list(outside.iterdir()) == []
