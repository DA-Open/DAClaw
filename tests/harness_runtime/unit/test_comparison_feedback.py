"""Scope checks use the executed projection and the delivered message, never a data label alone."""
from types import SimpleNamespace

import duckdb
import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidence
from harness.runtime import messages as msg
from harness.runtime.analysis_plan import PLAN_KIND
from harness.tools.connectors import data, data_sql, science

from .test_analysis_plan import notice, turn
from .test_analysis_repeat_bindings import monthly

GOAL = "Compare monthly course adoption and renewal and recommend a pilot."
ROWS = "1 rows; showing 1. Columns: eligible, eligible_conflicts"
ALERT = "Comparison limits: chronology\n" + ROWS


def limits(sql):
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE logs AS SELECT * FROM (VALUES (1, 7, 4, 1), (1, 2, 5, 0)) t(id, a, b, flag)")
        result = data.run_readonly(con, sql)
        output = dict(columns=result.columns, row_count=result.row_count, csv=data._to_csv(result.columns, result.rows),
                      series_numeric_columns=result.columns, data_quality={})
        data_sql._sql_hints(con, [SimpleNamespace(tables={}, primary="logs", path="synthetic")], sql, output,
                            locked_paths={"logs"}, rows=result.rows, budget_expired=lambda: False)
        return sorted(data._comparison_limits(output))


@pytest.mark.parametrize("expr", [
    "count(*) filter(where a>b) AS crosses", "count_if(a>b) violates",
    "coalesce(count_if(a>b),0) AS hits", "sum(case when a>b then 1 else 0 end) AS matches",
])
def test_outer_ordered_counts_review_unit_independently_of_alias(expr):
    assert limits(f"select count(*) as n, {expr} from logs") == ["ordering"]


@pytest.mark.parametrize("expr", [
    "count_if(flag=1) as eligible_conflicts", "count(*) as eligible_conflicts",
    "sum(case when a>b then 2 else 0 end) as eligible_conflicts",
    "count(*) filter(where a>a) as eligible_conflicts",
    "count_if(a>b)+1 as eligible_conflicts", "max(a>b) as eligible_conflicts",
])
def test_alias_or_derived_value_does_not_establish_conflicts(expr):
    assert not limits(f"select count(*) as eligible, {expr} from logs")


def test_distinct_keys_do_not_become_a_row_denominator():
    assert not limits("select count(distinct id) eligible, count(*) filter(where flag=0 and a>b) overlap_n from logs")
    assert limits("select count(distinct id) eligible, count(*) filter(where a>b) eligible_conflicts from logs") == ["ordering"]


def test_calendar_cast_review_is_independent_of_event_names():
    sql = """select count(*) as observations, count(*) FILTER (WHERE
       cast('2025-01-0'||a as date) > cast('2025-01-0'||b as date)) as x from logs"""
    # Computed strings have no direct source column. Never guess the calendar semantics.
    assert not limits(sql)
    dated = """select count(*) as observations, count(*) FILTER (WHERE
        try_cast(e as timestamp) >= try_cast(f as timestamp)+interval 1 day) as x
        from (select '2025-01-0'||a as e, '2025-01-0'||b as f from logs)"""
    assert limits(dated) == ["chronology"]


def test_missing_activity_and_missing_tracking_are_not_interchangeable():
    spec = dict(method="stratified", key="id", group="band", target="y", features=["used"],
                window=dict(start="2025-01-01", end="2025-02-01", active_on="active",
                            observed="tracking", candidate="item"))
    columns = ["id", "band", "y", "active", "tracking", "item", "used"]
    rows = [("a", "S", 7, "2025-01-05", 1, "course", "2025-01-01"),
            ("b", "S", 6, "2025-01-05", 1, None, None), ("c", "S", 4, None, 1, None, None)]
    source = data.ReadonlyResult(columns, rows, len(rows), False, data._to_csv(columns, rows))
    result, audit = science.compute(spec, source)
    ref = "source"
    ev = AnalysisEvidence(SimpleNamespace(scope_id="a", actor_id="b"), None, None, [])
    record = SimpleNamespace(sql="select * from source", science=audit, columns=result.columns)
    ev._tables[ref] = SimpleNamespace(record=record, columns=result.columns, rows=result.rows)
    receipts = {ref: (None, SimpleNamespace(data={"comparison_limits": ["tracking"]}))}
    ev.use_columns(ref, ["adjusted_gap", "unobserved_n"])
    scope = ev.comparison_scopes(receipts)[ref]
    assert "tracking" in scope["missing_context"]
    assert scope["missing_counts"] == ["unknown_activity_n"]
    ev.use_columns(ref, ["unknown_activity_n"])
    assert not ev.comparison_scopes(receipts)[ref]["missing_context"]


def test_ordinary_plan_does_not_acknowledge_a_pending_review():
    history = list(turn(ALERT, label=""))
    brief = notice(history, GOAL, model_calls=2)
    assert brief and "Comparison review:" not in brief
    history.append(msg.user(brief, kind=PLAN_KIND))
    review = notice(history, GOAL)
    assert "Comparison review:" in review
    history.append(msg.user(review, kind=PLAN_KIND))
    history.extend(turn(ALERT, label=""))
    assert "Comparison review:" not in notice(history, GOAL)
    history += [msg.tool_result("c", "data.connect", "status: succeeded"), *turn(ALERT, label="")]
    assert "Comparison review:" in notice(history, GOAL)


def test_new_evidence_after_failed_write_can_trigger_targeted_review():
    failed = msg.tool_result("w", "artifacts.write", "fix the draft", is_error=True)
    history = [*turn(ROWS, label=""), failed]
    assert "Comparison review:" not in notice(history, GOAL)
    history.extend(turn(ALERT, label=""))
    assert "Comparison review:" in notice(history, GOAL)
    assert "Decision review:" not in notice(history, GOAL)


def test_grain_warning_keeps_independent_ordering_without_certifying_the_join():
    warning = "Comparison limits: join,chronology\nJOIN grain review: possible repeated sum input.\n" + ROWS
    review = notice(list(turn(warning, label="")), GOAL)
    assert "grain" in review and "Comparison review:" in review and "time definitions" in review
    assert "Query-linked" not in review


@pytest.mark.asyncio
async def test_repair_points_to_ambiguous_slots_after_closed_examples_without_echoing_values():
    from harness.results.checkers.analysis_artifacts import bind_markdown
    from harness.results.checkers.analysis_numbers import CitationProblem

    ev, ref = monthly()
    draft = ("## Answer\nFebruary {{net}} USD.\n~~~\nHidden 1753.\n~~~\n"
             "January {{net}} USD.\n<!-- note -->\nOther 1753.\nSecond 1753.")
    with pytest.raises(CitationProblem) as problem:
        await bind_markdown(ev, draft, [ref])
    hint = problem.value.write_hint
    assert "7 [uncited_number:ambiguous_cell]" in hint and "8 [uncited_number:ambiguous_cell]" in hint
    assert "3 [uncited_number" not in hint and "1753" not in hint
    assert "number_refs" in hint
