from contextlib import asynccontextmanager
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import dabstep_live, dabstep_submission as submission
from environments.benchmarks.harness_product import native_data_dacomp061


def _jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


TASKS = [{"task_id": "1", "guidelines": "Return text."},
         {"task_id": "2", "guidelines": "Reply with an empty string for an empty list."}]


def test_validation_checks_coverage_types_duplicates_and_empty_contract(tmp_path):
    file = tmp_path / "candidate.jsonl"
    first = {"task_id": "1", "agent_answer": "candidate"}
    second = {"task_id": "2", "agent_answer": ""}
    _jsonl(file, [first, {**second, "reasoning_trace": "Optional organizer field"}])
    assert submission.validate(file, TASKS)["status"] == "ready"
    _jsonl(file, [first, {**first, "agent_answer": ""}, {**second, "task_id": "extra"},
                  {"task_id": 2, "agent_answer": "bad type"}])
    result = submission.validate(file, TASKS)
    assert result["status"] == "incomplete_or_invalid" and result["missing"] == ["2"]
    assert result["duplicates"] == ["1"] and result["unexpected"] == ["extra"] and len(result["invalid"]) == 2
    file.write_text('{"task_id":"1","task_id":"2","agent_answer":""}\n', encoding="utf-8")
    assert len(submission.validate(file, TASKS)["invalid"]) == 1


def _case(case_id, answer):
    return {"id": case_id, "answer": answer, "verified": True, "reply_status": "succeeded", "model_calls": [{}],
            "tool_results": [{"tool": "data.query", "status": "succeeded"}],
            "task": {"status": "succeeded", "result_ref": "artifact", "verification": [
                {"status": "passed", "result_ref": "artifact"}]}}


@pytest.mark.asyncio
async def test_heldout_uses_only_pinned_unlabeled_input_and_never_calls_dev_judge(tmp_path, monkeypatch):
    root = tmp_path / "official" / "dabstep"
    heldout = root / submission.HELDOUT
    heldout.parent.mkdir(parents=True)
    row = {**TASKS[0], "question": "Held-out question", "answer": ""}
    _jsonl(heldout, [row])
    monkeypatch.setattr(submission, "HELDOUT_COUNT", 1)
    monkeypatch.setattr(submission, "HELDOUT_SHA256", sha256(heldout.read_bytes()).hexdigest())
    # The public dev file intentionally shares this ID. It must not be used in held-out runs.
    _jsonl(root / dabstep_live.DEV, [{**row, "question": "Different dev question", "answer": "PRIVATE_DEV_LABEL"}])
    (root / "hf.json").write_text(json.dumps({"sha": dabstep_live.REVISIONS["dabstep"]}), encoding="utf-8")
    monkeypatch.setattr(dabstep_live, "_data_files", lambda _: ([], []))

    @asynccontextmanager
    async def model_for(*args, **kwargs):
        yield object()

    async def project(runtime, model, prompt, uploads, binding, *, limits):
        assert "Held-out question" in prompt and "Different dev question" not in prompt and "PRIVATE_DEV_LABEL" not in prompt
        return _case("1", "model-generated example")

    async def no_judge(*args):
        pytest.fail("held-out solve must not call the dev scorer")

    monkeypatch.setattr(dabstep_live, "model_for", model_for)
    monkeypatch.setattr(dabstep_live, "_project", project)
    monkeypatch.setattr(dabstep_live, "_judge", no_judge)
    run = tmp_path / "run"
    options = SimpleNamespace(command="solve", data=tmp_path, output=run, split="heldout", all_tasks=True,
                              model_url="http://127.0.0.1:1/v1", model="local-test", formal_gpt=False)
    result = await dabstep_live._run(options)
    assert result["status"] == "generated" and result["score"] is None and not result["official_heldout_scored"]
    out = tmp_path / "submission"
    out.mkdir()
    merged = submission.assemble([run], [row], out)
    assert merged["status"] == "ready"
    assert json.loads((out / "submission.jsonl").read_bytes()) == {"task_id": "1", "agent_answer": "model-generated example"}
    case = run / "case-1.json"
    record = json.loads(case.read_bytes())
    wrong_prompt = tmp_path / "wrong_prompt"
    wrong_prompt.mkdir()
    case.write_text(json.dumps(record | {"source_task_sha256": "old-prompt"}), encoding="utf-8")
    assert submission.assemble([run], [row], wrong_prompt)["missing"] == ["1"]
    record["tool_results"] = []
    case.write_text(json.dumps(record), encoding="utf-8")
    failed = tmp_path / "failed"
    failed.mkdir()
    incomplete = submission.assemble([run], [row], failed)
    assert incomplete["missing"] == ["1"] and not (failed / "submission.jsonl").exists()
    manifest = run / "run.json"
    manifest.write_text(json.dumps(json.loads(manifest.read_bytes()) | {"split": "public-dev"}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid held-out solve manifest"):
        submission.assemble([run], [row], failed)


def test_dacomp_partial_chunks_are_not_a_verified_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(native_data_dacomp061, "BLOCK", 4)
    whole = b"abcdefghij"
    expected = sha256(whole).hexdigest()
    manifest = [{"path": "dacomp-061/dacomp-061.sqlite", "size": len(whole),
                 "lfs": {"size": len(whole), "oid": expected}}]
    (tmp_path / "hf.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "chunk-0000000000.bin").write_bytes(whole[:4])
    (tmp_path / "chunk-0000000004.bin").write_bytes(whole[4:5])
    (tmp_path / "dacomp-061.sqlite.part").write_bytes(whole[:8])
    evidence = native_data_dacomp061.inspect(tmp_path)
    assert evidence["ranges_matching_length"] == 1 and evidence["separate_partial_bytes"] == 8
    assert evidence["missing_range_offsets"] == [8] and not evidence["download_verified"]
    (tmp_path / "dacomp-061.sqlite").write_bytes(whole)
    assert native_data_dacomp061.inspect(tmp_path)["download_verified"]
