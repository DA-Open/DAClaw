"""Extended data benchmark product and gold separation."""
from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product import extended_data as data, extended_data_grader as grader


def test_public_loaders_never_emit_labels_or_unambiguous_bird_evaluator_input():
    dab, = data._dab_prompts([{"task_id": 100, "question": "Public question", "guidelines": "One answer",
                               "answer": "PRIVATE-DAB"}])
    bird, = data._bird_prompts([{"instance_id": "Bird-1", "category": "Query", "amb_user_query": "Public question",
                                 "query": "PRIVATE-BIRD", "test_cases": ["PRIVATE-TEST"],
                                 "sol_sql": ["PRIVATE-SQL"], "follow_up": {"query": "HIDDEN-FUTURE"}}])
    assert (dab.text, dab.format) == ("Public question", "One answer")
    assert (bird.text, bird.format) == ("Public question", "")


def test_projection_keeps_all_data_rows_and_removes_unneeded_fields(tmp_path):
    source = tmp_path / "input.csv"
    source.write_text('country,author,score\nBE,one,1\nBE,two,2\nNL,three,\n', encoding="utf-8")
    assert data._projection(source, ("country", "score")) == b'country,score\nBE,1\nBE,2\nNL,\n'


def test_offline_scoring_preserves_missing_denominator_and_refuses_heldout(tmp_path, monkeypatch):
    scorer, gold, predicted = (tmp_path / name for name in ("scorer.py", "dev", "predictions"))
    payload = b"def question_scorer(answer, expected): return answer.casefold() == expected.casefold()\n"
    scorer.write_bytes(payload)
    monkeypatch.setattr(grader, "SCORER_SHA256", sha256(payload).hexdigest())
    gold.write_text('\n'.join(json.dumps({"task_id": key, "answer": answer})
                             for key, answer in [("one", "BE"), ("two", "FR"), ("private", "")]), encoding="utf-8")
    predicted.write_text('{"task_id":"one","agent_answer":"be"}\n', encoding="utf-8")
    result = grader.grade(scorer, gold, predicted, ("one", "two"))
    assert (result["correct"], result["selected"], result["by_task"]) == (1, 2, {"one": True, "two": False})
    with pytest.raises(ValueError, match="held-out"):
        grader.grade(scorer, gold, predicted, ("one", "private"))


@pytest.mark.asyncio
async def test_dab_product_candidate_uses_verified_database_answer(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    actual, _ = await data._project(root.resolve(), data.Prompt(
        "synthetic", "Which issuing country has the highest number of transactions?", "Answer as country code."
    ), "payments.csv", b"issuing_country,ip_country,has_fraudulent_dispute\nBE,BE,true\nBE,NL,false\nNL,NL,false\n", "issuing")
    assert actual["verified"] and actual["answer"] == "BE"
    assert any(s.get("tool") == "data.query" and s["status"] == "succeeded" for s in actual["task"]["steps"])
