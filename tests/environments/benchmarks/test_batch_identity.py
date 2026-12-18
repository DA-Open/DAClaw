"""A selected second ID must reach both processes, without loosening old probes."""
from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product import sample_grade, sample_run
from harness.evaluation_profile import FORMAL_EFFORT, FORMAL_MODEL
from harness.research_benchmarks import SAMPLES
from harness.research_evaluation_formal import FormalEvaluationRunner


@pytest.mark.asyncio
async def test_batch_child_binds_the_selected_id_to_run_submission_and_assessment(tmp_path, monkeypatch):
    case = "agriculture_07"
    seen = []
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    monkeypatch.setattr(sample_run, "formal_config", lambda: type("NoNetwork", (), {"api_key": lambda: None}))
    monkeypatch.setattr(sample_run, "run_metadata", lambda s, t, c: dict(
        suite=s, task=t, max_calls=c, model=FORMAL_MODEL, reasoning_effort=FORMAL_EFFORT))

    async def solve(suite, bank, out, spec):
        seen.append(("solve", spec.task))
        (out / "product").mkdir(parents=True)
        (out / "product/output.csv").write_bytes(b"count\n1\n")
        return 1, True, "product/output.csv"

    async def grade(suite, bank, artifact, dest, metrics, *, case_id):
        seen.append(("grade", case_id))
        return artifact == b"count\n1\n"

    monkeypatch.setattr(sample_run, "generate", solve)
    monkeypatch.setattr(sample_grade, "assess", grade)
    suite, out = "agenticdatabench", tmp_path / "out"
    await sample_run.run(suite, tmp_path, out, case_id=case)
    for wrong in (None, "agriculture_06"):
        with pytest.raises(ValueError):
            await sample_grade.main(tmp_path, out, suite, case_id=wrong)
    await sample_grade.main(tmp_path, out, suite, case_id=case)
    assert seen == [("solve", case), ("grade", case)]
    for name in ("run", "sample", "assessment"):
        assert json.loads((out / (name + ".json")).read_bytes())["task"] == case
    assert SAMPLES[suite].task == "agriculture_06"


@pytest.mark.asyncio
async def test_no_legacy_fallback_or_unbound_grade(tmp_path, monkeypatch):
    suite, case = "dabstep", "49"
    runner = FormalEvaluationRunner()
    calls = []

    async def invoke(root, out, stage, args, env, key):
        calls.append(stage)
        assert "--case-id=" + case in args and key == "fixture"
        out.mkdir()
        sample = out / "sample"
        sample.mkdir()
        prior = b"{}"
        (sample / "case-5.json").write_bytes(prior)
        meta = dict(suite=suite, task="5", denominator=1, model=FORMAL_MODEL, reasoning_effort=FORMAL_EFFORT,
                    model_calls=1, elapsed_seconds=1, verified=True, evidence="case-5.json",
                    submission_sha256=sha256(prior).hexdigest())
        (out / "sample.json").write_text(json.dumps(meta))
        return 0

    async def authorized_key():
        return "fixture"

    monkeypatch.setattr(runner, "_invoke", invoke)
    monkeypatch.setattr(runner, "_packaged", lambda: True)
    status, _, receipt = await runner.run_selected(
        suite, case, tmp_path, tmp_path / "out", {}, authorized_key, features=None)
    assert calls == ["solve"] and status == "failed" and receipt["task"] == case
    assert receipt["grading"] == "ungraded" and not receipt["submission_sha256"]


@pytest.mark.parametrize("bad", ("", "../source", "x/../file", "/absolute", "1\t2", "x\\y", "2/not-a-number"))
@pytest.mark.asyncio
async def test_malformed_ids_rejected_before_preparing_outputs(tmp_path, bad):
    with pytest.raises(ValueError):
        await sample_run.run("dabstep", tmp_path, tmp_path / "out", case_id=bad)
    assert not (tmp_path / "out").exists()
