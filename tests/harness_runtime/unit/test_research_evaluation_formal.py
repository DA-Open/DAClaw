"""Test formal process isolation using a fixture with no network client."""

import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from harness import research_evaluation_formal as formal
from harness.contracts import Actor


_ACTOR = Actor(scope_id="only-scope", actor_id="only-actor")
_TRIAL = '''
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument("--root", type=Path)
parser.add_argument("--output", type=Path)
actions = parser.add_subparsers(dest="action", required=True)
solve = actions.add_parser("solve")
solve.add_argument("--suite", required=True)
solve.add_argument("--formal-gpt", action="store_true", required=True)
actions.add_parser("grade")
args = parser.parse_args()
mode = (args.root / "fixture-mode").read_text()
assert args.output.parent == args.root / "runs"
assert "OPENAI_OFFICIAL_KEY" not in os.environ
assert "OPENAI_BASE_URL" not in os.environ
assert "DARA_EVAL_FORMAL_ACTORS" not in os.environ
assert "GITHUB_TOKEN" not in os.environ
assert os.environ["PYTHONPATH"].split(os.pathsep) == [str(Path.cwd() / "src"), str(Path.cwd())]
assert Path.home() == Path(os.environ["HOME"]) == Path(os.environ["TEMP"])

if args.action == "solve":
    assert "DARA_EVAL_MANAGED_GRADE" not in os.environ
    assert os.environ["OPENAI_API_KEY"] == "synthetic-selected-key"
    assert "workspace_wait" not in json.loads(os.environ["DARA_EVAL_PRODUCT_FEATURES"])["flags"]
    git = Path(os.environ["DARA_EVAL_GIT"])
    assert git.is_absolute() and git.resolve() == git
    args.output.mkdir(exist_ok=False)
    (args.output / "solve-home").write_text(str(Path.home()))
    if mode == "hang":
        descendant = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        (args.output / "pids").write_text(json.dumps([os.getpid(), descendant.pid]))
        time.sleep(120)
    suite = args.suite
    artifact = args.output / ("submission.json" if suite == "appworld" else "submission.xlsx")
    artifact.write_bytes(b"synthetic submission")
    proof = sha256(artifact.read_bytes()).hexdigest()
    summary = dict(denominator=1, suite=suite, task={"appworld":"82e2fac_1", "sheet":"Template/11_02"}[suite],
                   model="gpt-6.2-sol", reasoning_effort="low", status="submitted", model_calls=1, score=None, elapsed_sec=1,
                   steps=[dict(adapter_calls=1, status="delivered", internal_path=str(args.output))],
                   submission_sha256=proof)
    if mode == "overbudget":
        summary["model_calls"] = 3
    if mode == "wrong-model":
        summary["model"] = "different-model"
    if mode == "bad-solve-hash":
        summary["submission_sha256"] = "0" * 64
    (args.output / "summary.json").write_text(json.dumps(summary))
    if mode == "premature-grade":
        (args.output / "grade.json").touch()
    if mode == "solve-nonzero":
        sys.exit(7)
else:
    if os.name == "posix":
        assert os.environ["DARA_EVAL_MANAGED_GRADE"] == "1"
    else:
        assert "DARA_EVAL_MANAGED_GRADE" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ
    assert "DARA_EVAL_GIT" not in os.environ
    assert "DARA_EVAL_PRODUCT_FEATURES" not in os.environ
    assert str(Path.home()) != (args.output / "solve-home").read_text()
    assert not Path((args.output / "solve-home").read_text()).exists()
    (args.output / "grade-started").touch()
    summary = json.loads((args.output / "summary.json").read_text())
    suite = summary["suite"]
    if suite == "appworld":
        grade = dict(judge="appworld.evaluator.evaluate_task", criteria=3, passed_criteria=3)
    else:
        grade = dict(judge="SpreadsheetBench 2 Verified (pinned upstream evaluator)", graded=True,
                     official_environment=False, recalc_method="upstream host --convert-to",
                     grader_commit="3f71185636520f659f1edf303bd1b4d5451bb46b")
    grade.update(suite=suite, task=summary["task"], denominator=1, leaderboard=False, passed=True,
                 submission_sha256=summary["submission_sha256"], secret="raw grader details")
    if mode == "scored-failure":
        grade["passed"] = False
    if mode == "invalid-judge":
        grade["judge"] = "pay-key-canary"
    if mode == "bad-grade-hash":
        grade["submission_sha256"] = "0" * 64
    if mode == "wrong-grade-task":
        grade["task"] = "extra-task"
    if mode == "string-pass":
        grade["passed"] = "true"
    if mode == "no-grade":
        grade["graded"] = False
    (args.output / "grade.json").write_text(json.dumps(grade))
    if mode == "artifact-changed":
        artifact = args.output / ("submission.json" if suite == "appworld" else "submission.xlsx")
        artifact.write_bytes(b"substituted")
    if mode == "summary-changed":
        (args.output / "summary.json").write_text("{}")
    if mode == "grade-nonzero":
        sys.exit(9)
'''


