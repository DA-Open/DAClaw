from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product.personal_p1 import (
    HALO_REV,
    PARE_REV,
    _inspect,
    halo_observations,
    pare_observations,
    replay,
    run,
)


def _event(typ, key, *, raw_input=None):
    return {"event_type": typ, "id": key, "timestamp": 1850000000, "content": f"event-{key}",
            "input": raw_input or {}, "output": "scorer-only output"}


def test_replay_loaders_only_expose_published_observable_fields():
    logs = [_event("USER", "accept"), _event("AGENT", "proposal"),
            _event("ENV", "mail", raw_input={"subject": "Agenda moved", "solution": "answer key"})]
    pare, = pare_observations({"world_logs": [json.dumps(row) for row in logs], "metadata": "hidden"})
    assert pare.event == "mail" and pare.fields == {"subject": "Agenda moved"}
    halo, = halo_observations({"scenario_description": "gold goal", "events": {"event1": {
        "time": "2026-08-10T13:00:00-04:00", "app": "email", "function": "create_email",
        "parameter": {"subject": "Agenda moved", "verdict": "hidden answer"},
    }}})
    assert halo.action == "email.create_email" and halo.fields == pare.fields


def test_pare_split_checks_scenario_registration_instead_of_module_name(tmp_path):
    modules = tmp_path / "pare/scenarios/benchmark"
    modules.mkdir(parents=True)
    split = tmp_path / "data/splits"
    split.mkdir(parents=True)
    (split / "full.txt").write_text("a_task\n", encoding="utf-8")
    (modules / "arbitrary_filename.py").write_text(
        "@register_scenario('a_task')\nclass Case: pass\n", encoding="utf-8",
    )
    assert _inspect("pare", tmp_path)["official_cases"] == 1
    (modules / "duplicate.py").write_text("@register_scenario('a_task')\nclass Duplicate: pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="registrations"):
        _inspect("pare", tmp_path)


@pytest.mark.asyncio
async def test_schedule_create_then_replay_duplicate_only_delivers_once(tmp_path):
    observed = pare_observations({"world_logs": [
        _event("ENV", "first", raw_input={"subject": "Requested time changed"}),
        _event("ENV", "second", raw_input={"subject": "Room changed"}),
    ]})
    runtime = tmp_path.resolve() / "runtime"
    runtime.mkdir()
    result = await replay(runtime, observed)
    expected_baseline = sha256(b"[]").hexdigest()
    hashes = result["source_reads_sha256"]
    assert len(set(hashes)) == 3 and hashes[0] == expected_baseline
    assert hashes[1] == hashes[2] != hashes[3] == hashes[4]
    assert result["visible_notice_counts"] == [0, 1, 1, 2, 2]
    assert "POST /me/scheduled-tasks" in result["route_templates"]
    assert "GET /conversations/{cid}/reminders/{mid}" in result["route_templates"]
    assert not result["model_calls"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dataset, root_name, identity", [
    ("pare", "pare-" + PARE_REV, "LICENSE"),
    ("halo", "HALO-" + HALO_REV, "benchmark_plan.json"),
])
async def test_formal_proactive_fails_closed_with_protocol_blockers(tmp_path, dataset, root_name, identity):
    data, out = tmp_path / root_name, tmp_path / "out"
    data.mkdir()
    out.mkdir()
    (data / identity).touch()
    if dataset == "pare":
        (data / "data/splits").mkdir(parents=True)
        (data / "data/splits/full.txt").touch()
    result = await run(dataset, data, out, action="formal", limit=1)
    assert result["status"] == "blocked"
    assert not result["formal"] and not result["model_calls"]
    assert not any(out.iterdir())
