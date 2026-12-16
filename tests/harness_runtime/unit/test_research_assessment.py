"""Isolated grading must not promote partial evidence to whole-task scores."""

from hashlib import sha256
import json
from pathlib import Path
import sys

import pytest

from harness import research_evaluation_formal as formal
from harness.contracts import Actor
from harness.research_assessment import pending, project
from harness.research_benchmarks import check_files, SAMPLES


def verdict(result, passed):
    keys = ("suite", "task", "submission_sha256")
    return {key: result[key] for key in keys} | {"passed": passed}


@pytest.mark.parametrize("suite,passed,grading", [
    ("agentabstain", True, "ungraded"), ("dsbench", False, "ungraded"),
    ("pare", False, "failed"), ("tau2", True, "passed"), ("gaia2-cli", None, "ungraded"),
])
def test_scope_and_binding(suite, passed, grading):
    result = formal._receipt(suite) | dict(submission_sha256="a"*64, assessment=pending(suite))
    score = verdict(result, passed)
    for changes in ({"task": "unrelated"}, {"submission_sha256": ""}, {"passed": 1}, {"label": "override"}):
        with pytest.raises(ValueError):
            project(result, score | changes)
    project(result, score)
    assert result["grading"] == grading
    assert result["assessment"]["outcome"] == {True: "passed", False: "failed", None: "pending"}[passed]
    assert (result["judge"] is None) == (grading == "ungraded")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unavailable", "changed", "replayed", "ok"])
async def test_fresh_grading_process(tmp_path, failure):
    suite = "pare"
    output = tmp_path / "trial"
    path = output / "sample" / formal._sample_artifact(suite)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"original")
    (output / "sample.json").write_bytes(b"{}")
    result = formal._receipt(suite) | dict(submission_sha256=sha256(path.read_bytes()).hexdigest())

    class FakeRunner(formal.FormalEvaluationRunner):
        async def _invoke(self, root, folder, stage, args, env, solve_key=None):
            assert solve_key is None and not (env.keys() & formal._CREDENTIAL_NAMES)
            assert stage == "grade" and folder == output and args == ("--suite", suite)
            if failure == "unavailable":
                return 1
            if failure == "changed":
                path.write_bytes(b"other")
            fingerprint = "other" if failure == "replayed" else formal._trial_digest(folder)
            (output / "assessment.json").write_text(json.dumps(verdict(result, False) | {"trial_sha256": fingerprint}))
            return 0

    runner = FakeRunner(environ={"OPENAI_API_KEY": "dummy"})
    if failure in ("changed", "replayed"):
        with pytest.raises(ValueError, match="changed|does not match"):
            await runner._assess(tmp_path, output, suite, result)
        assert result["grading"] == "ungraded"
    else:
        await runner._assess(tmp_path, output, suite, result)
        assert result["grading"] == ("failed" if failure == "ok" else "ungraded")


@pytest.mark.asyncio
@pytest.mark.parametrize(("launcher", "planned", "expected"), [
    (False, True, "pending"), (True, False, "pending"), (True, True, "passed"),
])
async def test_datascibench_only_dispatches_a_supported_planned_grader(tmp_path, monkeypatch,
                                                              launcher, planned, expected):
    from environments.benchmarks.harness_product import isolated_datasci

    suite = "datascibench"
    config = {isolated_datasci.RUNTIME_ENV: "wsl-ubuntu-docker"}
    runner = formal.FormalEvaluationRunner(environ=config)
    monkeypatch.setattr(isolated_datasci, "wsl_launcher", lambda _: (tmp_path / "wsl.exe") if launcher else None)
    artifact = tmp_path / "sample" / formal._sample_artifact(suite)
    artifact.parent.mkdir()
    artifact.write_bytes(b"public solution fixture")
    (tmp_path / "sample.json").write_bytes(b"{}")
    result = formal._receipt(suite) | {"submission_sha256": sha256(artifact.read_bytes()).hexdigest()}
    invocations = []

    async def grade(root, output, stage, args, env):
        invocations.append(stage)
        assert env[isolated_datasci.RUNTIME_ENV] == config[isolated_datasci.RUNTIME_ENV]
        report = verdict(result, True) | {"trial_sha256": formal._trial_digest(output)}
        (output / "assessment.json").write_text(json.dumps(report), encoding="utf-8")
        return 0

    monkeypatch.setattr(runner, "_invoke", grade)
    await runner._assess(tmp_path, tmp_path, suite, result, selected_dependencies=config if planned else {})
    assert invocations == (["grade"] if expected == "passed" else [])
    assert result["assessment"]["outcome"] == expected and result["grading"] == "ungraded"


