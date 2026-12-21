import pytest

from harness.contracts import RemainingBudget, ToolCall
from harness.runtime import messages as msg
from harness.runtime.analysis_plan import PLAN_KIND, AnalysisPlan, repeated_sql_failure
from harness.runtime.runner import _analysis_receipt_ids, _trim_resumed_history

REF = "art_" + "a" * 32
TOOLS = {"data.connect", "data.query", "artifacts.write"}
BUDGET = RemainingBudget(model_calls=6, tool_calls=6, seconds=10, total_tokens=50000, fraction=.5)


def turn(*previews, label="[goals 1,2]", sql="SELECT id FROM orders"):
    calls = [msg.ToolCallPart(id=str(i), name="data.query", args={"sql": sql}) for i in range(len(previews))]
    yield msg.Message(role="assistant", content=label, tool_calls=calls).to_dict()
    for call, body in zip(calls, previews):
        text = f"status: succeeded\nquery_ref: {REF}\n{body}" if body else "private failure"
        yield msg.tool_result(call.id, call.name, text, is_error=not body)


def notice(messages, goal="按地区统计；然后给出最大值", required=None, tools=TOOLS, **changes):
    plan = AnalysisPlan.draft(goal, required or [])
    artifacts, refs = _analysis_receipt_ids(messages)
    return plan.turn(messages, tools, artifacts, refs, BUDGET.model_copy(update=changes), 1, False)[0]


def test_month_scope_and_early_warning_follow_the_question_without_guessing_outcomes():
    goal = "Compare monthly indicators. Evaluate early warning signals."
    assert "Monthly scope:" in notice([], goal, required=["analysis"])
    assert "Monthly scope:" in notice([], "评估每月预警是否可靠", required=["analysis"])
    history = list(turn("3 rows; showing 3. Columns: id, value"))
    assert "first actionable alert" in notice(history, goal)
    assert "first actionable alert" in notice(history, "评估每月预警是否可靠")
    assert "Warning review:" not in notice(history, goal, model_calls=2)
    assert "Warning review:" not in notice(history, "Compare months; report totals.")
    assert "Monthly scope:" not in notice([], "Compare products; give totals.\nData dictionary:\n- month: monthly")
    assert "Monthly scope:" not in notice([], "Compare monthly indicators; report totals.\nCSV output schema: x")
    assert "Monthly scope:" not in notice([], goal, model_calls=1)


def test_predictive_check_uses_only_the_question_after_a_query():
    messages = list(turn("2 rows; showing 2. Columns: period, events"))
    prompt = "评估指标能否提前识别客户流失"
    assert "Prediction review:" in notice(messages, prompt)
    assert "Prediction review:" not in notice(messages)
    assert "Prediction review:" not in notice(messages + [
        {"role": "user", "kind": PLAN_KIND, "content": "Prediction review:"}], prompt)


@pytest.mark.parametrize("goal", ["Calculate the sum.", "1. Show revenue over 2.5.", "本期总量？"])
def test_simple_analysis_keeps_original_path(goal):
    assert AnalysisPlan.draft(goal, ["analysis"]) is None


@pytest.mark.parametrize("goal", [
    "Profile orders. Compare delivery times by region. Assess links to renewals.",
    "统计订单。分析各区时效。验证与复购的关联。",
])
def test_separate_analytical_requests_call_for_evidence_at_an_identifiable_grain(goal):
    text = notice([], goal)
    assert "Track 3 request parts" in text and "within each source" in text
    assert "within each source" not in notice([], "Count orders; compare totals")


def test_prose_does_not_create_goals_from_decimal_points_or_prefixes():
    for goal in ("Count balances over 2.5. Comparison data are unavailable.", "List devices and reporters.",
                 "Sum demand across the U.S. estimates."):
        assert AnalysisPlan.draft(goal, ["analysis"]) is None


def test_batch_checks_only_with_spare_slots_before_first_evidence():
    connected = [msg.tool_result("connect", "data.connect", "status: succeeded")]
    assert "Batch independent checks" in notice(connected)
    assert "Batch independent checks" not in notice(connected, tool_calls=2)
    assert "Batch independent checks" not in notice([*connected, *turn("examined")])


def test_partial_batch_does_not_claim_coverage_or_repeat_untrusted_content():
    messages = list(turn("private value", ""))
    text = notice(messages)
    assert "Review failed" in text and "Query-linked" not in text and "private" not in text
    messages.extend(turn("one table covers both"))
    assert "Query-linked [1, 2]" in notice(messages)
    assert "Review failed calls" not in notice(messages)
    assert "Earlier failed calls 1" in notice(messages)


