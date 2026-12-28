"""Causal evidence projection and genuine ordinary Harness entry points."""
from datetime import UTC, datetime, timedelta
import json

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step

from environments.benchmarks.harness_product.personal_m2 import run
from environments.benchmarks.harness_product.personal_m2_mempa import product_probe, _visible_turns
from environments.benchmarks.harness_product.personal_m2_persona import (
    CHAT_APPS, SOCIAL_APPS, Fact, Query, export_replay, history, product_case,
)


def test_persona_export_contains_no_target_and_time_filter_never_admits_equal(tmp_path):
    row = {"source_timestamp": 11, "preferences": [{"text": "PRIVATE-PREFERENCE-LABEL"}],
           "is_dm": False, "conversation": [{"role": "user", "content": "RAW-HISTORY"}]}
    persona = tmp_path / "1"
    persona.mkdir()
    for app in CHAT_APPS + SOCIAL_APPS:
        payload = [] if app != "chatbot" else [
            row, row | {"source_timestamp": 12}, row | {"source_timestamp": 13}, row | {"is_dm": True},
        ]
        (persona / (app + ".json")).write_text(json.dumps(payload), encoding="utf-8")
    assert history(persona, 12) == [Fact("chatbot", 11, "RAW-HISTORY", chat=0)]
    response = {"query_id": "1:sample", "user_id": "1", "task": "personal_qa_hallucination",
                "agent_response": "VISIBLE-REPLY", "status": "ok", "groundtruth": "PRIVATE-RUBRIC"}
    export_replay(tmp_path, [response])
    saved = (tmp_path / "upstream-replay" / "1" / "results.csv").read_text(encoding="utf-8")
    assert "1:sample" in saved and "VISIBLE-REPLY" in saved and "PRIVATE-RUBRIC" not in saved


def test_mempa_replay_filters_simulator_metadata_and_original_pa_output():
    rows = [{"kind": "simulator_turn", "message": "ACTUAL-USER-SAYS", "turn_assessment": "PRIVATE-ANSWER"},
            {"kind": "pa_turn", "outbound": "ORIGINAL-OTHER-MODEL"},
            {"kind": "judge_call", "answers": "PRIVATE-SCORE"}]
    lines = "\n".join(map(json.dumps, rows)).encode()
    assert list(_visible_turns(lines)) == ["ACTUAL-USER-SAYS"]


@pytest.mark.asyncio
async def test_product_turn_for_both_protocols_and_official_fail_closed(tmp_path):
    query = Query("1", "synthetic:1", "personal_qa_hallucination", 100, "What is my notebook format?")
    observed = []

    def response(context):
        observed.append(context.goal)
        assert context.goal == query.text
        assert "PRIVATE-RUBRIC" not in str(context.messages)
        return result_step("I can help with a notebook layout once you tell me which format you prefer.")

    result = await product_case(query, [Fact("chatbot", 99, "I use a ring binder.")],
                                ScriptedModelAdapter([response]))
    assert result["product"]["verified"] and result["history_max_timestamp"] == 99
    assert result["product_routes"].count("POST /memories") == 1
    assert observed == [query.text]
    with pytest.raises(ValueError, match="future/equal-time"):
        await product_case(query, [Fact("chatbot", 100, "Leak")], ScriptedModelAdapter())

    now = datetime(2026, 10, 4, tzinfo=UTC)
    probe = {"probe_id": "pre_01", "kind": "pre_event_probe", "timestamp": now, "cut": 5,
             "opening": query.text, "history": [(now - timedelta(days=1), "acc_002", ["An earlier public request."])]}
    result = await product_probe(probe, ScriptedModelAdapter([response]))
    assert result["product"]["verified"] and result["ix_selection"] is None and result["official_score"] is None
    assert observed == [query.text, query.text]
    for dataset in ("mempabench", "personamem-v3"):
        rejected = await run(dataset, tmp_path / "absent", tmp_path, action="formal", limit=1)
        assert rejected["status"] == "blocked" and rejected["blocked"] and rejected["formal_score"] is None