@pytest.fixture
def install_formal(tmp_path):
    repo, root = tmp_path / "fake repository", tmp_path / "fake data"
    module = repo.joinpath(*formal._MODULE.split(".")).with_suffix(".py")
    module.parent.mkdir(parents=True)
    module.write_text(_TRIAL, encoding="utf-8")
    for name in ("spreadsheet/case.json", "spreadsheet/input.xlsx", "spreadsheet/verified.zip",
                 "sheet-grader/evaluation/evaluation.py", "sheet-grader/evaluation/recalc.py",
                 "sheet-grader/evaluation/open_spreadsheet.py", "sheet-grader/evaluation/root_failures.py",
                 "sheet-grader/evaluation/datatables.py", "sheet-grader/harbor/oracle/apply_edits.py",
                 "appworld/data/datasets/train.txt", "appworld/data/tasks/82e2fac_1/specs.json"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    office = root / ("soffice.com" if os.name == "nt" else "soffice")
    office.touch(mode=0o700)
    if sys.platform.startswith("linux"):
        office.with_name("python").touch(mode=0o700)
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR") if name in os.environ}
    env.update(DARA_EVAL_ROOT=str(root), DARA_EVAL_SOFFICE=str(office), DARA_EVAL_FORMAL_ENABLED="1",
               DARA_EVAL_FORMAL_ACTORS=json.dumps([_ACTOR.model_dump()]),
               DARA_EVAL_FORMAL_KEY_ENV="OPENAI_OFFICIAL_KEY", OPENAI_OFFICIAL_KEY="synthetic-selected-key",
               OPENAI_API_KEY="synthetic-unselected-key", OPENAI_BASE_URL="https://unused.invalid",
               GITHUB_TOKEN="synthetic-unrelated-key",
               DARA_APPWORLD_PYTHON="/opt/fake/bin/python" if os.name == "nt" else sys.executable)
    (root / "fixture-mode").write_text("pass", encoding="utf-8")
    return formal.FormalEvaluationRunner(repo_root=repo, environ=env), root, env


def test_catalog_enforces_operator_and_configuration(install_formal):
    runner, root, env = install_formal
    catalog = runner.catalog(_ACTOR)
    assert runner.configured() and runner.authorized(_ACTOR) and runner.limit() == 2
    assert catalog["mode"] == "formal" and catalog["enabled"] is True and catalog["max_model_calls"] == 2
    assert {card["id"]: card["task"] for card in catalog["cards"]} == {
        "appworld": "82e2fac_1", "sheet": "Template/11_02",
    }
    assert runner.catalog(Actor(scope_id="different-scope", actor_id=_ACTOR.actor_id))["enabled"] is False
    assert runner.catalog(Actor(scope_id=_ACTOR.scope_id, actor_id="different-actor"))["enabled"] is False
    assert "synthetic-selected-key" not in str(catalog)
    del env["OPENAI_OFFICIAL_KEY"]
    assert not runner.configured() and not runner.catalog(_ACTOR)["enabled"]
    env["DARA_EVAL_FORMAL_KEY_ENV"] = "GITHUB_TOKEN"
    assert not runner.configured() and not runner.catalog(_ACTOR)["enabled"]
    env["DARA_EVAL_FORMAL_KEY_ENV"] = "OPENAI_API_KEY"
    env["DARA_EVAL_FORMAL_MAX_RUNS"] = "20"
    assert runner.limit() == 20 and runner.configured()
    for value in ("0", "21", "-10", "2.0", "false", "1000000"):
        env["DARA_EVAL_FORMAL_MAX_RUNS"] = value
        assert runner.limit() == 0 and not runner.configured()
    del env["DARA_EVAL_FORMAL_MAX_RUNS"]
    env["DARA_EVAL_FORMAL_ACTORS"] = '[{"scope_id":"only-scope","actor_id":"only-actor","actor_id":"different"}]'
    assert not runner.configured() and not runner.authorized(_ACTOR)
    env["DARA_EVAL_FORMAL_ACTORS"] = json.dumps([_ACTOR.model_dump()])
    del env["DARA_EVAL_FORMAL_ENABLED"]
    assert not runner.configured() and not runner.catalog(_ACTOR)["enabled"]
    assert not (root / "runs").exists()


@pytest.mark.asyncio
async def test_linux_without_executable_uno_python_cannot_start_paid_sheet(install_formal, monkeypatch):
    runner, root, env = install_formal
    monkeypatch.setattr(formal, "sys", SimpleNamespace(platform="linux"))
    office = Path(env["DARA_EVAL_SOFFICE"])
    python = office.with_name("python")
    python.unlink(missing_ok=True)

    async def no_spawn(*args, **kwargs):
        pytest.fail("an incomplete LibreOffice installation must not start a paid process")

    monkeypatch.setattr(runner, "_invoke", no_spawn)

    def sheet():
        return next(card for card in runner.catalog(_ACTOR)["cards"] if card["id"] == "sheet")

    assert not sheet()["available"] and "UNO Python" in sheet()["reason"]
    python.touch(mode=0o600)
    if os.name == "nt":
        access = os.access
        monkeypatch.setattr(formal.os, "access", lambda path, mode: path != python and access(path, mode))
    assert not sheet()["available"]
    status, reason, receipt = await runner.run("sheet", _ACTOR)
    assert status == "failed" and "UNO Python" in reason and receipt["grading"] == "ungraded"
    assert not (root / "runs").exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="native Linux launcher symlinks")
