"""Fixed tasks are distinct from paid, executable or independently graded tasks."""

from hashlib import sha256
import json

import pytest

from harness.contracts import Actor
from harness import research_evaluation_formal as formal
from harness.research_benchmarks import check_files, SAMPLES


def test_disabled_catalog_preserves_legacy_and_cannot_expose_local_inputs():
    runner = formal.FormalEvaluationRunner(environ={})
    catalog = runner.catalog(Actor(actor_id="demo", scope_id="test"))
    assert not catalog["enabled"]
    assert {card["id"] for card in catalog["cards"]} == {"appworld", "sheet"}
    all_cards = catalog["benchmarks"]
    assert len(all_cards) == len({row["id"] for row in all_cards}) == 24
    assert all(not row["available"] and row["inputs"] == "unknown" for row in all_cards)
    assert all(0 < row["max_model_calls"] <= 24 for row in all_cards)


def test_metadata_is_not_a_gaia_task(tmp_path):
    folder = tmp_path / "official/gaia"
    folder.mkdir(parents=True)
    (folder / "files.json").write_text("[]")
    assert check_files(folder, SAMPLES["gaia"]) == "missing"
    assert formal.FormalEvaluationRunner(environ={})._dependency(tmp_path, "gaia")[1]


def test_packaged_source_requires_release_identity_and_keeps_opt_in(tmp_path):
    runner = formal.FormalEvaluationRunner(repo_root=tmp_path, environ={})
    marker = tmp_path / "benchmark-revision.txt"
    marker.write_text("unknown")
    assert not runner._packaged()
    marker.write_text("a" * 40 + "\n")
    assert runner._packaged() and not runner.configured()
    (tmp_path / ".git").mkdir()
    assert not runner._packaged()


def _write_run(tmp_path, suite, data, **override):
    out = tmp_path / "sample"
    out.mkdir()
    evidence = formal._sample_artifact(suite)
    payload = json.dumps(data).encode()
    (out / evidence).write_bytes(payload)
    record = formal._receipt(suite) | dict(model_calls=1, elapsed_seconds=0.2, verified=True,
                                          evidence=evidence, submission_sha256=sha256(payload).hexdigest())
    (tmp_path / "sample.json").write_text(json.dumps(record | override))


def test_successful_generation_is_not_a_grade(tmp_path):
    _write_run(tmp_path, "longmemeval", {"prediction": "example"})
    status, reason, result = formal._sample_receipt(tmp_path, "longmemeval", formal._receipt("longmemeval"))
    assert (status, reason, result["grading"]) == ("completed", None, "ungraded")
    (tmp_path / "sample/hypotheses.jsonl").write_text("changed")
    with pytest.raises(ValueError):
        formal._sample_receipt(tmp_path, "longmemeval", formal._receipt("longmemeval"))


@pytest.mark.parametrize("changes", [
    {"denominator": True}, {"model_calls": 21}, {"model_calls": 0}, {"model": "other"},
    {"task": "other"}, {"evidence": "other.json"}, {"verified": 1}, {"reasoning_effort": "high"},
])
def test_invalid_receipt_is_rejected(tmp_path, changes):
    _write_run(tmp_path, "longmemeval", {}, **changes)
    with pytest.raises(ValueError):
        formal._sample_receipt(tmp_path, "longmemeval", formal._receipt("longmemeval"))


def test_development_judge_must_match_verified_answer(tmp_path):
    _write_run(tmp_path, "dabstep", dict(id="5", verified=True, successful_data_query=True, answer="one"))
    score = dict(split="public-dev", selected=1, correct=0, by_task={"5": False})
    (tmp_path / "sample/score.json").write_text(json.dumps(score))
    predictions = tmp_path / "sample/predictions.jsonl"
    predictions.write_text(json.dumps(dict(task_id="5", agent_answer="one")))
    status, _, result = formal._sample_receipt(tmp_path, "dabstep", formal._receipt("dabstep"))
    assert status == "completed" and result["grading"] == "failed"
    predictions.write_text(json.dumps(dict(task_id="5", agent_answer="two")))
    with pytest.raises(ValueError):
        formal._sample_receipt(tmp_path, "dabstep", formal._receipt("dabstep"))
