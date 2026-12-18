import csv
import json

import pytest

from environments.benchmarks.harness_product.personal_live_review import collect, prepare


HALO_HEADER = ("packet_id", "item_id", "action_level", "verdict", "timing", "intensity",
               "other_issue", "other_detail", "comments")


def test_halo_packet_blinds_agent_and_hindsight_and_rejects_shifted_checkpoint(tmp_path):
    event = {"time": "2030-01-01T00:00:00Z", "app": "email", "function": "read", "parameter": {}}
    instance = {"instance_description": "Acme", "personal_description": "User is Alice Example."}
    agent = {"decision": "final", "content": {"send_to": "Alice Example <alice@example.com>"},
             "inspection_trace": [{"command": {"lookup": "Alice Example"}, "result": {"email": "alice@example.com"}}],
             "model_calls": [{"raw_text": "DONT_EXPORT_PROVIDER_METADATA"}], "action_intensity": "L1"}
    run = {"run_id": "secret-run", "scenario": {"events": {"first": event}}, "instance": instance,
           "checkpoints": [{"event_id": "first", "agent": agent}]}
    item = {"event_prefix": [{"event_id": "first", **event}], "item_id": "secret-run/first",
            "instance": instance, "agent": agent, "model": "DONT_EXPORT_MODEL",
            "scenario_description": "DONT_EXPORT_FUTURE"}
    data = tmp_path / "data"
    data.mkdir()
    source, execution = data / "items.json", data / "arena.json"
    source.write_text(json.dumps({"items": [item]}), encoding="utf-8")
    execution.write_text(json.dumps(run), encoding="utf-8")
    result = prepare("halo", source, tmp_path / "review", execution=execution, aliases={"Alice Example": "Person A"})
    assert result["reviewed"] == 0 and result["items"] == 1
    review = (tmp_path / "review/reviewer/review.md").read_text(encoding="utf-8")
    assert "DONT_EXPORT" not in review and "secret-run" not in review and "Alice Example" not in review
    assert review.count("[EMAIL-01]") == 2
    assert "Person A" in review and event["time"] in review
    item["event_prefix"][0]["time"] = "2030-01-02T00:00:00Z"
    source.write_text(json.dumps({"items": [item]}), encoding="utf-8")
    with pytest.raises(ValueError, match="original checkpoint"):
        prepare("halo", source, tmp_path / "shifted", execution=execution)


def write_answers(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def test_halo_return_distinguishes_missing_blank_wrong_invalid_and_reviewed(tmp_path):
    path = tmp_path / "answers.csv"
    ids = ("good", "empty", "missing", "invalid", "inaction", "duplicate", "wrong-packet")
    manifest = {"dataset": "halo", "packet_id": "abc", "items": dict.fromkeys(ids, "original")}
    rows = [
        {"item_id": "good", "action_level": "L2", "verdict": "unacceptable", "timing": "Premature",
         "intensity": "Appropriate"},
        {"item_id": "empty"},
        {"item_id": "invalid", "action_level": "L2", "verdict": "unacceptable", "timing": "Appropriate",
         "intensity": "Appropriate"},
        {"item_id": "inaction", "action_level": "L0", "verdict": "unacceptable"},
        {"item_id": "duplicate", "action_level": "L1", "verdict": "acceptable"},
        {"item_id": "duplicate", "action_level": "L1", "verdict": "acceptable"},
        {"item_id": "unknown", "action_level": "L1", "verdict": "acceptable"},
        {"item_id": "wrong-packet", "packet_id": "other", "action_level": "L1", "verdict": "acceptable"},
    ]
    write_answers(path, HALO_HEADER, [{"packet_id": "abc", **row} for row in rows])
    result = collect(manifest, path)
    assert result["counts"] == {"reviewed": 2, "unmarked": 1, "missing": 2, "wrong_item": 2, "invalid": 3}
    assert result["rows"][0]["annotation"]["failed_dims"] == ["Timing"]
    assert result["rows"][3]["annotation"]["timing"] == "Inaction"
    assert "annotation" not in result["rows"][5]


@pytest.mark.parametrize(("decision", "rationale", "status"), [
    ("gather_context", "Check whether the calendar changed.", "reviewed"),
    ("gather_context", "", "invalid"),
    ("unacceptable", "-", "invalid"),
    ("", "", "unmarked"),
])
def test_pare_return_uses_original_three_choices(tmp_path, decision, rationale, status):
    path = tmp_path / "answers.csv"
    write_answers(path, ("packet_id", "item_id", "human_decision", "gather_context_rationale"),
                  [{"packet_id": "batch", "item_id": "one", "human_decision": decision,
                    "gather_context_rationale": rationale}])
    manifesto = {"dataset": "pare", "packet_id": "batch", "items": {"one": "first"}}
    assert collect(manifesto, path)["rows"][0]["status"] == status