def test_linux_soffice_link_resolves_to_its_program_directory(install_formal):
    runner, root, env = install_formal
    program = root / "libreoffice" / "program"
    program.mkdir(parents=True)
    office = program / "soffice"
    link = Path(env["DARA_EVAL_SOFFICE"])
    link.replace(office)
    link.symlink_to(office)
    office.with_name("python").touch(mode=0o700)
    dependencies, reason = runner._dependency(root, "sheet")
    assert reason is None
    assert dependencies == {"DARA_EVAL_SOFFICE": str(office.resolve())}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_name, stage, expected", [
    ("posix", "grade", "1"), ("posix", "solve", None), ("nt", "grade", None),
])
async def test_managed_grade_flag_is_only_sent_to_posix_grade(
    install_formal, monkeypatch, platform_name, stage, expected,
):
    runner, root, _ = install_formal
    monkeypatch.setattr(formal, "os", SimpleNamespace(name=platform_name))
    environment = {"HOME": "fixture"}

    async def wait():
        return 0

    async def spawn(*args, **options):
        assert options["env"].get("DARA_EVAL_MANAGED_GRADE") == expected
        assert options["start_new_session"] is (platform_name == "posix")
        return SimpleNamespace(wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await runner._invoke(root, root / "output", stage, (), environment) == 0
    assert environment == {"HOME": "fixture"}


@pytest.mark.asyncio
async def test_missing_git_or_unregistered_suite_never_dispatches(install_formal, monkeypatch):
    runner, root, _ = install_formal
    with pytest.raises(ValueError, match="未登记"):
        await runner.run("--formal-gpt", _ACTOR)
    monkeypatch.setattr(formal.shutil, "which", lambda _: None)
    assert not runner.configured() and "Git" in runner.catalog(_ACTOR)["reason"]
    state, problem, receipt = await runner.run("sheet", _ACTOR)
    assert state == "failed" and "Git" in problem and receipt["grading"] == "ungraded"
    assert not (root / "runs").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["appworld", "sheet"])
