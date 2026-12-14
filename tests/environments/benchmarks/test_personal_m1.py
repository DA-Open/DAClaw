"""R1 input isolation and ordinary Dara memory round-trip."""
from contextlib import asynccontextmanager
import json
from pathlib import Path
from secrets import token_hex

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.runtime.models.base import ModelError

from environments.benchmarks.harness_product.personal_m1 import _replay_case, _smoke_step
from environments.benchmarks.harness_product.personal_m1_inputs import (
    EvaluationQuestion, ReplayCase, fact_chunks, json_array, long_case, mab_case,
)


def test_longmemeval_history_strips_oracle_fields(tmp_path):
    source = {
        "question_id": "synth",
        "question_type": "knowledge-update",
        "question_date": "2023/04/02 (Sun) 10:30",
        "question": "Which delivery window is current?",
        "answer": "private-label",
        "answer_session_ids": ["user-SECRET"],
        "haystack_dates": ["2023/04/01 (Sat) 10:00", "2023/04/01 (Sat) 11:00"],
        "haystack_sessions": [[{"role": "user", "content": "Old delivery was AM.", "has_answer": True}],
                              [{"role": "assistant", "content": "New delivery is PM.", "has_answer": False}]],
    }
    path = tmp_path / "source.json"
    path.write_text(json.dumps([source, source]), encoding="utf-8")
    first, second = list(json_array(path))
    assert first == second
    case = long_case(first)
    assert "Old delivery was AM." in case.chunks[0] and "New delivery is PM." in case.chunks[1]
    question, = case.questions
    assert "2023/04/02" in question.prompt and len(case.chunks) == 2
    for private in ("private-label", "user-SECRET", "has_answer", "New delivery"):
        assert private not in question.prompt
    for private in ("private-label", "user-SECRET", "has_answer"):
        assert all(private not in chunk for chunk in case.chunks)
    raw = ("preserve words and a line\n" * 260) + "end"
    assert "".join(chunk.split("\n", 1)[1] for chunk in fact_chunks(raw, "caption")) == raw


def test_memoryagentbench_template_never_formats_answer_or_metadata():
    source = {
        "context": "memory document, granted by the test",
        "questions": ["What number?"],
        "answers": [["private answer marker"]],
        "metadata": {"source": "icl_trec_fine_fixture", "qa_pair_ids": ["source-qa-id"],
                     "demo": "another-private-marker"},
    }
    case = mab_case(source, "Test_Time_Learning", 1, lambda *args: "Recall: {question}")
    question, = case.questions
    assert question.prompt == "Recall: What number?"
    assert question.gold == ["private answer marker"]
    assert question.id == "source-qa-id"
    assert "another-private-marker" not in str(case)


@pytest.mark.asyncio
async def test_replay_uses_public_memory_store_and_actual_read_fact(tmp_path: Path):
    secret = token_hex(8)
    case = ReplayCase("case-1", "synthetic",
                      (f"Saved source passage.\nArchive token details are {secret}.",),
                      (EvaluationQuestion("q", "What is the archive token?", "gold sentinel", "synthetic"),))
    outcomes = []
    model = ScriptedModelAdapter([_smoke_step], repeat_last=True)
    sandbox = tmp_path / "memory-session"
    sandbox.mkdir()
    result = await _replay_case(case, model, sandbox.resolve(), "smoke", lambda q, r, _: outcomes.append(r))
    assert result["stored_memories"] == 1 and result["ingest_error"] is None, result
    assert result["product_routes"]["POST /memories"] == 1
    assert result["product_routes"]["POST /conversations/{cid}/messages"] == 1
    answer, = outcomes
    assert answer["verified"]
    assert answer["task"]["usage"]["tool_calls"] == 2
    assert secret not in str(model.calls[0].messages)
    assert secret in str(model.calls[-1].messages)
    assert all("gold sentinel" not in str(call.messages) for call in model.calls)


@pytest.mark.asyncio
async def test_upstream_format_keeps_failed_predictions_and_isolates_gold(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import personal_m1

    model = ScriptedModelAdapter([result_step("A response"), ModelError("synthetic worker failure")])

    @asynccontextmanager
    async def offline_test(mode, max_calls):
        assert mode == "formal" and max_calls == 40
        yield model

    monkeypatch.setattr(personal_m1, "_model", offline_test)
    group = "icl_trec_fine_fixture"
    queries = tuple(EvaluationQuestion(f"q{i}", f"Classification {i}?", ["scorer-only"], group) for i in range(2))
    case = ReplayCase("mab-probe", group, ("Saved source passage.\nA permissible example.",), queries)
    report = await personal_m1.replay("memoryagentbench", [case], tmp_path, "formal")
    assert report["questions_planned"] == report["questions_observed"] == 2
    assert report["verified_turns"] == 1
    assert all("scorer-only" not in str(call.messages) for call in model.calls)
    upstream = tmp_path / "upstream-format" / report["upstream_format"][group]
    predicted, failed = json.loads(upstream.read_text(encoding="utf-8"))["data"]
    assert predicted["output"] == "A response" and predicted["answer"] == ["scorer-only"]
    assert failed["qa_pair_id"] == "q1" and failed["output"] == "" and not failed["dara_verified"]
