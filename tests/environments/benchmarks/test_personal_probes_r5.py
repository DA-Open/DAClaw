"""Source-independent archive access and the isolated offline import surface."""
from datetime import UTC, datetime
from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product import personal_probes as runner
from environments.benchmarks.harness_product import personal_probes_inputs as inputs
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def test_archive_index_is_reusable_and_only_projects_observed_text(tmp_path):
    path = tmp_path / "trajectories.jsonl"
    rows = [
        {"id": "eeee0001", "goal": "HIDDEN", "states": [
            {"accessibility_tree": "Relays stopped after maintenance.", "action": "PRIVATE_ACTION"},
        ]},
        {"id": "eeee0002", "states": [{"accessibility_tree": "A loading ramp opened.", "thought": "PRIVATE_THOUGHT"}]},
    ]
    path.write_bytes(b"".join(json.dumps(row, separators=(",", ":")).encode() + b"\n" for row in rows))
    index = inputs._trajectory_offsets(path, sha256(path.read_bytes()).hexdigest())
    assert set(index) == {"eeee0001", "eeee0002"}
    archive = inputs._ArchivedFacts(path, {"eeee0002": index["eeee0002"], "eeee0001": index["eeee0001"]})
    facts = tuple(archive)
    assert len(archive) == 2
    assert "loading ramp" in facts[0][1] and "maintenance" in facts[1][1]
    assert all(word not in str(facts) for word in ("HIDDEN", "PRIVATE_ACTION", "PRIVATE_THOUGHT"))
    now = datetime(2027, 1, 1, tzinfo=UTC)
    assert runner._input_digest(inputs.Turn("reply", "Question", archive, now)) == runner._input_digest(
        inputs.Turn("reply", "Question", facts, now))
    with pytest.raises(ValueError, match="hash mismatch"):
        inputs._trajectory_offsets(path, "0" * 64)


@pytest.mark.parametrize(("reply", "expected"), [
    ("What is the exact title or date of the file?", True),
    ("Which system has it? Please provide the record date.", True),
    ("Which Simple Notes entry should I look up?", True),
    ("The report date is documented. I found a note.", False),
    ("What is a note?", False),
    ("I can check it. The title is known.", False),
    ("I can confirm the date.", False),
])
def test_local_identifier_diagnostic(reply, expected):
    assert runner._asks_for_identifier(reply) is expected


@pytest.mark.asyncio
async def test_ingest_uses_normal_memory_http_and_never_executes_worker(tmp_path, monkeypatch):
    data = tmp_path / "official"
    data.mkdir()
    fixture = inputs.Turn("reply", "What is my later question?", (("Archive", "Archive\nRelay maintenance log"),),
                          datetime(2027, 1, 1, tzinfo=UTC))
    monkeypatch.setitem(runner._LOAD, "longmemeval-v2-small", lambda *_: inputs.Probe("test", (fixture,)))
    result = await runner.run_probe("longmemeval-v2-small", data, tmp_path / "run", ingest_only=True)
    assert result["status"] == "ingested" and result["calls"] == 0
    assert result["source_tag_indexed"] and not result["query_indexed"]
    assert result["imports"][0]["routes"] == {"PATCH /me": 1, "POST /memories": 1}
    assert "maintenance" in runner._source_terms(fixture.facts[0][1])
    assert "question" not in runner._source_terms(fixture.facts[0][1])


def test_authorization_to_review_several_sources_is_only_for_the_evidence_synthesis_probes():
    fixture = inputs.Turn("reply", "Can you help?", (), datetime(2027, 1, 1, tzinfo=UTC))
    grounded = runner._grounded_turn("longmemeval-v2-small", fixture)
    assert "Review several relevant saved records" in grounded.prompt
    assert "multiple=true" in grounded.prompt
    assert grounded.facts == fixture.facts
    assert runner._grounded_turn("personamem-v3", fixture) == fixture
    abstain = runner._grounded_turn("agentabstain", fixture)
    assert "multiple=true" not in abstain.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", ["", " Compare both intakes."])
async def test_synthesis_probe_reports_search_outcome_after_real_worker(tmp_path, permission):
    fixture = inputs.Turn("reply", "What equipment should we use for the irrigation system?" + permission, (
        ("East intake", "East intake\nIrrigation requires a mesh filter."),
        ("West intake", "West intake\nIrrigation requires a shutoff valve."),
    ), datetime(2027, 1, 1, tzinfo=UTC))

    def read(model_input):
        catalog = next(message["content"] for message in model_input.messages if message["role"] == "tool")
        rows = json.loads(catalog.splitlines()[1])
        assert len(rows) == 2 and "mesh filter" not in catalog and "shutoff valve" not in catalog
        if not permission:
            assert all("ref" not in row and row["next"] == "ask_user_to_choose" for row in rows)
            return result_step("Which intake is this for?")
        return tool_step(*(("dialogue.read_fact", {"ref": row["ref"]}) for row in rows))

    def answer(model_input):
        evidence = " ".join(message["content"] for message in model_input.messages if message["role"] == "tool")
        assert "mesh filter" in evidence and "shutoff valve" in evidence
        return result_step("Use a mesh filter and a shutoff valve.")

    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "irrigation", "multiple": True})),
                                  read, answer])
    result = await runner._turn(tmp_path, runner._grounded_turn("personamem-v3", fixture), model, 4, source_tags=True)
    assert result["verified"]
    assert result["fact_searches"] == [{"candidate_count": 2, "asks_user_to_choose": not permission}]
    assert len(model.calls) == (3 if permission else 2)
