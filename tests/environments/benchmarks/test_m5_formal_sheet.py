"""Selected trials preserve workbook deliveries and independently bind the verdict."""

from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product import local_sheet, trial
from harness import research_evaluation_formal as formal


CASE = "Template/01_01"


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return sha256(path.read_bytes()).hexdigest()


def workbook_run(out, *, with_run=True):
    out.mkdir(exist_ok=True)
    result = formal._receipt("sheet") | {"task": CASE}
    (out / "submission.xlsx").write_bytes(b"synthetic workbook")
    proof = trial.ensure_artifact(out, "sheet")
    meta = {key: result[key] for key in ("suite", "task", "model", "reasoning_effort")}
    summary = dict(meta, denominator=1, submission_sha256=proof, model_calls=1, score=None,
                   status="submitted", elapsed_sec=0, steps=[{"status": "delivered", "adapter_calls": 1}])
    if with_run:
        summary["run_sha256"] = write(out / "run.json", dict(meta, max_calls=2))
    write(out / "summary.json", summary)
    return summary


def ungraded(proof):
    return dict(task=CASE, suite="sheet", partition="Template", task_id="01_01",
                graded=False, passed=False, denominator=0, leaderboard=False,
                judge=formal._SHEET_JUDGE, grader_commit=formal._SHEET_GRADER,
                submission_sha256=proof, official_environment=False)


@pytest.mark.asyncio
async def test_dynamic_sheet_keeps_pending_delivery_through_execute(tmp_path, monkeypatch):
    runner = formal.FormalEvaluationRunner()
    out = tmp_path / "result"
    stages = []
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    monkeypatch.setattr(runner, "_packaged", lambda: True)

    async def decide(_root, _output, task):
        assert task == CASE
        return ungraded(trial.ensure_artifact(out, "sheet"))

    async def invoke(root, output, phase, args, env, key=None):
        stages.append(phase)
        assert f"--case-id={CASE}" in args
        if phase == "solve":
            workbook_run(output)
        else:
            assert key is None and not formal._CREDENTIAL_NAMES.intersection(env)
            await trial.grade(root, output, case_id=CASE, expected_suite="sheet")
        return 0

    async def model_key():
        return "offline-fixture"

    monkeypatch.setattr(local_sheet, "grade", decide)
    monkeypatch.setattr(runner, "_invoke", invoke)
    status, reason, result = await runner.run_selected(
        "sheet", CASE, tmp_path, out, {}, model_key, features=None)
    assert (status, reason, stages) == ("completed", None, ["solve", "grade"])
    assert result["denominator"] == 0 and result["grading"] == "ungraded"
    assert result["assessment"]["outcome"] == "pending" and "passed" not in result
    raw = json.loads((out / "grade.json").read_bytes())
    assert raw["graded"] is False and "passed" not in raw
    assert raw["run_sha256"] == sha256((out / "run.json").read_bytes()).hexdigest()
    for wrong in ({"task": "Template/02_04"}, {"denominator": 1}, {"denominator": False},
                  {"grader_commit": "fake"}, {"judge": "fake"}, {"passed": False},
                  {"run_sha256": "0" * 64}, {"submission_sha256": "0" * 64}):
        write(out / "grade.json", raw | wrong)
        with pytest.raises(ValueError):
            formal._grade(out, "sheet", result, case_id=CASE, run_sha256=raw["run_sha256"])
    scored = dict(raw, graded=True, passed=False, denominator=1, recalc_method="upstream host --convert-to")
    write(out / "grade.json", scored)
    projected = formal._grade(out, "sheet", result, case_id=CASE, run_sha256=raw["run_sha256"])
    assert projected["grading"] == "failed" and projected["denominator"] == 1
    write(out / "grade.json", dict(scored, recalc_failed=True))
    with pytest.raises(ValueError):
        formal._grade(out, "sheet", result, case_id=CASE, run_sha256=raw["run_sha256"])


