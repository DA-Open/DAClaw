from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import miulife, sample_run
from harness import research_evaluation_formal as formal
from harness.evaluation_profile import FORMAL_EFFORT, FORMAL_MODEL
from harness.research_benchmarks import selected_sample


def native_report(case, *, task=None, calls=2):
    return dict(suite="miulife", task=str(case) if task is None else task, case=case,
                status="submitted", completed=True, submission_sha256="a" * 64, model_calls=calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "returned", "verified"), [(None, 1, True), ("6", 6, True), ("7", 9, False)])
async def test_solve_requires_bound_miulife_case(tmp_path, monkeypatch, requested, returned, verified):
    spec = selected_sample("miulife", requested)
    config = SimpleNamespace(base_url="https://api.openai.com/v1", api_key=lambda: "synthetic-only")
    monkeypatch.setattr(sample_run, "formal_config", lambda: config)
    monkeypatch.setattr(sample_run, "run_metadata", lambda suite, task, limit: {
        "suite": suite, "task": task, "max_calls": limit,
        "model": FORMAL_MODEL, "reasoning_effort": FORMAL_EFFORT,
    })

    async def run_variant(archive, out, case, max_calls, **options):
        assert (case, max_calls) == (int(spec.task), 10)
        report = native_report(returned)
        out.mkdir()
        (out / "run.json").write_text(json.dumps(report), encoding="utf-8")
        return report

    monkeypatch.setattr(miulife, "run_variant", run_variant)
    output = tmp_path / "out"
    await sample_run.run("miulife", tmp_path, output, case_id=requested)
    info = json.loads((output / "sample.json").read_bytes())
    assert info["task"] == spec.task
    assert info["verified"] is verified
    assert bool(info["submission_sha256"]) is verified
    assert info["model_calls"] == 2
    assert (output / "sample/run.json").is_file()


@pytest.mark.parametrize(("selected", "report", "accepted"), [
    (None, native_report(1), True),
    ("6", native_report(6), True),
    ("7", native_report(9), False),
    ("7", native_report(7, task="9"), False),
    ("1", native_report(True, task="1"), False),
    ("7", native_report(7, calls=3), False),
])
def test_receiver_checks_native_report_even_with_valid_outer_digest(tmp_path, selected, report, accepted):
    spec = selected_sample("miulife", selected)
    result = formal._receipt("miulife") | {"task": spec.task}
    meta = json.dumps(dict(result, max_calls=spec.calls)).encode()
    (tmp_path / "run.json").write_bytes(meta)
    (tmp_path / "sample").mkdir()
    native = json.dumps(report).encode()
    (tmp_path / "sample/run.json").write_bytes(native)
    envelope = dict(result, model_calls=2, elapsed_seconds=0.1, verified=True, evidence="run.json",
                    run_sha256=sha256(meta).hexdigest(), submission_sha256=sha256(native).hexdigest())
    (tmp_path / "sample.json").write_text(json.dumps(envelope), encoding="utf-8")

    if accepted:
        status, _, receipt = formal._sample_receipt(tmp_path, "miulife", result, selected)
        assert status == "completed" and receipt["submission_sha256"] == sha256(native).hexdigest()
    else:
        with pytest.raises(ValueError, match="MiuLife"):
            formal._sample_receipt(tmp_path, "miulife", result, selected)
        assert result["submission_sha256"] is None
    assert result["model_calls"] == 2 and result["grading"] == "ungraded"
