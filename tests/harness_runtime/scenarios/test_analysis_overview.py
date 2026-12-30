import pytest

from harness.runtime.models import result_step, tool_step

from ..unit.test_analysis_plan import PREVIEW, notice, turn
from .test_analysis_delivery import cell, draft, setup_queries
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("tagged", [True, False])
async def test_overview_and_subgroup_survive_the_plan_to_write_handoff(tmp_path, tagged):
    source, steps = setup_queries(tmp_path)
    goal = "Report order counts overall and for West."
    plan = tool_step(("data.workflow_plan", {"goal": goal, "objectives": ["All orders", "West orders"]}))
    views = []

    def capture(ctx):
        views.append(" ".join(m["content"] for m in ctx.messages if m.get("kind") == "analysis_plan"))

    def totals(ctx):
        capture(ctx)
        spec = next(tool for tool in ctx.tool_specs if tool.name == "data.workflow_plan")
        guidance = spec.input_schema["properties"]["objectives"]["description"]
        assert "overall" in guidance and "subgroup" in guidance
        workflow = tool_texts(ctx)[-1]
        assert "baseline" in workflow and "group sizes" in workflow
        tag = "/* [goal 1] */ " if tagged else ""
        return tool_step(("data.query", {"sql": tag + "SELECT 'All' AS period, count(*) AS units FROM sales"}))

    def groups(ctx):
        capture(ctx)
        tag = "/* [goal 2] */ " if tagged else ""
        return tool_step(("data.query", {"sql": tag + "SELECT region AS period, count(*) AS units "
                                                     "FROM sales GROUP BY region ORDER BY region"}))

    def write(ctx):
        capture(ctx)
        total, regions = query_refs(ctx)
        return tool_step(draft("Overall {{total}} orders, including {{west}} in West.", total, number_refs=[
            cell(total, row=0, label="total", period="All"), cell(regions),
        ]))

    def submit(ctx):
        return result_step("Order counts.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    task, verdict, _ = await run_analysis(tmp_path, source, [steps[0], plan, totals, groups, write, submit],
                                          goal=goal, required=["analysis"])
    assert task.status == "succeeded" and verdict.status == "passed", task.error
    assert [view.count("Report check:") for view in views] == [0, 1, 1]
    assert "overall" in views[-1] and "subgroup" in views[-1]
    assert "proxy" in views[-1] and "action" in views[-1]
    assert "time coverage" in views[-1] and "peer" in views[-1]
    assert task.usage.tool_calls == 5


def test_report_check_respects_delivery_and_evidence_limits():
    history = list(turn(PREVIEW))
    assert "Report check:" in notice(history)
    assert "Report check:" not in notice(list(turn("0 rows; no rows returned. Columns: id")))
    assert "Report check:" not in notice(history, "Sum units; export\nCSV output schema: {}")
    last = notice(history, required=["analysis"], tool_calls=1)
    assert "Report check:" not in last and "No more queries" in last
