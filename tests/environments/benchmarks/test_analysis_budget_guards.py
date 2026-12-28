"""Limits and evidence retained when a current-data analysis is short of budget."""
from copy import deepcopy

import pytest

from harness.contracts import Limits, RemainingBudget, Usage
from harness.runtime import context_sizes, messages as msg
from harness.runtime.budget import analysis_delivery_stage, analysis_query_capacity
from harness.runtime.runner import _analysis_receipt_ids, _draft_context


def _round(key, name, text, **kwargs):
    return [msg.Message(role="assistant", tool_calls=[msg.ToolCallPart(id=key, name=name, args={})]).to_dict(),
            msg.tool_result(key, name, text, **kwargs)]


def history():
    return [msg.system("System instructions"), msg.user("User request and sources"),
            *_round("c", "data.connect", "columns " * 3000),
            *_round("q", "data.query", "query_ref: art_" + "a" * 32 + "\nperiod | units\nApril | 5")]


def test_draft_view_preserves_all_user_frames_and_latest_complete_round():
    sequence = history() + [msg.user("A correction supplied after the query")]
    pristine = deepcopy(sequence)
    tools = [msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC]
    cap = context_sizes.measure(sequence, tools).est_tokens - 3000
    view = _draft_context(sequence, tools, cap)
    assert view and context_sizes.measure(view, tools).est_tokens <= cap
    assert sequence == pristine and view[:2] == sequence[:2]
    assert view[-1]["kind"] == "analysis_draft_compression" and sequence[-1] in view
    assert [m for m in view if m["role"] in ("assistant", "tool")] == sequence[4:6]
    assert _analysis_receipt_ids(view) == _analysis_receipt_ids(sequence)


@pytest.mark.parametrize("blocked", ["memory", "artifact", "too_short", "new_query"])
def test_draft_view_refuses_mixed_history_and_missing_latest_query(blocked):
    messages = history()
    if blocked == "memory":
        messages += _round("m", "memory.read", "archive unavailable", is_error=True)
    if blocked == "artifact":
        messages += _round("w", "artifacts.write", "ok\nwrote artifact 'analysis' as art_" + "b" * 32 + " (10 bytes)")
    if blocked == "new_query":
        messages += _round("q2", "data.query", "query_ref: art_" + "b" * 32 + "\n" + "large " * 2000)
    assert _draft_context(messages, [], 30 if blocked == "too_short" else 800) is None


@pytest.mark.parametrize("used", [Usage(model_calls=17), Usage(tool_calls=22), Usage(input_tokens=161_000)])
def test_leave_an_extra_turn_for_an_unverified_first_draft(used):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240_000, timeout_sec=600)
    remaining = RemainingBudget.compute(limits, used, 1)
    costs = dict(work_cost=24_000, submit_cost=21_000, required_tools=1)
    assert analysis_delivery_stage(remaining, limits, **costs) == "finish_checks"
    assert analysis_delivery_stage(remaining, limits, **costs, reserve_revision=True) == "write"


def test_short_query_fits_until_its_replay_would_displace_delivery():
    limits = Limits(max_total_tokens=61_000, max_model_calls=3, max_tool_calls=2)
    before = RemainingBudget.compute(limits, Usage(), 0)
    sizes = dict(work_input=10_000, submit_input=9000, receipt_tokens=2668, draft_output=8192)
    # A short check fits, although reserving a full 4096 or 8192 would be too much.
    cap = analysis_query_capacity(before, limits, **sizes)
    assert 0 < cap < 4096
    for charged, fits in [(cap, True), (cap + 1, False)]:
        spent = Usage(model_calls=1, input_tokens=10_000, output_tokens=charged)
        after = RemainingBudget.compute(limits, spent, 0)
        replay = dict(sizes, work_input=10_000 + charged, submit_input=9000 + charged)
        assert (analysis_query_capacity(after, limits, **replay, dispatched=True) >= 0) is fits


@pytest.mark.parametrize("used, elapsed, fits", [
    (Usage(model_calls=18), 10, False),
    (Usage(tool_calls=23), 10, False),
    (Usage(model_calls=5), 400, False),
    (Usage(model_calls=1), 160, True),
    (Usage(model_calls=17, tool_calls=22), 300, True),
])
def test_query_keeps_two_delivery_turns_and_one_tool(used, elapsed, fits):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240_000, timeout_sec=600)
    remaining = RemainingBudget.compute(limits, used, elapsed)
    cap = analysis_query_capacity(remaining, limits, work_input=10_000, submit_input=9000,
                                  receipt_tokens=2668, draft_output=8192)
    assert (cap > 0) is fits
