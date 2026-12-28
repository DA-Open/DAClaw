"""Offline Worker checks. Only the test driver chooses the query and writes the answer."""
import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import cell, draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact

pytestmark = pytest.mark.asyncio


def plans(ctx):
    return [m["content"] for m in ctx.messages if m.get("kind") == "analysis_plan"]


def submit(ctx):
    return result_step("Scope documented.", {"analysis": written_artifact(ctx)}, ["@outputs"])


@pytest.mark.parametrize("method", ["sql", "stratified"])
@pytest.mark.parametrize("late", [False, True])
async def test_chronology_evidence_after_initial_review(tmp_path, method, late):
    goal = "Compare monthly course adoption and renewal and recommend a pilot."
    path = tmp_path / "learners.csv"
    used = "2025-01-04" if late else "2025-01-01"
    path.write_text("person,band,score,activity,tracking,item,dt\n"
                    f"a,first,5,2025-01-02,1,trial,{used}\n"
                    "b,first,2,2025-01-02,1,,\n", encoding="utf8")
    args = {"sql": "SELECT 'trial' AS period, count(*) AS eligible, "
                   "count(*) FILTER (WHERE dt > activity) AS eligible_conflicts FROM learners"}
    if method == "stratified":
        args = {"sql": "SELECT * FROM learners ORDER BY person", "science": dict(
            method=method, key="person", target="score", group="band", features=["dt"],
            window=dict(start="2025-01-01", end="2025-02-01", active_on="activity",
                        observed="tracking", candidate="item"))}

    def compare(ctx):
        assert any("Decision review:" in p for p in plans(ctx))
        return tool_step(("data.query", args))

    def write(ctx):
        updated = [p for p in plans(ctx) if "Comparison review:" in p]
        assert len(updated) == int(late), plans(ctx)
        assert bool("Comparison limits: chronology" in tool_texts(ctx)[-1]) == late
        ref = query_refs(ctx)[-1]
        answer = ("Use after recorded activity affects {{count}} learners. Defer the pilot pending validation."
                  if updated else "Detected {{count}} chronology conflicts. Consider a controlled trial.")
        return tool_step(draft(answer, ref, number_refs=[
            cell(ref, label="count", column="eligible_conflicts", row=0, period="trial")]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "learners"})),
             tool_step(("data.query", {"sql": "SELECT count(*) AS enrolled FROM learners"})),
             compare, compare, write, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal=goal, required=["analysis"])
    assert task.status is TaskStatus.SUCCEEDED, (task.error, verdict)
    assert verdict.status == "passed"


@pytest.mark.parametrize("method", ["sql", "paired_window"])
async def test_report_no_complete_pairs_instead_of_an_effect(tmp_path, method):
    path = tmp_path / "logs.csv"
    path.write_text("unit,dt,event,units\nlathe,2025-01-01,,3\nlathe,2025-01-02,service,1\n", encoding="utf8")
    args = {"sql": "SELECT 'service' AS period, count(*) AS candidates, count(after_units) AS paired_n, "
                   "count(*) FILTER (WHERE after_units IS NULL) AS incomplete FROM "
                   "(SELECT lead(units) OVER (ORDER BY dt) AS after_units, event FROM logs) WHERE event IS NOT NULL"}
    period = "service"
    if method == "paired_window":
        args = {"sql": "SELECT * FROM logs ORDER BY unit, dt", "science": dict(
            method=method, key="unit", day="dt", group="event", window_days=1, features=["units"])}
        period = "units | service | 1d each side"

    def write(ctx):
        assert "Comparison review:" in plans(ctx)[-1] and "pairs" in plans(ctx)[-1]
        ref = query_refs(ctx)[-1]
        return tool_step(draft("Complete pairs {{count}}. Follow-up is missing, so change is unknown.", ref,
                               number_refs=[cell(ref, label="count", column="paired_n", row=0, period=period)]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "logs"})),
             tool_step(("data.query", {"sql": "SELECT count(*) AS n FROM logs"})),
             tool_step(("data.query", args)), write, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Analyze output before and after maintenance.",
                                          required=["analysis"])
    assert task.status is TaskStatus.SUCCEEDED, (task.error, verdict)
    assert verdict.status == "passed"


