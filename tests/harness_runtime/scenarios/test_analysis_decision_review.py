"""Exercise comparison feedback and exact local edits through the Worker."""
import re
from types import SimpleNamespace

import pytest

from harness.runtime.models import result_step, tool_step
from harness.tools.connectors.analysis_workflow import AnalysisWorkflowConnector
from harness.tools.connectors.data import _comparison_limits

from .test_analysis_delivery import cell, draft, setup_queries
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("goal,expected", [
    ("Assess conversion through the funnel.", True),
    ("对比不同地区的客户流失率，给出建议。", True),
    ("Compare lifecycle retention by contact sequence.", True),
    ("Count shipments.\nData dictionary:\n- retention: integer", False),
    ("Summarize order totals.", False),
])
async def test_outcome_check_only_for_relevant_requests(goal, expected):
    result = await AnalysisWorkflowConnector().execute(SimpleNamespace(args={"goal": goal}))
    assert ("outcome_check" in result.data) == expected
    if expected:
        cue = result.data["outcome_check"]
        assert all(word in cue for word in ("compared_n", "label_only", "event_only", "unknown", "aggregate"))


@pytest.mark.parametrize("values,unit,expected", [
    ("12,2,3", "rows", True), ("12,0,3", "rows", True), ("12,0,0", "rows", False),
    ("12,9,6", "rows", False), ("12,,6", "rows", False), ("12,1,0", "distinct", False),
])
def test_comparison_requires_observed_consistent_counts(values, unit, expected):
    names = ["compared_n", "label_only", "event_only"]
    output = dict(columns=names, series_numeric_columns=names, row_count=1,
                  csv=",".join(names) + "\n" + values + "\n",
                  count_projections=[dict(index=i, unit=unit if i else "rows", kind="filtered" if i else "total")
                                     for i in range(3)])
    assert _comparison_limits(output) == ({"discordance": {0, 1, 2}} if expected else {})
    output["count_projections"] = []
    assert _comparison_limits(output) == {}


@pytest.mark.asyncio
async def test_marginal_rates_can_agree_despite_conflicting_entities(tmp_path):
    path, steps = setup_queries(tmp_path)
    path.write_text("key,flag,observed\na,1,0\nb,0,1\nc,1,1\nd,0,0\ne,1,\n", encoding="utf8")
    goal = "Assess retention by status and activity."
    sql = """SELECT 'all' AS period, count(*) AS compared_n,
        count(*) FILTER (WHERE flag=1 AND observed=0) AS label_only,
        count(*) FILTER (WHERE flag=0 AND observed=1) AS event_only,
        count(*) FILTER (WHERE flag=1) AS retained
        FROM sales WHERE flag IS NOT NULL AND observed IS NOT NULL"""

    def write(ctx, full=False):
        ref, = query_refs(ctx)
        if not full:
            assert "Comparison limits: discordance" in tool_texts(ctx)[-1]
        else:
            note = tool_texts(ctx)[-1]
            assert "discordance" in note and "event_only" in note and ref in note
        keys = ["retained"] + (["compared_n", "label_only", "event_only"] if full else [])
        return tool_step(draft("Check before acting.\n{{rates}}", ref,
                               tables=[dict(label="rates", query_ref=ref, columns=keys)]))

    def submit(ctx):
        assert "Check scope" not in tool_texts(ctx)[-1]
        return result_step("Reported conflict.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    task, verdict, _ = await run_analysis(tmp_path, path, [
        steps[0], tool_step(("data.workflow_plan", {"goal": goal})), tool_step(("data.query", {"sql": sql})),
        write, lambda ctx: write(ctx, True), submit], goal=goal, required=["analysis"])
    assert task.status == "succeeded" and verdict.status == "passed", task.error


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["data_analysis@4", "data_analysis@5"])
async def test_period_error_and_uncited_amount_in_table_prose_share_one_repair(tmp_path, capability):
    path, steps = setup_queries(tmp_path)
    goal = "Compare regions and recommend a priority."
    no_period = "/* [goal 1] */ SELECT count(*) AS total FROM sales"
    correct = "SELECT 'all' AS period, count(*) AS total FROM sales"

    def query(ctx):
        assert "AS period" in tool_texts(ctx)[-1]
        return tool_step(("data.query", {"sql": correct}))

    def write(ctx):
        regions, bad, _ = query_refs(ctx)
        return tool_step(draft("Total {{n}}.\nWest {{areas.1.units}}, East 1.\nOther 1.\n{{areas}}", regions,
                               tables=[dict(label="areas", query_ref=regions)],
                               number_refs=[cell(bad, row=0, label="n", period="all", column="total")]))

    def repair(ctx):
        message = tool_texts(ctx)[-1]
        assert "reference_period_column" in message and "2 [uncited_number:ambiguous_cell]" in message, message
        base = re.search(r"repair.base=(act_[0-9a-f]{32})", message)[1]
        return tool_step(("artifacts.write", {"name": "analysis", "content": "",
            "repair": {"base": base, "edits": [
                {"answer_line": 2, "old": " 1.", "new": " {{areas.0.units}}."},
                {"answer_line": 3, "old": " 1.", "new": " regions not assessed."}]},
            "number_refs": [cell(query_refs(ctx)[2], row=0, label="n", period="all", column="total")]}))

    def submit(ctx):
        assert "wrote artifact" in tool_texts(ctx)[-1], tool_texts(ctx)[-1]
        return result_step("Compared regions.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    task, verdict, _ = await run_analysis(tmp_path, path, [*steps[:2], tool_step(("data.query", {"sql": no_period})),
        query, write, repair, submit], goal=goal, required=["analysis"], total_tokens=300_000, capability=capability)
    assert task.status == "succeeded" and verdict.status == "passed", task.error


@pytest.mark.asyncio
async def test_precision_hint_respects_tagged_analysis_and_keeps_raw_values(tmp_path):
    path, steps = setup_queries(tmp_path)
    sql = "SELECT 'all' AS period, 1.0 / count(*) AS fraction FROM sales"

    def write(ctx):
        first, second = tool_texts(ctx)[-2:]
        assert "rounded display columns" not in first
        assert "rounded display columns" in second and "0.333333333" in second
        ref = query_refs(ctx)[-1]
        return tool_step(draft("Ratio {{ratio}}.", ref, number_refs=[
            cell(ref, label="ratio", row=0, period="all", column="fraction")]))

    def submit(ctx):
        return result_step("Reported ratio.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    script = [steps[0], tool_step(("data.query", {"sql": sql})),
              tool_step(("data.query", {"sql": "/* [goal 1] */ " + sql})), write, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, script, goal="Compare rates.", required=["analysis"])
    assert task.status == "succeeded" and verdict.status == "passed", task.error


@pytest.mark.parametrize("line,old", [(0, "42"), (True, "42"), (1, "42"), (2, "43"), (3, "42"),
                                      (2, "42\n"), (None, "42")])
def test_local_edit_still_needs_one_exact_occurrence_in_the_answer(line, old):
    from harness.results.checkers.analysis_artifacts import _apply_edit
    from harness.results.checkers.analysis_evidence import AnalysisEvidenceError

    text = "## Question\r\n42\r\n## Answer\r\n42 and 42\r\n42\r\n## Evidence\r\n42"
    with pytest.raises(AnalysisEvidenceError, match="repair"):
        _apply_edit(text, {"answer_line": line, "old": old, "new": "{{a}}"})
    assert _apply_edit(text, {"answer_line": 2, "old": "42", "new": "{{a}}"}) == text.replace(
        "42\r\n## Evidence", "{{a}}\r\n## Evidence")