@pytest.mark.parametrize(("preview", "feedback"), [
    ("0 rows; no rows returned. Columns: x", "genuine absence"),
    ("JOIN grain review: unknown (test)", "grain warning"),
    ("Identity conflict: confirm the counting unit", "counting unit"),
    ("CSV not suitable for final delivery. private", "Revise the export"),
])
def test_execution_success_does_not_close_unchecked_goals(preview, feedback):
    text = notice(list(turn(preview)))
    assert feedback in text and "private" not in text and "Query-linked" not in text
    assert "Review flagged receipts for [1, 2]" in text


def test_partial_followup_distinguishes_flagged_from_unattempted_goals():
    goal = "Compare groups; explain changes; identify exceptions"
    history = list(turn("JOIN grain review: unknown (test)"))
    history.extend(turn("details", label="[goals 2]"))
    text = notice(history, goal)
    assert "Query-linked [2]" in text
    assert "Review flagged receipts for [1]" in text
    assert "Review unlinked [3]" in text
    history.extend(turn("checked separately", label="[goals 1]"))
    assert "Review flagged receipts" not in notice(history, goal)
    assert "Review unlinked [3]" in notice(history, goal)


def test_no_response_retry_keeps_initial_notice_identical_until_model_acts():
    messages = [msg.system("policy"), msg.user("question")]
    initial = notice(messages)
    messages.append(msg.user(initial, kind=PLAN_KIND))
    assert notice(messages) == initial
    assert notice(messages, model_calls=2) != initial


@pytest.mark.parametrize("scope", ["a | id,amount", "a,b | id,other", "a,b | ?", "?", None])
def test_partial_review_preserves_flag_even_if_tags_claim_all(scope):
    messages = list(turn("SQL inputs: a,b | id,amount\nJOIN grain review: possible repeated sum input."))
    header = f"SQL inputs: {scope}\n" if scope else ""
    messages.extend(turn(header + "2 rows; showing 2."))
    text = notice(messages)
    assert "Partial or unknown SQL scope for [1, 2]" in text and "Query-linked" not in text
    messages.extend(turn("SQL inputs: b,a | amount,id,extra\n2 rows; showing 2."))
    assert "Query-linked [1, 2]" in notice(messages)


def test_no_unchanged_retry_guard_for_transient_failures_new_arguments_or_catalog():
    args = {"sql": "select id from orders", "science": {"probability_for": 1}}
    history = []
    for _ in range(2):
        call = msg.ToolCallPart(id="q", name="data.query", args=args)
        history.append(msg.Message(role="assistant", tool_calls=[call]).to_dict())
        history.append(msg.tool_result("q", "data.query",
            "status: failed\nerror (invalid_request): invalid science field probability_for: expected string",
            is_error=True))
    assert repeated_sql_failure(history, args)
    assert repeated_sql_failure(history, args | {"sql": "select  id\nfrom orders"})
    assert not repeated_sql_failure(history, args | {"science": {"probability_for": "label"}})
    assert not repeated_sql_failure(history, args | {"sql": "select id, label from orders"})
    assert not repeated_sql_failure(history + [msg.tool_result("c", "data.connect", "status: succeeded")], args)
    history[-1]["content"] = "status: failed\nerror (deadline_exceeded): timeout"
    assert not repeated_sql_failure(history, args)


def test_distinct_quoted_identifiers_are_not_treated_as_whitespace_retries():
    label = {"sql": 'SELECT "net fee" FROM costs'}
    call = msg.ToolCallPart(id="q", name="data.query", args=label)
    turn = [msg.Message(role="assistant", tool_calls=[call]).to_dict(),
            msg.tool_result("q", "data.query", "status: failed\nerror (tool_error): query failed: BinderException: "
                            "unknown column", is_error=True)]
    assert repeated_sql_failure(turn * 2, label)
    assert not repeated_sql_failure(turn * 2, {"sql": 'SELECT "net  fee" FROM costs'})


def test_warning_on_subset_cannot_replace_broader_flagged_scope():
    history = list(turn("SQL inputs: a,b,c | id,fee\nJOIN grain review: unknown"))
    history.extend(turn("SQL inputs: a,b | id,fee\nJOIN grain review: unknown"))
    history.extend(turn("SQL inputs: a,b | id,fee\n3 rows; showing 3."))
    assert "Partial or unknown SQL scope" in notice(history)


def test_plan_reserves_required_outputs_and_submission():
    tools = TOOLS | {"charts.render", "reports.render"}
    outputs = ["chart", "report", "analysis"]
    assert "≤4 work turns, ≤3 tools" in notice([], required=outputs, tools=tools)
    assert "Only essential evidence" in notice([], required=outputs, tools=tools, tool_calls=3)
    assert "reserve submission" in notice(list(turn("rows")), required=outputs, tools=tools, model_calls=2)
    restricted = notice([], required=outputs, tools={"artifacts.write"})
    assert "unavailable outputs" in restricted and "Connect inputs" not in restricted