@pytest.mark.parametrize("case,calls,expected", [(1, 8, 8), (1, True, None), (1, 11, None), (2, 3, None)])
def test_incomplete_solver_only_recovers_usage(tmp_path, case, calls, expected):
    folder = tmp_path / "sample"
    folder.mkdir()
    data = dict(case=case, model_calls=calls, grading="passed", submission_sha256="untrusted")
    (folder / "progress.json").write_text(json.dumps(data))
    result = formal._receipt("miulife")
    formal._recover_attempts(tmp_path, "miulife", result)
    assert result == formal._receipt("miulife") | {"model_calls": expected}


def test_prefix_is_not_full_trajectory(tmp_path):
    folder = tmp_path / "longmemeval-v2"
    spec = SAMPLES[folder.name]
    for name in ("hf/questions.jsonl", "hf/haystacks/lme_v2_small.json", "hf/trajectories-00000000-08388607.prefix"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"test")
    assert check_files(folder, spec) == "partial"

def test_spider_result_does_not_treat_compilation_as_execution():
    result = formal._receipt("spider2") | {"submission_sha256": "a" * 64}
    project(result, verdict(result, True))
    assert result["grading"] == "ungraded" and result["assessment"]["kind"] == "component"
    project(result, verdict(result, True) | {"execution_match": False})
    assert result["grading"] == "failed" and result["assessment"]["kind"] == "task"
    with pytest.raises(ValueError):
        project(result, verdict(result, False) | {"execution_match": True})


def test_interrupted_agent_and_user_share_one_budget(tmp_path):
    suite = "miulife"
    result = formal._receipt(suite)
    (tmp_path / "run.json").write_text(json.dumps(dict(result, max_calls=SAMPLES[suite].calls)))
    (tmp_path / "attempts.txt").write_text(("0" * 64 + "\n") * 3)
    (tmp_path / "sample").mkdir()
    user = tmp_path / "sample/native-user-attempts.txt"
    user.write_text("user\n" * 8)
    formal._recover_attempts(tmp_path, suite, result)
    assert result["model_calls"] is None
    user.write_text("user\n" * 3)
    formal._recover_attempts(tmp_path, suite, result)
    assert result["model_calls"] == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,ready", [("explicit", True), ("bundled", True), ("invalid", False), ("missing", False)])
async def test_csv_grading_runtime_is_grade_only(tmp_path, monkeypatch, mode, ready):
    suite = "agenticdatabench"
    interpreter = str(Path(sys.executable).resolve())
    config = {"explicit": interpreter, "invalid": "wrong/python"}
    environment = {"OPENAI_API_KEY": "dummy"}
    if mode in config:
        environment["DARA_METRIC_PYTHON"] = config[mode]
    runner = formal.FormalEvaluationRunner(environ=environment)
    monkeypatch.setattr(formal, "find_spec", lambda name: name != "scipy" or mode in {"bundled", "invalid"})
    monkeypatch.setattr(runner, "_setup", lambda: (tmp_path, None))
    monkeypatch.setattr(formal, "check_files", lambda *args: "present")
    actor = Actor(scope_id="test", actor_id="demo")
    card = next(row for row in runner.catalog(actor)["benchmarks"] if row["id"] == suite)
    assert card["available"] and card["assessment_kind"] == ("task" if ready else "pending")
    assert interpreter not in str(card)
    solve, problem = runner._dependency(tmp_path, suite)
    assert problem is None and "DARA_METRIC_PYTHON" not in runner._child_environment(str(tmp_path), solve)

    path = tmp_path / "sample" / formal._sample_artifact(suite)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"csv")
    (tmp_path / "sample.json").write_bytes(b"{}")
    result = formal._receipt(suite) | dict(submission_sha256=sha256(path.read_bytes()).hexdigest())

    async def grade(root, folder, stage, args, env):
        assert ready and stage == "grade" and not env.keys() & formal._CREDENTIAL_NAMES
        assert env.get("DARA_METRIC_PYTHON") == config.get(mode)
        record = verdict(result, False) | {"trial_sha256": formal._trial_digest(folder)}
        (folder / "assessment.json").write_text(json.dumps(record))
        return 0

    monkeypatch.setattr(runner, "_invoke", grade)
    await runner._assess(tmp_path, tmp_path, suite, result)
    assert result["grading"] == ("failed" if ready else "ungraded")
    if not ready:
        assert "独立表格评分环境" in result["assessment"]["detail"]
