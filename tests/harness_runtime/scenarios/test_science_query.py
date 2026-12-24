"""Scripted model, real Worker, connector subprocess, artifacts and submission checks."""
import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import result_step, tool_step

from .test_analysis_output_contracts import analysis_artifact, run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
async def test_science_prediction_reaches_verified_csv(tmp_path):
    pytest.importorskip("sklearn")
    path = tmp_path / "points.csv"
    path.write_text("id,x,y,part\nP,5,,predict\nA,1,3,train\nB,3,7,train\nQ,2,,predict\n", encoding="utf8")
    request = {"sql": "select * from points order by id desc", "full_csv": True,
               "science": {"method": "linear_regression", "key": "id", "features": ["x"],
                           "target": "y", "split": "part", "output": "estimate"}}

    def write(ctx):
        summary = tool_texts(ctx)[-1]
        assert "Science linear_regression" in summary and "Fit on 2 rows" in summary, summary
        assert summary.index("| Q |") < summary.index("| P |")
        return tool_step(analysis_artifact(ctx))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "points"})),
             tool_step(("data.query", request)), write,
             lambda ctx: result_step("Table ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    goal = 'Export predictions.\nCSV output schema: {"columns":["id","estimate"],"nonempty":["estimate"]}'
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal=goal, required=["analysis"], model_calls=4)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert verdict.status == "passed"


@pytest.mark.asyncio
async def test_adjusted_effect_can_be_cited_in_a_checked_report(tmp_path):
    from .test_analysis_delivery import cell, draft

    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    path = tmp_path / "trials.csv"
    path.write_text("site,x,y\na,0,1\na,1,2\nb,0,7\nb,1,10\nc,0,2\nc,1,7\nd,0,3\nd,1,10\n", encoding="utf8")
    request = {"sql": "select * from trials order by site, x",
               "science": {"method": "ols", "features": ["x"], "target": "y", "within": "site", "cluster": "site"}}

    def write(ctx):
        plan, summary = tool_texts(ctx)[-2:]
        assert "effect_check" in plan and "ranking_check" not in plan
        assert "Science ols" in summary and "CR1" in summary and "within_r_squared" in summary, summary
        ref, = query_refs(ctx)
        return tool_step(draft("Within-site estimate {{slope}}.", ref, number_refs=[
            cell(ref, label="slope", column="coefficient", row=0, period="x")]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "trials"})),
             tool_step(("data.workflow_plan", {"goal": "Assess factors associated with the outcome"})),
             tool_step(("data.query", request)), write,
             lambda ctx: result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Estimate the within-site effect of x.",
                                          required=["analysis"], model_calls=5)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert verdict.status == "passed"


@pytest.mark.asyncio
async def test_raw_pattern_review_is_advisory_and_tracks_the_current_answer(tmp_path):
    from .test_analysis_delivery import cell, draft

    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    path = tmp_path / "points.csv"
    path.write_text("x,y\n1,1\n2,1\n3,7\n4,7\n5,1\n6,1\n", encoding="utf8")
    request = {"sql": "select x, y from points",
               "science": {"method": "associations", "features": ["x"], "target": "y"}}

    def first(ctx):
        assert "low_max" in tool_texts(ctx)[-1] and "mid_mean" in tool_texts(ctx)[-1]
        ref, _ = query_refs(ctx)
        return tool_step(draft("Overall {{avg}}.", ref, number_refs=[cell(ref, label="avg", row=0,
                                                                            column="avg_y", period="all")]))

    def revise(ctx):
        assert "without direct citations: raw trends" in tool_texts(ctx)[-1]
        _, ref = query_refs(ctx)
        return tool_step(draft("The middle band averages {{middle}}.", ref, number_refs=[
            cell(ref, label="middle", column="mid_mean", row=0, period="x")]))

    def submit(ctx):
        assert "without direct citations" not in tool_texts(ctx)[-1]
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "points"})),
             tool_step(("data.workflow_plan", {"goal": "Check the relationship of x and y"})),
             tool_step(("data.query", {"sql": "select 'all' as period, avg(y) as avg_y from points"})),
             tool_step(("data.query", request)), first, revise, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Compare y across x bands.",
                                          required=["analysis"], model_calls=7)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert verdict.status == "passed"


@pytest.mark.asyncio
async def test_group_test_is_citable_as_an_estimate_in_a_workflow(tmp_path):
    from .test_analysis_delivery import cell, draft

    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    path = tmp_path / "trials.csv"
    path.write_text("arm,y\n" + "a,1\nb,3\n"*6, encoding="utf8")
    request = {"sql": "select arm,y from trials",
               "science": {"method": "group_test", "features": ["arm"], "target": "y"}}

    bins = tool_step(("data.query", {"sql": """
        SELECT bin, count(*) FILTER (WHERE arm = 'a') AS arm_a, count(*) FILTER (WHERE arm = 'b') AS arm_b
        FROM (VALUES (1,'low'), (2,'middle'), (3,'high')) bins(ordinal,bin)
        LEFT JOIN trials ON y = ordinal GROUP BY ordinal, bin ORDER BY ordinal
    """}))

    def chart(ctx):
        assert "middle" in tool_texts(ctx)[-1]
        return tool_step(("charts.render", {"query_ref": query_refs(ctx)[-1], "title": "Distribution by arm",
                                            "chart_type": "bar", "dimension": "bin", "measures": ["arm_a", "arm_b"]}))

    def write(ctx):
        plan, summary, _, figure = tool_texts(ctx)[-4:]
        assert "distribution_check" in plan
        assert "holm_p" in summary and "dunn_z" in summary
        ref, _ = query_refs(ctx)
        embed, = [s.removeprefix("markdown_embed: ") for s in figure.splitlines() if s.startswith("markdown_embed: ")]
        return tool_step(draft("Rank contrast {{effect}}.\n" + embed, ref, number_refs=[
            cell(ref, label="effect", column="dunn_z", row=0, period="pair_1")]))

    def submit(ctx):
        assert "without direct citations" not in tool_texts(ctx)[-1]
        chart_ref, = [s.removeprefix("chart_ref: ") for s in tool_texts(ctx)[-2].splitlines()
                      if s.startswith("chart_ref: ")]
        return result_step("Checked.", {"analysis": written_artifact(ctx), "chart": chart_ref}, query_refs(ctx))

    goal = "Compare distributions across independent arms."
    steps = [tool_step(("data.connect", {"path": str(path), "name": "trials"})),
             tool_step(("data.workflow_plan", {"goal": goal})), tool_step(("data.query", request)),
             bins, chart, write, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal=goal, required=["analysis"], model_calls=len(steps))
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert verdict.status == "passed"