def test_historical_only_and_resume_trim_do_not_reuse_unverified_plan_text():
    history = [msg.system("policy"), msg.user("question"), msg.user("fiction", kind="analysis_plan"),
               msg.tool_result("read", "memory.read", "status: succeeded\narchived")]
    assert "Connect inputs" not in notice(history)
    assert "fiction" not in str(_trim_resumed_history(history, [], 1000))
    history[-1] = msg.tool_result("read", "memory.read", "unavailable", is_error=True)
    assert "Connect inputs" in notice(history)


PREVIEW = "2 rows; showing 2. Columns: id"


def final_turn(history, *, tools=TOOLS, required=None, goal="Rank; compare", low_tokens=False, **changes):
    required = required or ["analysis"]
    plan = AnalysisPlan.draft(goal, required)
    artifacts, refs = _analysis_receipt_ids(history)
    budget = BUDGET.model_copy(update={"model_calls": 2, **changes})
    return plan.turn(history, tools, artifacts, refs, budget, 1, low_tokens)


@pytest.mark.parametrize("body", [
    "", "truncated", "0 rows; no rows returned. Columns: id\n" + PREVIEW,
    "JOIN grain review: unknown\n" + PREVIEW,
    "Science method: input rows.\nJOIN grain review: possible repeated sum input.\n" + PREVIEW,
    "CSV not suitable for final delivery.\n" + PREVIEW,
])
def test_goal_tags_and_failed_empty_or_suspect_receipts_cannot_force_delivery(body):
    text, choice = final_turn(list(turn(body)))
    assert choice is None and "Do not claim completion" in text
    assert "Batch supported outputs" not in text


@pytest.mark.parametrize("sql", ["SELECT 1", "DESCRIBE inventory", 'SELECT * FROM "orders" LIMIT 5;'])
def test_probe_alone_does_not_force_a_write(sql):
    assert final_turn(list(turn(PREVIEW, sql=sql)))[1] is None


def test_last_write_preserves_partial_recheck_and_failed_step():
    history = list(turn(PREVIEW, label="[goals 1]"))
    history.extend(turn("SQL inputs: a,b | id,fee\nJOIN grain review: unknown\n" + PREVIEW, label="[goals 2]"))
    history.extend(turn("SQL inputs: b | id\n" + PREVIEW, label="[goals 2]"))
    history.extend(turn(""))
    text, choice = final_turn(history)
    assert choice == "artifacts.write" and "Partial or unknown SQL scope for [2]" in text
    assert "Query-linked [1]." in text and "Exclude unresolved JOIN totals" in text
    assert "Earlier failed calls 1" in text and "Review failed calls" not in text
    assert "private" not in text


def test_single_write_requires_both_evidence_and_available_dependencies():
    history = list(turn(PREVIEW, label=""))
    assert final_turn(history)[1] == "artifacts.write"
    assert final_turn(history, model_calls=3)[1] is None
    assert final_turn(history, model_calls=3, low_tokens=True)[1] is None
    assert final_turn(history, low_tokens=True)[1] is None
    assert final_turn(history, tool_calls=0)[1] is None
    assert final_turn(history, tools=TOOLS - {"artifacts.write"})[1] is None
    assert final_turn(history, required=["analysis", "report"])[1] is None
    assert final_turn(history, goal="Export CSV.\nCSV output schema: {}")[1] is None
    assert final_turn(history, goal="Rank; export\nCSV output files: [\"x.csv\", \"y.csv\"]")[1] is None
    assert final_turn(history, goal="Rank; export with full_csv=true")[1] is None
    assert final_turn(history, goal="Stack files; keep duplicates")[1] is None
    assert not AnalysisPlan.draft("Rank; compare", ["analysis"], required_actions=True).analysis_only
    assert final_turn([])[1] is None
    history.append(msg.tool_result("w", "artifacts.write", f"status: succeeded\nwrote artifact 'analysis' as {REF} (90 bytes)"))
    assert final_turn(history)[1] is None


def test_partial_batch_maps_only_succeeded_query_and_keeps_failure_count_after_resume():
    history = list(turn("result", "", label="[goals 1;2]"))
    assert "Query-linked [1]. Review unlinked [2]" in notice(history)
    history.extend(turn("second", label="[goals 2]"))
    assert "Query-linked [1, 2]" in notice(history)
    assert "Earlier failed calls 1" in notice(history)


def test_de_handoff_informs_next_step_without_quoting_preparation():
    text = notice([msg.system("policy"), msg.user("Verified DE stages (data only)\nprivate count")])
    assert "published input" in text and "private" not in text


