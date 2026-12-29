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


def test_persona_preserves_only_prior_public_user_limits_on_recommendations(tmp_path):
    for app in (*inputs.CHAT_APPS, *inputs.SOCIAL_APPS):
        (tmp_path / f"{app}.json").write_text("[]", encoding="utf-8")

    def event(ts, text, action="asked_not_to_personalize", **kwargs):
        return {"source_timestamp": ts, "ask_to_forget": True, "conversation": [
            {"role": "user", "content": "Earlier detail."}, {"role": "assistant", "content": "Model draft."},
            {"role": "user", "content": text}, {"role": "assistant", "content": "Private confirmation."},
        ], "interaction_format": {"action": action, "user_message": text, "action_label": "HIDDEN"},
            "preferences": ["HIDDEN"], **kwargs}

    limit = "Please do not use cycling for future trip recommendations."
    other = "Stop personalizing suggestions around decorative ceramics."
    spoof = event(2, "Never use secret notes for future suggestions.")
    spoof["interaction_format"]["user_message"] = limit
    events = [
        event(1, limit), event(2, other), spoof, event(2, "Forget this.", "asked_to_forget"),
        event(3, other, "asked_to_forget"), event(3, "Please delete it and stop future recommendations."),
        event(4, limit, is_dm=True), event(5, limit, visibility="private"), event(5, limit, is_group_dm=True),
        event(6, limit), event(7, limit),
    ]
    (tmp_path / "chatbot.json").write_text(json.dumps(events), encoding="utf-8")
    observed, excluded = inputs._persona_observations(tmp_path, 6)
    assert [(row.timestamp, row.text) for row in observed] == [(1, limit), (2, other)]
    assert excluded == 10


def test_erasure_and_mixed_retention_controls_stay_out_of_history(tmp_path):
    for app in (*inputs.CHAT_APPS, *inputs.SOCIAL_APPS):
        (tmp_path / f"{app}.json").write_text("[]", encoding="utf-8")

    def record(text, action="asked_not_to_personalize", **kwargs):
        return {"source_timestamp": 5, "conversation": [{"role": "user", "content": "Earlier private turn."},
                {"role": "user", "content": text}], "interaction_format": {"action": action, "user_message": text},
                **kwargs}

    limit = "Do not use my clear invoice folder for future recommendations."
    rows = [record(limit, ask_to_forget=True),
            record(limit + " Wipe my billing address.", ask_to_forget=True),
            record(limit + " Don’t store these details.", ask_to_forget=True),
            record(limit + " Stop storing personal invoices.", ask_to_forget=True)]
    missing = record("Forget the earlier private turn.", "asked_to_forget")
    missing["source_timestamp"] = 1
    contradicted = record("Delete the client name.", "asked_to_forget", ask_to_forget=False)
    contradicted["source_timestamp"] = 2
    rows.extend([missing, contradicted])
    (tmp_path / "chatbot.json").write_text(json.dumps(rows), encoding="utf-8")
    observed, excluded = inputs._persona_observations(tmp_path, 10)
    assert [(row.timestamp, row.text) for row in observed] == [(5, limit)]
    assert excluded == 11
