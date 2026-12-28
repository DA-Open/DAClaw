"""Advice at two estimated work turns must leave the final decision to the caller."""

import pytest

from harness.runtime import context_sizes, messages as msg
from harness.runtime.analysis_plan import AnalysisPlan, PLAN_KIND
from harness.runtime.budget import MIN_OUTPUT_TOKENS
from harness.runtime.runner import _analysis_receipt_ids, _write_room
from harness.tools.connectors import ARTIFACTS_READ, ARTIFACTS_WRITE, DATA_CONNECT, DATA_QUERY

from .test_analysis_plan import BUDGET, PREVIEW, REF, TOOLS, turn


def advice(*history, turns=2, tools=TOOLS, required=None, actions=False, goal="Sum stock; count stores."):
    plan = AnalysisPlan.draft(goal, required or ["analysis"], required_actions=actions)
    messages = [msg.user("Previous plan", kind=PLAN_KIND),
                msg.tool_result("c", "data.connect", "status: succeeded"), *history]
    artifacts, refs = _analysis_receipt_ids(messages)
    text, choice = plan.turn(messages, tools, artifacts, refs, BUDGET, 1, False, work_turns=turns)
    assert choice is None
    return text


@pytest.mark.parametrize("history", [
    [], list(turn("", label="")), list(turn(PREVIEW, sql="SELECT * FROM orders LIMIT 2")),
    list(turn("0 rows; no rows returned. Columns: sku")),
    list(turn("JOIN grain review: duplicate keys\n" + PREVIEW)),
])
def test_essential_query_gets_the_slot_before_writing(history):
    text = advice(*history)
    assert "Key query now" in text and "Write if supported" not in text
    assert "Key query now" not in advice(*history, turns=3)
    assert "Only essential evidence" in advice(*history, turns=1)


def test_supported_partial_and_recovered_receipts_remain_distinct():
    partial = list(turn(PREVIEW, label="[goals 1]"))
    text = advice(*partial)
    assert "Review unlinked [2]" in text and "Query gaps or flag them" in text
    failed = advice(*partial, *turn("", label="[goals 2]"))
    assert "Review failed calls" in failed and "Query gaps" in failed
    complete = advice(*partial, *turn(PREVIEW, label="[goals 2]"))
    assert "Tags are not verification" in complete and "Write if supported" in complete
    assert "Write if supported" in advice(*turn(PREVIEW, label=""))
    assert "Query gaps" not in advice(*partial, turns=3)


def test_unavailable_outputs_and_tools_do_not_prompt_an_impossible_query():
    assert "Key query now" not in advice(tools=TOOLS - {"data.query"})
    text = advice(*turn(PREVIEW), required=["analysis", "chart"])
    assert "unavailable outputs" in text and "State any gaps" in text
    assert "Write if supported" not in text


def test_existing_write_leaves_only_render_or_submission():
    saved = msg.tool_result("w", "artifacts.write", f"status: succeeded\nwrote artifact 'analysis' as {REF} (90 bytes)")
    history = [*turn(PREVIEW), saved]
    text = advice(*history, required=["analysis", "chart"], tools=TOOLS | {"charts.render"})
    assert "Pending chart. Render if supported." in text
    assert "Submit if complete" in advice(*history)


def test_other_obligations_keep_their_own_windows():
    assert AnalysisPlan.draft("Sum stock.", ["analysis"]) is None
    assert "≤1 work turns" in advice(actions=True)
    assert "≤1 work turns" in advice(goal="Sum; export\nCSV output schema: {}")
    assert "≤1 work turns" in advice(goal="Sum; export with full_csv=true")
    assert "≤1 work turns" in advice(required=["analysis", "other"])
    assert "≤1 work turns" in advice(msg.tool_result("r", "memory.read", "status: succeeded"))


@pytest.mark.parametrize("probe", [
    "SELECT * FROM orders LIMIT 5",
    "SELECT COUNT(*) AS rows_seen FROM orders",
    "SELECT DISTINCT category FROM orders LIMIT 3",
    "SELECT column_name FROM information_schema.columns",
])
def test_a_probe_cannot_turn_a_failed_or_empty_receipt_into_permission_to_drop_query(probe):
    plan = AnalysisPlan.draft("Sum stock; count stores.", ["analysis"])
    for problem in ("", "0 rows; no rows returned. Columns: stock"):
        history = [*turn(PREVIEW), *turn(problem), *turn(PREVIEW, sql=probe, label="")]
        assert not plan.can_finish_report(history, [REF])
        history.extend(turn(PREVIEW, sql="SELECT SUM(stock), COUNT(DISTINCT store) FROM orders"))
        assert plan.can_finish_report(history, [REF])


@pytest.mark.parametrize("max_output", [256, 512, 1536, 4096])
def test_adding_budget_cannot_shrink_the_write_when_more_schemas_fit(max_output):
    submission = msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC
    plan = AnalysisPlan.draft("Find stock; count stores.", ["analysis"])
    tools = [DATA_CONNECT, DATA_QUERY, ARTIFACTS_READ, ARTIFACTS_WRITE, submission]
    history = [msg.user("Check stock."), *turn(PREVIEW)]
    sizes = context_sizes.measure(history, tools)
    thresholds = []
    for remaining in range(500, sizes.est_tokens + 6000, 41):
        offered, cost, cap = _write_room(history, tools, sizes, remaining, plan, max_output)
        room = min(max_output, cap, remaining - cost.est_tokens)
        if room >= MIN_OUTPUT_TOKENS:
            thresholds.append((room, len(offered)))
            assert cost == context_sizes.measure(history, offered)
    assert {count for _, count in thresholds} == {2, len(tools)}
    assert all(a[0] <= b[0] for a, b in zip(thresholds, thresholds[1:]))
    assert not plan.can_finish_report(list(turn(PREVIEW, label="[goals 1]")), [REF])
