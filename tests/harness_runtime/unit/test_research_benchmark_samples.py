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


def test_declared_scoring_scope_does_not_disclose_disabled_runtime(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from environments.benchmarks.harness_product import isolated_datasci
    from scripts.harness.desktop_evaluations import DesktopEvaluations

    actor = Actor(scope_id="test", actor_id="demo")
    system = tmp_path / "SystemRoot"
    launcher = system / "System32" / "wsl.exe"
    launcher.parent.mkdir(parents=True)
    monkeypatch.setattr(isolated_datasci, "os", SimpleNamespace(name="nt"))
    runner = formal.FormalEvaluationRunner(environ={"SYSTEMROOT": str(system)})
    before = runner.catalog(actor)
    assert all("assessment_kind" not in row for row in before["cards"])
    kinds = {row["id"]: row["assessment_kind"] for row in before["benchmarks"]}
    assert {name for name, kind in kinds.items() if kind == "task"} == {
        "appworld", "sheet", "dabstep", "agenticdatabench", "dataagentbench",
        "memoryagentbench", "gaia2-cli", "tau2", "pare",
    }
    assert kinds["halo"] == "human"
    assert kinds["longmemeval-v2"] == "component"
    assert kinds["dacomp-da"] == kinds["datascibench"] == "pending"
    runner.environ[isolated_datasci.RUNTIME_ENV] = "wsl-ubuntu-docker"
    launcher.touch()
    assert runner.catalog(actor) == before
    monkeypatch.setattr(runner, "_setup", lambda: (tmp_path, None))
    desktop = DesktopEvaluations(actor, tmp_path / "desktop-state", models=None, features=None)
    desktop.runner = runner

    def check_catalogs(kind):
        data = next(row for row in runner.catalog(actor)["benchmarks"] if row["id"] == "datascibench")
        assert data["assessment_kind"] == kind
        assert data["available"] is False and data["inputs"] == "missing"
        card = next(row for row in desktop._catalog() if row["suite"] == "datascibench")
        assert card["kind"] == kind

    launcher.unlink()
    check_catalogs("pending")
    launcher.touch()
    check_catalogs("component")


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


def test_interrupted_run_binds_attempts_to_identity_and_budget_without_scoring(tmp_path):
    suite = "longmemeval"
    receipt = formal._receipt(suite)
    metadata = dict(receipt, max_calls=SAMPLES[suite].calls)
    (tmp_path / "run.json").write_text(json.dumps(metadata))
    log = tmp_path / "attempts.txt"
    one = "0" * 64 + "\n"
    for content in ["", "not a digest", one * (SAMPLES[suite].calls + 1)]:
        log.write_text(content)
        formal._recover_attempts(tmp_path, suite, receipt)
        assert receipt["model_calls"] is None
    log.write_text(one)
    other = dict(receipt, task="different")
    formal._recover_attempts(tmp_path, suite, other)
    assert other["model_calls"] is None
    formal._recover_attempts(tmp_path, suite, receipt)
    assert receipt == formal._receipt(suite) | {"model_calls": 1}


def test_run_digest_rejects_replaced_provenance(tmp_path):
    suite = "longmemeval"
    receipt = formal._receipt(suite)
    meta = dict(receipt, max_calls=SAMPLES[suite].calls, commit="a" * 40,
                candidate_version="1.2.3", tracked_harness_dirty=False,
                untracked_harness_sha256={"private/fixture.py": "b" * 64})
    payload = json.dumps(meta).encode()
    (tmp_path / "run.json").write_bytes(payload)
    _write_run(tmp_path, suite, {"prediction": "ok"}, run_sha256=sha256(payload).hexdigest())
    assert formal._sample_receipt(tmp_path, suite, receipt)[0] == "completed"
    assert receipt["build"] == {"version": "1.2.3", "revision": "a" * 12, "modified": True}
    assert "private" not in json.dumps(receipt)
    (tmp_path / "run.json").write_text(json.dumps(dict(meta, commit="b" * 40)))
    with pytest.raises(ValueError, match="different run"):
        formal._sample_receipt(tmp_path, suite, receipt)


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

def test_only_typed_build_fields_project_from_package():
    result = {}
    meta = dict(candidate_version="1.2.3", source="packaged_snapshot", commit="c" * 40)
    for values in [dict(commit="local-path"), dict(candidate_version="/private"), dict(candidate_version=["1.0.0"])]:
        formal._project_build(meta | values, result)
    assert not result
    formal._project_build(meta, result)
    assert result == {"build": dict(version="1.2.3", revision="c" * 12, modified=False)}


def test_local_source_preview_preserves_base_and_does_not_claim_release(tmp_path):
    runner = formal.FormalEvaluationRunner(repo_root=tmp_path, environ={})
    source = {"base_commit": "a" * 40, "snapshot_sha256": "e" * 64}
    path = tmp_path / "benchmark-preview.json"
    path.write_text(json.dumps(source))
    assert runner._packaged() and not runner.configured()
    meta = formal.packaged_origin(tmp_path)
    assert meta == dict(**source, source="local_uncommitted_preview")
    result = {}
    formal._project_build(meta | {"candidate_version": "0.2.16"}, result)
    assert result["build"] == dict(version="0.2.16", revision="e" * 12, modified=True)
    path.write_text(json.dumps(source | {"snapshot_sha256": "e" * 12}))
    assert not runner._packaged()
    path.write_text(json.dumps(source))
    (tmp_path / "benchmark-revision.txt").write_text("a" * 40)
    assert not runner._packaged()


def test_gaia2_receipt_rejects_same_id_from_another_partition(tmp_path):
    suite = "gaia2-cli"
    _write_run(tmp_path, suite, dict(partition="execution", scenario_id=SAMPLES[suite].task,
                                    status="submitted", model_calls=1))
    with pytest.raises(ValueError, match="unbound Gaia2"):
        formal._sample_receipt(tmp_path, suite, formal._receipt(suite))


def test_partition_request_is_restricted_to_registered_gaia2_splits():
    from pydantic import TypeAdapter, ValidationError
    from harness.api.research_evaluations import Action

    schema = TypeAdapter(Action)
    for operation in ("inspect", "prepare"):
        body = dict(action=operation, suite="gaia2-cli", dataset_ref="dir_" + "a" * 32)
        assert schema.validate_python(body).partition is None
        assert schema.validate_python(dict(body, partition="search")).partition == "search"
        for invalid in (dict(partition="unknown"), dict(suite="gaia", partition="search")):
            with pytest.raises(ValidationError):
                schema.validate_python(body | invalid)