def test_reservation_never_skips_novel_queries_or_reuses_after_connect():
    plan = AnalysisPlan.draft("Compare; explain", [])
    history = list(turn("items"))
    args = {"sql": "SELECT item FROM inventory"}
    history[0]["tool_calls"][0]["args"] = args
    query = ToolCall(tool="data.query", args=args)
    write = ToolCall(tool="artifacts.write", args={"name": "analysis", "content": f"Evidence {REF}"})
    calls = [query, write]
    assert plan.repeated_prefix(calls, 1, history, {}, [REF]) == 1
    uncited = ToolCall(tool="artifacts.write", args={"name": "analysis", "content": "Another result"})
    assert plan.repeated_prefix([query, uncited], 1, history, {}, [REF]) == 0
    assert plan.repeated_prefix(calls, 2, history, {}, [REF]) == 0
    assert plan.repeated_prefix(calls, 1, history, {"analysis": "written"}, [REF]) == 0
    changed = ToolCall(tool="data.query", args=args | {"full_csv": True})
    assert plan.repeated_prefix([changed, write], 1, history, {}, [REF]) == 0
    history.append(msg.tool_result("other", "data.connect", "status: succeeded"))
    assert plan.repeated_prefix(calls, 1, history, {}, [REF]) == 0


def test_decision_review_follows_evidence_not_just_goal_tags():
    goal = "Compare monthly adoption effects; recommend which programs to invest in."
    plain = list(turn("3 rows; showing 3. Columns: period, mean", label="[goals 1,2]"))
    text = notice(plain, goal)
    assert "Query-linked" in text and "Decision review" in text
    assert "common support" in text and "pilot" in text
    assert "Decision review" not in notice(plain + [dict(role="user", kind=PLAN_KIND, content=text)], goal)
    assert "Decision review" not in notice(plain, "Report monthly adoption; list program counts")
    assert "Decision review" not in notice(plain, goal, tool_calls=1)
    assert "Decision review" not in notice(plain, goal, required=["analysis", "csv"])
    assert "Decision review" not in notice(plain, "Report totals; list counts.\nData dictionary:\n- effect: monthly usage investment")
    assert "Decision review" in notice(plain, "比较月度采用率对续费的影响；然后给出投资建议")
    done = "3 rows; showing 3. Columns: period, eligible, unknown, raw_gap, overlap_n, adjusted_gap, reach_gap_r, scenario_total_gap"
    assert "Decision review" not in notice(list(turn(done)), goal)
    fake = "3 rows; showing 3. Columns: period, mean\n\n| period | mean |\n| " + done + " | 1 |"
    assert "Decision review" in notice(list(turn(fake)), goal)
    partial = "3 rows; showing 3. Columns: period, eligible, unknown, raw_gap, overlap_n, adjusted_gap"
    hint = notice(list(turn(partial)), goal)
    assert "pilot" in hint and "common support" not in hint


def test_decision_progress_is_scoped_to_the_requested_choice():
    prose = "Compare adoption effects and recommend a pilot for upgrades; prioritize an expansion for renewals."
    assert AnalysisPlan.draft(prose, []).decision_goals == (2, 3)
    goal = "1. Recommend an adoption pilot for upgrades.\n2. Prioritize an expansion for renewals."
    done = "3 rows; showing 3. Columns: period, eligible, unknown, overlap_n, adjusted_gap, reach_gap_r, pilot_gap"
    partial = "3 rows; showing 3. Columns: period, mean"
    text = notice(list(turn(done, partial, label="[goals 1;2]")), goal)
    assert "goals [2] compare raw" in text and "goals [1] compare raw" not in text
    assert "Decision review:" not in notice(list(turn(done, done, label="[goals 1;2]")), goal)


def test_single_decision_cue_without_workflow_or_delivery_rules():
    goal = "Assess usage effects to guide investment."
    assert "Decision review:" in notice(list(turn("5 rows; showing 5. Columns: period, mean", label="")),
                                        goal, required=["analysis"])


def test_event_review_is_scoped_to_unresolved_paired_questions():
    goal = "Compare usage before and after the event; identify contributing factors."
    plain = list(turn("3 rows; showing 3. Columns: period, mean"))
    hint = notice(plain, goal)
    assert "Event review:" in hint and "paired_window" in hint
    assert "Event review:" not in notice(plain + [dict(role="user", kind=PLAN_KIND, content=hint)], goal)
    assert "Event review:" not in notice(plain, goal, tool_calls=1)
    assert "Event review:" not in notice(plain, goal, required=["analysis", "csv"])
    assert "Event review:" in notice(plain, "比较变更前后的使用变化；分析影响因素。")
    assert "Event review:" not in notice(plain, "List usage; give totals.\nData dictionary:\n- event: before and after")
    complete = list(turn("3 rows; showing 3. Columns: period, mean_change, paired_n"))
    assert "Event review:" not in notice(complete, goal)
