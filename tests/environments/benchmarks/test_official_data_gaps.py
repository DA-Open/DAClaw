"""Offline controls for programs, sealed trajectories and visible evidence."""
import asyncio
from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product import official_dataclaw_delivery as claw
from environments.benchmarks.harness_product import official_dataclaw_judge as judge
from environments.benchmarks.harness_product import official_memoryagentbench as memory
from environments.benchmarks.harness_product import official_datascibench as science
from environments.benchmarks.harness_product import official_spider2 as sql

PROGRAM = "\x60\x60\x60python\nprint(43)\n\x60\x60\x60"


def test_execution_accepts_one_program_only(tmp_path, monkeypatch):
    def sandbox(*args, **kwargs):
        assert kwargs["payload"].decode() == "print(43)\n"
        return "EXIT 0\n43\n"

    monkeypatch.setattr(claw, "isolated", sandbox)
    assert claw.execute(tmp_path, PROGRAM, 3)["answer"] == "43"
    assert "error" in claw.execute(tmp_path, PROGRAM + "\n" + PROGRAM, 3)


def test_feedback_is_operational_and_final_answer_not_fabricated(tmp_path, monkeypatch):
    results = iter(['EXIT 1\nFile "<stdin>", line 15\nTypeError: private details', "EXIT 0\n43\n"])
    monkeypatch.setattr(claw, "isolated", lambda *args, **kwargs: next(results))
    requests = []

    async def ask(prompt, runtime):
        requests.append(prompt)
        return {"verified": True, "answer": PROGRAM if len(requests) < 3 else "42"}

    key = claw.CASES[0]
    report = asyncio.run(claw.deliver(key, "question", tmp_path, tmp_path / key, ask))
    assert len(requests) == 3 and "TypeError at line 15" in requests[1] and "private details" not in requests[1]
    assert "43" in requests[2] and report["answer"] == "42"
    assert report["complete_trace"]
    (tmp_path / "report.json").write_text(json.dumps({"items": {key: report}}))
    assert judge.bound_trace(tmp_path, key)[1] == "42"
    report["complete_trace"] = False
    (tmp_path / "report.json").write_text(json.dumps({"items": {key: report}}))
    assert judge.bound_trace(tmp_path, key, require_complete=False)[1] == "42"
    with pytest.raises(ValueError, match="complete native trace"):
        judge.bound_trace(tmp_path, key)
    report["complete_trace"] = True
    (tmp_path / "report.json").write_text(json.dumps({"items": {key: report}}))
    (tmp_path / key / "chat.jsonl").write_text("modified")
    with pytest.raises(ValueError):
        judge.bound_trace(tmp_path, key)


def test_missing_trace_never_substitutes_strict_match(tmp_path):
    key = claw.CASES[1]
    (tmp_path / "report.json").write_text(json.dumps({"items": {key: {"strict_match": True}}}))
    with pytest.raises(ValueError, match="complete native trace"):
        judge.bound_trace(tmp_path, key)


def test_memory_single_line_keeps_evidence_and_seed_uses_question_only():
    text = "100. Some person worked in a factory."
    assert memory.passage_summary(text) == text
    prompt = "Example: Peter Pan\nNow Answer the Question: Where did Jane Doe work?\nAnswer:"
    assert memory.query_subject(prompt) == "Jane Doe"


def test_bcb_binding_never_scores_an_unverified_candidate(tmp_path):
    prompt = "public task"
    row = dict(task_id="bcb1", prompt_sha256=sha256(prompt.encode()).hexdigest(), verified=False, answer="oops")
    (tmp_path / "bcb1.json").write_text(json.dumps(row))
    assert science.rescore(tmp_path, {"bcb1": prompt}) == {}
    with pytest.raises(ValueError, match="Mismatched"):
        science.rescore(tmp_path, {"bcb1": "different"})


def test_spider_unmatched_ids_fail_before_native_evaluation(tmp_path):
    (tmp_path / "evaluation_suite/gold").mkdir(parents=True)
    (tmp_path / "spider2-lite.jsonl").write_text('{"instance_id":"local000"}\n')
    (tmp_path / "evaluation_suite/gold/spider2lite_eval.jsonl").write_text('{"instance_id":"local001"}\n')
    with pytest.raises(ValueError, match="coverage"):
        sql.inventory(tmp_path)