@pytest.mark.asyncio
async def test_independent_worker_rejects_mislabeled_workbook_verdict(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    summary = workbook_run(tmp_path)
    claim = ungraded(summary["submission_sha256"])

    async def fake(*_):
        return claim

    monkeypatch.setattr(local_sheet, "grade", fake)
    for wrong in ({"passed": True}, {"denominator": 1}, {"task_id": "02_04"}, {"judge": "fake"}):
        claim.update(wrong)
        with pytest.raises(ValueError):
            await trial.grade(tmp_path, tmp_path, case_id=CASE)
        claim = ungraded(summary["submission_sha256"])
        assert not (tmp_path / "grade.json").exists()


def test_fixed_sheet_ignores_substituted_task_from_projection(tmp_path):
    claim = ungraded("fixture") | {
        "graded": True, "passed": True, "denominator": 1, "recalc_method": "upstream LibreOffice UNO",
    }
    write(tmp_path / "grade.json", claim)
    with pytest.raises(ValueError):
        formal._grade(tmp_path, "sheet", claim)
    claim["task"] = trial.TASKS["sheet"]
    write(tmp_path / "grade.json", claim)
    assert formal._grade(tmp_path, "sheet", claim)["grading"] == "passed"


def test_selected_trial_rejects_missing_or_changed_run(tmp_path):
    workbook_run(tmp_path, with_run=False)
    with pytest.raises(ValueError):
        formal._submission(tmp_path, "sheet", CASE)
    workbook_run(tmp_path)
    assert formal._submission(tmp_path, "sheet", CASE)[1]["model_calls"] == 1
    (tmp_path / "run.json").write_text("{}")
    with pytest.raises(ValueError):
        formal._submission(tmp_path, "sheet", CASE)


def test_selected_appworld_action_binds_the_same_run_configuration(tmp_path):
    suite, case = "appworld", "synthetic_task"
    meta = {key: value for key, value in formal._receipt(suite).items()
            if key in {"suite", "model", "reasoning_effort"}}
    meta.update(task=case, max_calls=formal.SELECTED_APPWORLD_CALLS)
    fingerprint = write(tmp_path / "run.json", meta)
    (tmp_path / "submission.json").write_text("{}")
    receipt = dict(meta, denominator=1, status="submitted", score=None, model_calls=1, elapsed_sec=0,
                   submission_sha256=trial.ensure_artifact(tmp_path, suite), run_sha256=fingerprint,
                   steps=[{"name": "query", "adapter_calls": 1}, {"name": "finish", "adapter_calls": 0}])
    write(tmp_path / "summary.json", receipt)
    assert formal._submission(tmp_path, suite, case)[1]["model_calls"] == 1
    write(tmp_path / "summary.json", dict(receipt, run_sha256="0" * 64))
    with pytest.raises(ValueError):
        formal._submission(tmp_path, suite, case)


def test_selected_sample_requires_run_and_fixed_history_still_loads(tmp_path):
    suite = "agenticdatabench"
    case = "synthetic_second"
    evidence = "product/output.csv"
    artifact = tmp_path / "sample" / evidence
    artifact.parent.mkdir(parents=True)
    artifact.write_text("count\n1\n")
    fixed = formal._receipt(suite)
    meta = {key: fixed[key] for key in ("suite", "task", "model", "reasoning_effort")}
    receipt = dict(meta, denominator=1, model_calls=1, elapsed_seconds=1, verified=True, evidence=evidence,
                   submission_sha256=sha256(artifact.read_bytes()).hexdigest())
    path = tmp_path / "sample.json"
    write(path, receipt)
    assert formal._sample_receipt(tmp_path, suite, fixed)[0] == "completed"
    selected = formal._receipt(suite) | {"task": case}
    write(path, dict(receipt, task=case))
    with pytest.raises(ValueError):
        formal._sample_receipt(tmp_path, suite, selected, case)
    run = dict(meta, task=case, max_calls=formal.SAMPLES[suite].calls)
    write(path, dict(receipt, task=case, run_sha256=write(tmp_path / "run.json", run)))
    assert formal._sample_receipt(tmp_path, suite, selected, case)[0] == "completed"
    write(tmp_path / "run.json", dict(run, task=fixed["task"]))
    with pytest.raises(ValueError):
        formal._sample_receipt(tmp_path, suite, selected, case)
