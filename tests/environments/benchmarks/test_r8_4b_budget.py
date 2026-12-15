"""Paired, fixed-response cost and safe refusal checks for R8-4B."""
import pytest

from harness.action_planner import Action, CompletionCheck, Observation, RequiredGoal, pursue
from harness.contracts import Actor
from harness.cross_app import Conflict, Unconfirmed
from tests.environments.benchmarks.test_r8_4a_completion import FILTER, action, exercise, page


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [10, 6])
async def test_fixed_page_batch_comparison_keeps_verified_branch_and_hard_budget(monkeypatch, tmp_path, cap):
    begin = [action("inventory.remove", item_id="old"), action("inventory.list", **FILTER)]
    end = [action("inventory.retain", item_id="best"), action("finish", answer="Report the outcome.")]
    separate, separate_calls, separate_rows = await exercise(monkeypatch, tmp_path / "one", [
        *begin, page(), page(1), *end,
    ], cap=cap)
    batch, batch_calls, batch_rows = await exercise(monkeypatch, tmp_path / "batch", [
        *begin, page(count=2), *end,
    ], cap=cap)
    assert separate_rows == batch_rows == ["left", "right", "best"]
    assert batch["status"] == "submitted" and batch["completion"] == "complete" and batch["model_calls"] == 5
    assert [name for name, _ in batch_calls] == [
        "inventory.remove", "inventory.list", "read_result", "inventory.retain", "finish",
    ]
    if cap == 10:
        assert separate["status"] == "submitted" and separate["completion"] == "complete"
        assert separate["model_calls"] == 6 and len(separate_calls) == len(batch_calls) + 1
    else:
        assert separate["status"] == "incomplete" and separate["stop_reason"] == "closing_action_unavailable"
        assert separate["model_calls"] == 5 and all(name != "inventory.retain" for name, _ in separate_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", ["conflict", "unknown", "false_finish"])
async def test_shared_loop_retries_known_non_commit_only(committed):
    owner = Actor(scope_id="isolated", actor_id="requester")
    seen = []
    completion = CompletionCheck("source-v1", (RequiredGoal("write", "Output", "write", "commit", {"id": "report"}),))

    async def decide(history):
        name = "finish" if committed == "false_finish" else "commit"
        return Action(name, {"id": "report"})

    async def dispatch(actor, action, key):
        seen.append((actor, key))
        if committed == "conflict" and len(seen) == 1:
            raise Conflict
        return Observation("receipt", terminal=committed != "unknown", verified_write=committed == "conflict")

    call = pursue(owner, "bound-operation", {"commit": "", "finish": ""}, decide, dispatch,
                   lambda actor, _: actor == owner, max_steps=4, timeout=2, completion=completion)
    if committed == "conflict":
        trace = await call
        assert len(trace) == len(seen) == 2
    else:
        with pytest.raises(Unconfirmed):
            await call
        assert len(seen) == 1
