"""Run bounded summaries through locked SQL, the Worker and checked report citations."""
import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import cell, draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
async def test_diagnostics_are_citable_in_a_checked_report(tmp_path):
    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    path = tmp_path / "trials.csv"
    path.write_text("site,x,z,y\n" + "".join(
        f"{site},{x},{x % 3},{x + x % 4 + offset}\n"
        for site, offset in (("a", 1), ("b", 8)) for x in range(8)), encoding="utf8")

    def query(**science):
        return tool_step(("data.query", {"sql": "select site, x, z, y from trials order by site, x",
                                         "science": {"significant_digits": 6, **science}}))

    def write(ctx):
        summary, pairs, ols = tool_texts(ctx)[-3:]
        assert "mean_lower95" in summary and "independent" in summary, summary
        assert "cliffs_delta" in pairs and "welch_upper95" in pairs, pairs
        assert "max_abs_coef_change" in ols and "vif" in ols, ols
        samples, groups, effects = query_refs(ctx)
        answer = ("The lower confidence bound for the mean in group a is {{bound}}. "
                  "Cliff's delta for a versus b is {{delta}}. "
                  "The variance inflation factor for x is {{inflation}}.")
        return tool_step(draft(answer, "\n".join(query_refs(ctx)), number_refs=[
            cell(samples, label="bound", column="mean_lower95", row=0, period="sample_1"),
            cell(groups, label="delta", column="cliffs_delta", row=0, period="pair_1"),
            cell(effects, label="inflation", column="vif", row=1, period="x"),
        ]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "trials"})),
             query(method="distribution", features=["y"], group="site"),
             query(method="group_test", features=["site"], target="y", diagnostics=True),
             query(method="ols", features=["x", "z"], target="y", diagnostics=True), write,
             lambda ctx: result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Compare outcomes and regression sensitivity.",
                                          required=["analysis"], model_calls=len(steps))
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert verdict.status == "passed"


@pytest.mark.asyncio
async def test_one_group_contrast_does_not_cover_another_factor_or_demand_duplicated_evidence(tmp_path):
    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    path = tmp_path / "trials.csv"
    path.write_text("site,treatment,y\n" + "".join(
        f"{site},{group},{x + s + t}\n"
        for site, s in (("a", 1), ("b", 8)) for group, t in (("red", 1), ("blue", 4))
        for x in range(8)), encoding="utf8")

    def query(column):
        return tool_step(("data.query", {"sql": "SELECT site, treatment, y FROM trials",
                          "science": {"method": "group_test", "features": [column], "target": "y"}}))

    def write(ctx):
        first, _, _ = query_refs(ctx)
        return tool_step(draft("Site contrast {{h}}.", first, number_refs=[
            cell(first, label="h", row=0, period="pair_1", column="kruskal_h")]))

    def revise(ctx):
        first, duplicate, second = query_refs(ctx)
        message = tool_texts(ctx)[-1]
        assert "group contrasts" in message and second in message
        assert duplicate not in message
        return tool_step(draft("Site contrast {{h}}. Treatment contrast {{other}}.", first, number_refs=[
            cell(first, label="h", row=0, period="pair_1", column="kruskal_h"),
            cell(second, label="other", row=0, period="pair_1", column="kruskal_h")]))

    def submit(ctx):
        assert "group contrasts" not in tool_texts(ctx)[-1]
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "trials"})),
             tool_step(("data.workflow_plan", {"goal": "Explore site and treatment effects."})),
             query("site"), query("site"), query("treatment"), write, revise, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Compare outcomes by site and treatment.",
                                          required=["analysis"], model_calls=len(steps))
    assert task.status == "succeeded", task.error
    assert verdict.status == "passed"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["paired_window", "stratified"])
async def test_window_results_survive_real_locked_receipt_and_citation(tmp_path, method):
    pytest.importorskip("scipy")
    path = tmp_path / "daily.csv"
    if method == "paired_window":
        path.write_text("person,dt,action,units\n" + "".join(
            f"{key},2025-01-0{day},{'launch' if day == 2 else ''},{day * key}\n"
            for key in (1, 2, 3) for day in (1, 2, 3)), encoding="utf8")
        spec = dict(method=method, key="person", day="dt", group="action", window_days=1, features=["units"])
        goal = "Compare usage before and after launch; explain the changes."
        column, period = "mean_change", "units | launch | 1d each side"
    else:
        path.write_text("person,band,score,activity,tracking,item,dt\n"
                        "a,first,5,2025-01-02,1,trial,2025-01-01\n"
                        "b,first,2,2025-01-02,1,,\n"
                        "c,first,100,2025-01-02,0,,\n", encoding="utf8")
        spec = dict(method=method, key="person", target="score", group="band", features=["dt"],
                    diagnostics=True, window=dict(start="2025-01-01", end="2025-01-03", active_on="activity",
                                                  observed="tracking", candidate="item"))
        goal = "Compare monthly adoption effects; recommend a pilot."
        column, period = "adjusted_gap", "trial"

    def write(ctx):
        workflow, summary = tool_texts(ctx)[-2:]
        assert ("event_check" in workflow) == (method == "paired_window")
        assert column in summary and f"Science {method}" in summary, summary
        assert ("complete pairs" if method == "paired_window" else "unobserved_n") in summary
        ref, = query_refs(ctx)
        return tool_step(draft("Observed difference {{delta}}.", ref, number_refs=[
            cell(ref, label="delta", column=column, row=0, period=period)]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "daily"})),
             tool_step(("data.workflow_plan", {"goal": goal})),
             tool_step(("data.query", {"sql": "SELECT * FROM daily ORDER BY person, dt", "science": spec})),
             write, lambda ctx: result_step("Checked.", {"analysis": written_artifact(ctx)}, ["@outputs"])]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal=goal, required=["analysis"],
                                          model_calls=8, capability="data_analysis@5")
    assert task.status is TaskStatus.SUCCEEDED, verdict