async def test_count_contract_does_not_treat_source_headers_or_nested_aliases_as_exclusions(tmp_path):
    path = tmp_path / "terms.csv"
    path.write_text("member,eligible,eligible_conflicts\nA,10,2\nB,5,1\n", encoding="utf8")
    examples = [
        "SELECT eligible, eligible_conflicts FROM terms",
        "SELECT eligible AS eligible, eligible_conflicts AS eligible_conflicts FROM terms",
        "WITH prior AS (SELECT count(*) AS eligible, count(*) AS eligible_conflicts FROM terms) "
        "SELECT eligible, eligible_conflicts FROM prior",
        "SELECT * FROM (SELECT count(*) AS eligible, count(*) AS eligible_conflicts FROM terms)",
        "SELECT 'AS eligible AS eligible_conflicts' AS note, eligible, eligible_conflicts FROM terms",
        "SELECT count(*) AS eligible, count(*) AS eligible_conflicts FROM terms "
        "UNION ALL SELECT 2, 0 FROM terms",
    ]
    sql = ("SELECT '学期' AS period, count(*) AS eligible, "
           "count(*) FILTER (WHERE eligible_conflicts > 0) AS eligible_conflicts FROM terms")

    def compare(ctx):
        assert len(query_refs(ctx)) == len(examples)
        assert all("Comparison limits:" not in s for s in tool_texts(ctx))
        assert all("Comparison review:" not in s for s in plans(ctx))
        return tool_step(("data.query", {"sql": sql}))

    def write(ctx):
        assert "Comparison review:" in plans(ctx)[-1]
        ref = query_refs(ctx)[-1]
        return tool_step(draft("Reported conflicts affect {{n}} members. Defer expansion.", ref,
                               number_refs=[cell(ref, label="n", column="eligible_conflicts", row=0, period="学期")]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "terms"})),
             tool_step(*[("data.query", {"sql": example}) for example in examples]), compare, write, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Assess usage effects to guide investment.",
                                          required=["analysis"])
    assert task.status is TaskStatus.SUCCEEDED, (task.error, verdict)
    assert verdict.status == "passed"


async def test_partial_support_and_tracking_prompt_one_scoped_revision(tmp_path):
    path = tmp_path / "samples.csv"
    path.write_text("person,band,score,activity,tracking,item,dt\n"
                    "a,first,5,2025-01-02,1,trial,2025-01-01\n"
                    "b,first,2,2025-01-02,1,,\n"
                    "c,second,7,2025-01-02,1,trial,2025-01-01\n"
                    "d,second,6,2025-01-02,0,,\n", encoding="utf8")
    spec = dict(method="stratified", key="person", target="score", group="band", features=["dt"],
                window=dict(start="2025-01-01", end="2025-02-01", active_on="activity",
                            observed="tracking", candidate="item"))

    def write(ctx):
        update = plans(ctx)[-1]
        assert update.count("Comparison review:") == 1
        assert "common support" in update and "unknown exposure" in update
        assert "Comparison limits: support,tracking" in tool_texts(ctx)[-1]
        ref = query_refs(ctx)[-1]
        answer = ("Tracked {{eligible}}. Only {{overlap_n}} have common support. "
                  "Unobserved {{unobserved_n}}. Do not extend the comparison to all participants.")
        return tool_step(draft(answer, ref, number_refs=[
            cell(ref, label=c, column=c, row=0, period="trial") for c in ("eligible", "overlap_n", "unobserved_n")]))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "samples"})),
             tool_step(("data.query", {"sql": "SELECT count(*) AS n FROM samples"})),
             tool_step(("data.query", {"sql": "SELECT * FROM samples ORDER BY person", "science": spec})), write, submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal="Assess usage effects to guide investment.",
                                          required=["analysis"])
    assert task.status is TaskStatus.SUCCEEDED, (task.error, verdict)
    assert verdict.status == "passed"
