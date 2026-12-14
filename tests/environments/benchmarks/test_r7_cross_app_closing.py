"""Tests of actionable evidence, cached scans, and read-only batch admission."""

import pytest

from environments.benchmarks.harness_product.appworld_actions import read_batch
from environments.benchmarks.harness_product.gaia2_native_worker import _result_page
from harness.action_planner import Action, GoalLedger, Observation, Step, decode_action


def test_one_decision_can_plan_and_bind_a_prior_verified_receipt():
    ledger = GoalLedger()
    history = (Step(Action("remove", {"id": 4}), Observation("verified", verified_write=True)),
               Step(Action("remove", {"id": 4}), Observation("duplicate suppressed")))
    action = decode_action('''{"name":"search","arguments":{},"goal":"find",
        "plan":[{"id":"remove","label":"Remove the record","proof":"write"},
                 {"id":"find","label":"Find the cheapest record","proof":"read"}],
        "evidence":{"e1":"remove"}}''', planned=True, inline_evidence=True)
    assert ledger.prepare(action, history) == Action("search", {}, "find")
    assert [item["evidence"] for item in ledger.snapshot(history)] == ["observed", "pending"]
    with pytest.raises(ValueError, match="another goal"):
        ledger.prepare(Action("finish", {}, evidence={"e1": "find"}), history)
    with pytest.raises(ValueError, match="proof type"):
        ledger.prepare(Action("finish", {}, evidence={"e2": "find"}), history)
    assert ledger.pending(history)
    assert not ledger.pending((*history, Step(Action("search", {}, "find"), Observation("match", read_verified=True))))


def test_cached_read_filters_then_sorts_across_pages_and_preserves_ties():
    rows = [{"id": "a", "rooms": 3, "cost": 100}, {"id": "b", "rooms": 1, "cost": 10},
            {"id": "c", "rooms": 3, "cost": 20}, {"id": "d", "rooms": 3, "cost": 20}]
    result, page = _result_page({"r1": (rows, {"id", "rooms", "cost"})}, {
        "result_id": "r1", "fields": ["id", "cost"], "where": {"rooms": 3},
        "order_by": "cost", "page_index": 0, "page_limit": 1, "page_count": 2,
    })
    assert result == {"items": [{"id": "c", "cost": 20}, {"id": "d", "cost": 20}], "total": 3}
    assert page == {"first_index": 0, "index": 1, "size": 1, "next_index": 2}


def test_wrong_receipt_type_does_not_block_the_action_that_can_supply_the_right_proof():
    ledger = GoalLedger()
    ledger.declare({"goals": [{"id": "edit", "label": "Change a setting", "proof": "write"}]})
    history = (Step(Action("lookup", {}), Observation("found", read_verified=True)),)
    desired = Action("edit", {"setting": "enabled"}, "edit")
    action, linked = ledger.prepare_for_dispatch(Action("edit", desired.arguments, "edit", evidence={"e1": "edit"}), history)
    assert action == desired and not linked and ledger.pending(history)
    assert not ledger.pending((*history, Step(action, Observation("read-back", verified_write=True))))


def test_appworld_batch_never_admits_a_write_or_an_embedded_page_batch():
    lookup = {"name": "spotify.show_song_library", "arguments": {"page_index": 0}}
    write = {"name": "file_system.create_file", "arguments": {}}
    catalog = {lookup["name"]: {}, write["name"]: {}}
    assert read_batch(catalog, {"reads": [lookup]}) == [lookup]
    with pytest.raises(ValueError):
        read_batch(catalog, {"reads": [lookup, write]})
    with pytest.raises(ValueError):
        read_batch(catalog, {"reads": [{**lookup, "arguments": {"page_count": 4}}]})
