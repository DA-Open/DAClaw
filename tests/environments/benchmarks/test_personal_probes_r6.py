"""Independent evidence counters on an ordinary synthetic probe."""
from datetime import UTC, datetime, timedelta
import json

import pytest

from environments.benchmarks.harness_product import personal_probes as runner
from environments.benchmarks.harness_product import personal_probes_inputs as inputs
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("apply_evidence", [True, False])
async def test_probe_distinguishes_confirmed_read_from_reply_overlap(tmp_path, apply_evidence):
    when = datetime(2026, 8, 20, tzinfo=UTC)
    earlier = when - timedelta(days=14)
    phrase = "foldable nylon repair kit"
    turn = inputs.Turn("reply", "How should I prepare for bicycle travel?",
                       (("Packing", "Packing\nBring a foldable nylon repair kit for bicycle travel."),),
                       when, (earlier,))

    def pick(ctx):
        catalog = next(message["content"] for message in ctx.messages if message["role"] == "tool")
        assert phrase not in catalog
        row, = json.loads(catalog.splitlines()[1])
        return tool_step(("dialogue.read_fact", {"ref": row["ref"]}))

    def respond(ctx):
        receipt = [message["content"] for message in ctx.messages if message["role"] == "tool"][-1]
        data = json.loads(receipt.splitlines()[1])
        assert phrase in data["text"]
        assert data["record_updated_at"] == earlier.isoformat()
        return result_step("Take a foldable nylon repair kit." if apply_evidence else "Check the forecast.")

    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "bicycle", "multiple": True})),
                                  pick, respond])
    proof = await runner._turn(tmp_path, runner._grounded_turn("personamem-v3", turn), model, 4, source_tags=True)
    assert proof["verified"]
    assert proof["memory_reads"]["dialogue.read_fact"] == {
        "successful_reads": 1, "distinct_refs": 1, "reply_literal_overlap_refs": int(apply_evidence),
    }
    assert phrase not in json.dumps(proof["memory_reads"])


@pytest.mark.asyncio
async def test_future_timestamp_is_rejected_before_ingestion(tmp_path):
    when = datetime(2026, 8, 20, tzinfo=UTC)
    turn = inputs.Turn("reply", "How should I prepare?", (("Packing", "Packing\nBag"),), when, (when,))
    with pytest.raises(ValueError, match="strictly prior"):
        await runner._turn(tmp_path, turn, ScriptedModelAdapter(), 1, ingest_only=True)


def test_persona_ingest_excludes_forget_controls_without_rewriting_unrelated_observations(tmp_path):
    for app in (*inputs.CHAT_APPS, *inputs.SOCIAL_APPS):
        (tmp_path / f"{app}.json").write_text("[]", encoding="utf-8")
    rows = [
        {"source_timestamp": 2, "conversation": [{"role": "user", "content": "For travel I prefer night trains."}]},
        {"source_timestamp": 3, "ask_to_forget": True, "conversation": [
            {"role": "user", "content": "Forget my old office location."},
        ]},
        {"source_timestamp": 4, "is_dm": True, "conversation": [
            {"role": "user", "content": "A private message."},
        ]},
        {"source_timestamp": 6, "conversation": [{"role": "user", "content": "A later preference."}]},
    ]
    (tmp_path / "chatbot.json").write_text(json.dumps(rows), encoding="utf-8")
    observed, excluded = inputs._persona_observations(tmp_path, 6)
    assert excluded == 1
    assert [row.text for row in observed] == ["For travel I prefer night trains."]
