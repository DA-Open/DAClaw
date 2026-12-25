"""Public activity disclosure, deterministic inputs and tool-visible attribution."""
from datetime import UTC, datetime
import json

import pytest

from environments.benchmarks.harness_product import personal_probes as runner
from environments.benchmarks.harness_product import personal_probes_inputs as inputs
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def _persona(root):
    user = root / "backend/1"
    user.mkdir(parents=True)
    for app in (*inputs.CHAT_APPS, *inputs.SOCIAL_APPS):
        (user / f"{app}.json").write_text("[]", encoding="utf-8")
    (user / "test.json").write_text(json.dumps([
        {"ts": 100, "query_id": "first", "task_type": "chatbot_personalized_response",
         "user_query": "How can I decide?", "reference_example": "AT_CUT_LABEL", "gt_slice": "FUTURE_LABEL"},
        {"ts": 100, "query_id": "second", "task_type": "chatbot_personalized_response",
         "user_query": "What supplies should I buy?", "inferred_prefs": "SCORE_LABEL"},
    ]), encoding="utf-8")
    (user / "chatbot.json").write_text(json.dumps([
        {"source_timestamp": 31, "conversation": [{"role": "user", "content": "I need a durable mixing bowl."}]},
    ]), encoding="utf-8")
    event = {"source_timestamp": 32, "is_dm": False, "is_self_authored": False,
             "source_hashtags": ["#KilnFiring"], "interaction_format": {"action_label": "Viewed more than 75% of the video"},
             "content": {"title": "Ceramic repair", "caption": "Use a food-safe glaze.",
                         "metadata": {"hidden": "RAW_PRIVATE_MARKER"}},
             "preferences": [{"persona_item": "INFERRED_LABEL"}]}
    (user / "threads.json").write_text(json.dumps([
        event,
        event | {"source_timestamp": 33, "is_dm": True, "content": {"caption": "DM_MARKER"}},
        event | {"source_timestamp": 34, "visibility": "private", "content": {"caption": "PRIVATE_MARKER"}},
        event | {"source_timestamp": 35, "ask_to_forget": True, "content": {"caption": "REVOKE_MARKER"}},
        event | {"source_timestamp": 100, "content": {"caption": "SAME_CUT_MARKER"}},
        event | {"source_timestamp": 101, "content": {"caption": "LATER_MARKER"}},
    ]), encoding="utf-8")


def test_non_dm_event_fields_are_frozen_before_either_question(tmp_path):
    _persona(tmp_path)
    a = inputs.persona_probe(tmp_path, "1/first")
    b = inputs.persona_probe(tmp_path, "1/second")
    baseline = inputs.persona_probe(tmp_path, "1/first", public_activity=False)
    left, = a.turns
    right, = b.turns
    assert left.facts == right.facts and left.fact_source_tags == right.fact_source_tags
    assert left.fact_times == (datetime.fromtimestamp(31, UTC), datetime.fromtimestamp(32, UTC))
    assert baseline.turns[0].facts == left.facts[:1]
    assert runner._grounded_turn("personamem-v3", baseline.turns[0]).prompt == runner._grounded_turn(
        "personamem-v3", left).prompt
    assert a.coverage["public_activity_fact_records"] == 1
    payload = str(runner._visible(left))
    assert "food-safe glaze" in payload and "passive interaction with another public post" in payload
    assert not any(word in payload for word in ("_LABEL", "_MARKER"))
    assert "firing" in runner._source_terms(left.facts[1][1], left.fact_source_tags[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("citation", ["none", "action", "lookup"])
async def test_real_worker_reads_public_event_through_the_owner_fact_index(tmp_path, citation):
    _persona(tmp_path)
    source, = inputs.persona_probe(tmp_path, "1/first").turns

    def select(ctx):
        directory = next(msg["content"] for msg in ctx.messages if msg["role"] == "tool")
        row, = json.loads(directory.splitlines()[1])
        assert "public event" in row["title"] and "food-safe glaze" not in directory
        return tool_step(("dialogue.read_fact", {"ref": row["ref"]}))

    def answer(ctx):
        result = [msg["content"] for msg in ctx.messages if msg["role"] == "tool"][-1]
        assert "passive interaction with another public post" in result and "food-safe glaze" in result
        action, = [line.removeprefix("action: ") for line in result.splitlines() if line.startswith("action: ")]
        assert f"submit_result.evidence ID for this read, if used: {action}" in result
        lookup = json.loads(result.splitlines()[1])["ref"]
        refs = {"none": [], "action": [action], "lookup": [lookup]}[citation]
        return result_step("The post mentioned a food-safe glaze. A view alone provides no evidence of a preference.",
                           evidence=refs)

    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "kiln"})), select, answer])
    result = await runner._turn(tmp_path, runner._grounded_turn("personamem-v3", source), model, 4, source_tags=True)
    assert result["memory_reads"]["dialogue.read_fact"]["successful_reads"] == 1
    assert result["verified"] == (citation != "lookup")
    if citation == "lookup":
        checks = result["task"]["verification"][-1]["checks"]
        assert [check["id"] for check in checks if check["status"] == "failed"] == ["evidence_refs"]
