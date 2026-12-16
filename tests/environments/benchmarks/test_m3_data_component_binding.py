"""A component score must belong to the selected task and sealed inputs."""

from contextlib import asynccontextmanager
from hashlib import sha256
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import data_probes, native_data_components


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["dataclawbench", "dv-world"])
async def test_second_task_scores_only_its_own_submission(tmp_path, monkeypatch, suite):
    def write_score(path, task):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"id": task, "scored": True, "passed": False}, handle)

    async def judge(_script, _mode, *args):
        write_score(args[-1], "second")

    monkeypatch.setattr(data_probes, "_independent_judge", judge)
    proof = {
        "dataset": suite, "task_id": "second", "verified": True, "answer": "A submitted result",
        "tool_results": [{"tool": "data.query", "status": "succeeded"}],
        "query_component": {"csv": "tag\nsample\n", "cited_in_verified_reply": True},
    }
    for invalid in (dict(proof, task_id="first"), dict(proof, dataset="another"),
                    {key: value for key, value in proof.items() if key != "task_id"}):
        with pytest.raises(ValueError, match="different task"):
            await data_probes._score(tmp_path, suite, "second", invalid, tmp_path)
        assert not any((tmp_path / name).exists() for name in ("score.json", "candidate.csv", "candidate.json"))

    missing = dict(proof, query_component={}, tool_results=[])
    assert await data_probes._score(tmp_path, suite, "second", missing, tmp_path) is None
    assert (await data_probes._score(tmp_path, suite, "second", proof, tmp_path))["passed"] is False

    async def wrong_judge(_script, _mode, *args):
        write_score(args[-1], "first")

    monkeypatch.setattr(data_probes, "_independent_judge", wrong_judge)
    mismatch = tmp_path / "mismatch"
    mismatch.mkdir()
    with pytest.raises(ValueError, match="different task"):
        await data_probes._score(tmp_path, suite, "second", proof, mismatch)


@pytest.mark.asyncio
async def test_solve_records_actual_probe_task_before_separate_grade(tmp_path, monkeypatch):
    out = tmp_path / "result"

    @asynccontextmanager
    async def local_provider(*args, **kwargs):
        yield object()

    async def ask(_runtime, _model, message, _limits):
        assert message == "Public question for second"
        return {"verified": True, "answer": "Synthetic response", "model_calls": [],
                "task": {"steps": []}}

    def prepare(_root, _suite, selected, **_kwargs):
        return data_probes.Probe("component", f"Public question for {selected}")

    monkeypatch.setattr(data_probes, "model_for", local_provider)
    monkeypatch.setattr(data_probes, "_ask", ask)
    monkeypatch.setattr(data_probes, "_prepare", prepare)
    args = SimpleNamespace(dataset="dataclawbench", case_id="second", output=out, data=tmp_path,
                           indicator_catalog=False, command="solve", model="fixture", model_url=None,
                           formal_gpt=False)
    await data_probes._run(args, grade_after=False)
    proof = json.loads((out / "product-evidence.json").read_bytes())
    assert (proof["dataset"], proof["task_id"]) == ("dataclawbench", "second")


@pytest.mark.asyncio
async def test_legacy_rescore_requires_matching_saved_inputs_and_summary(tmp_path, monkeypatch):
    old = tmp_path / "old"
    old.mkdir()
    suite, case = "dataclawbench", "second"
    visible = {"message": "Public question for second", "files": []}
    (old / "visible-input.json").write_text(json.dumps(visible), encoding="utf-8")
    (old / "product-evidence.json").write_text(
        json.dumps({"verified": True, "answer": "Synthetic reply", "model_calls": [],
                    "task": {"steps": []}, "tool_results": []}), encoding="utf-8")

    monkeypatch.setattr(data_probes, "_prepare", lambda *a, **kw: data_probes.Probe("component", visible["message"]))
    args = SimpleNamespace(dataset=suite, case_id=case, output=tmp_path / "wrong", data=tmp_path,
                           indicator_catalog=False, command="rescore", run=old)
    summary = old / "summary.json"
    summary.write_text(json.dumps({"dataset": suite, "id": "first"}), encoding="utf-8")
    with pytest.raises(ValueError, match="different task"):
        await data_probes._run(args)
    summary.write_text(json.dumps({"dataset": suite, "id": case}), encoding="utf-8")
    args.output = tmp_path / "correct"
    result = await data_probes._run(args)
    assert result["status"] == "delivered_unscored" and result["score"] is None


def test_function_prompt_rejects_archive_that_the_grader_would_reject(tmp_path, monkeypatch):
    case = native_data_components.DATA_SCI_CASE
    source = tmp_path / "source.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr(f"Upstream/data/{case}/prompt.json", '{"prompt":"Public function question"}')
        archive.writestr(f"Upstream/metric/{case}/metric.yaml", "reference: grader only")
    monkeypatch.setitem(native_data_components.PINS, "datascibench", sha256(source.read_bytes()).hexdigest())
    _, prompt, _, blockers = native_data_components.prepare("datascibench", tmp_path, case)
    assert prompt.startswith("Public function question") and "grader only" not in prompt and not blockers
    assert native_data_components.prepare("datascibench", tmp_path, "other")[3]
    with ZipFile(source, "a") as archive:
        archive.writestr("unreviewed.json", "{}")
    with pytest.raises(ValueError, match="source archive bytes"):
        native_data_components.prepare("datascibench", tmp_path, case)
    with pytest.raises(ValueError, match="source archive bytes"):
        native_data_components._datasci_metric(tmp_path, case)