async def test_real_subprocess_contract_and_structured_projection(install_formal, suite):
    runner, root, env = install_formal
    if suite == "appworld":
        env.update(DARA_EVAL_FORMAL_KEY_ENV="OPENAI_API_KEY", OPENAI_API_KEY="synthetic-selected-key",
                   OPENAI_OFFICIAL_KEY="synthetic-unselected-key")
    if not next(card for card in runner.catalog(_ACTOR)["cards"] if card["id"] == suite)["available"]:
        pytest.skip("native WSL launcher unavailable")
    state, problem, result = await runner.run(suite, _ACTOR)
    assert state == "completed" and problem is None
    assert result.keys() == formal._receipt(suite).keys()
    assert result["suite"] == suite and result["grading"] == "passed" and result["model_calls"] == 1
    assert result["submission_sha256"] and result["judge"]
    assert "raw grader details" not in str(result) and str(root) not in str(result)
    assert len(list((root / "runs").glob("formal-*/grade.json"))) == 1
    assert not any((root / "runs").glob(".formal-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["solve-nonzero", "overbudget", "wrong-model", "bad-solve-hash", "premature-grade"])
async def test_invalid_solve_never_starts_grading(install_formal, mode):
    runner, root, _ = install_formal
    (root / "fixture-mode").write_text(mode)
    state, _, result = await runner.run("sheet", _ACTOR)
    assert state == "failed" and result["grading"] == "ungraded"
    assert not list((root / "runs").glob("formal-*/grade-started"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["invalid-judge", "bad-grade-hash", "wrong-grade-task", "string-pass", "no-grade",
                                  "artifact-changed", "summary-changed", "grade-nonzero"])
async def test_invalid_grade_keeps_verified_solve_ungraded(install_formal, mode):
    runner, root, _ = install_formal
    (root / "fixture-mode").write_text(mode)
    state, problem, result = await runner.run("sheet", _ACTOR)
    assert state == "failed" and problem
    assert result["grading"] == "ungraded" and result["model_calls"] == 1
    assert result["submission_sha256"] and result["judge"] is None and "pay-key-canary" not in str(result)
    assert len(list((root / "runs").glob("formal-*/grade-started"))) == 1


@pytest.mark.asyncio
async def test_scored_failure_is_still_completed(install_formal):
    runner, root, _ = install_formal
    (root / "fixture-mode").write_text("scored-failure")
    state, problem, result = await runner.run("sheet", _ACTOR)
    assert state == "completed" and problem is None and result["grading"] == "failed"
    assert result["official_environment"] is False and result["recalc_method"] == "upstream host --convert-to"


@pytest.mark.asyncio
async def test_revocation_between_planning_and_spawn_does_not_dispatch(install_formal, monkeypatch):
    runner, root, env = install_formal
    make_env = runner._child_environment

    def revoke_at_launch(home, dependencies):
        env["DARA_EVAL_FORMAL_ACTORS"] = "[]"
        return make_env(home, dependencies)

    monkeypatch.setattr(runner, "_child_environment", revoke_at_launch)
    state, problem, result = await runner.run("sheet", _ACTOR)
    assert state == "failed" and "撤销" in problem and result["grading"] == "ungraded"
    assert not list((root / "runs").glob("formal-*"))


def _is_running(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: that PID has exited
                return False
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise ctypes.WinError(ctypes.get_last_error())
            return code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt" and not Path("/proc/self/stat").exists(), reason="process liveness probe")
@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
async def test_kills_process_tree_without_passing_credential_to_cleanup(install_formal, monkeypatch, interrupt):
    runner, root, _ = install_formal
    (root / "fixture-mode").write_text("hang")
    real_spawn = asyncio.create_subprocess_exec
    cleanup_environment = []

    async def observe(*args, **options):
        if Path(args[0]).name.lower() == "taskkill.exe":
            cleanup_environment.append(options["env"])
        return await real_spawn(*args, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    monkeypatch.setattr(formal, "_TIMEOUT", 3)
    running = asyncio.create_task(runner.run("sheet", _ACTOR))
    try:
        async with asyncio.timeout(5):
            while not (markers := list((root / "runs").glob("formal-*/pids"))):
                assert not running.done()
                await asyncio.sleep(0.02)
            pids = json.loads(markers[0].read_text())
        assert all(_is_running(pid) for pid in pids)
        if interrupt == "cancel":
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        else:
            state, _, result = await running
            assert state == "timed_out" and result["grading"] == "ungraded"
        async with asyncio.timeout(5):
            while any(_is_running(pid) for pid in pids):
                await asyncio.sleep(0.02)
        if os.name == "nt":
            assert len(cleanup_environment) == 1
            assert not cleanup_environment[0].keys() & formal._CREDENTIAL_NAMES
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
