"""Exercises the shared planner and verified writer without a benchmark or model API."""
import re

import pytest

from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import cell, draft, setup_queries
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wrong_cell", "unknown_base", "ambiguous_edit", "wrong_period"])
async def test_local_repair_rebinds_the_full_answer(tmp_path, failure):
    source, script = setup_queries(tmp_path)
    script = script[:2]
    messages = []

    def first(ctx):
        ref, = query_refs(ctx)
        return tool_step(draft("West: {{west}} units. East: {{east}} units.", ref, number_refs=[
            cell(ref, row=0), cell(ref, label="east", row=0, period="East"),
        ]))

    def retry(ctx):
        text = tool_texts(ctx)[-1]
        messages.append(text)
        saved = re.search(r"repair.base=(act_[0-9a-f]{32})", text)[1]
        ref, = query_refs(ctx)
        repair = {"base": saved, "edits": [{"old": "West:", "new": "West total:"}]}
        if failure == "unknown_base":
            repair["base"] = "act_" + "0" * 32
        if failure == "ambiguous_edit":
            repair["edits"][0]["old"] = "units"
        corrected = cell(ref, period="East") if failure == "wrong_period" else cell(ref)
        return tool_step(("artifacts.write", {"name": "analysis", "content": "",
                          "repair": repair, "number_refs": [corrected]}))

    def end(ctx):
        receipt = tool_texts(ctx)[-1]
        messages.append(receipt)
        if failure != "wrong_cell":
            assert "status: failed" in receipt and "wrote artifact" not in receipt
            ref, = query_refs(ctx)
            return tool_step(draft("West: {{west}} units.", ref, number_refs=[cell(ref)]))
        return submit(ctx)

    def submit(ctx):
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [*script, first, retry, end, submit],
        goal="Report counts by region to two decimal places.", required=["analysis"])
    assert len(messages) == 2 and "status: failed" in messages[0]
    assert task.status == "succeeded" and verdict.status == "passed", verdict
    assert ("wrote artifact" in messages[1]) == (failure == "wrong_cell")


@pytest.mark.asyncio
async def test_workflow_questions_are_checked_even_without_html(tmp_path):
    source, script = setup_queries(tmp_path)
    plan = tool_step(("data.workflow_plan", {
        "goal": "Compare groups", "objectives": ["West volume", "East volume"],
    }))
    notes = []

    def incomplete(ctx):
        plan_summary = tool_texts(ctx)[-2]
        assert "coverage_check" in plan_summary and "effect_check" not in plan_summary
        ref, = query_refs(ctx)
        return tool_step(draft("1. West {{west}}.", ref, number_refs=[cell(ref)]))

    def fix(ctx):
        notes.extend(tool_texts(ctx))
        ref, = query_refs(ctx)
        return tool_step(draft("1. West {{west}}.\n2. East {{east}}.", ref,
                               number_refs=[cell(ref), cell(ref, label="east", row=0, period="East")]))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [script[0], plan, script[1], incomplete, fix,
                           lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))],
        goal="1. Count West?\n2. Count East?", required=["analysis"])
    assert "[report_coverage] Missing item 2" in notes[-1]
    assert task.status == "succeeded" and verdict.status == "passed"


@pytest.mark.asyncio
async def test_chart_preview_rejection_can_be_repaired_before_submission(tmp_path):
    source, script = setup_queries(tmp_path)
    notices = []
    # A long alphanumeric field name can trip the existing opaque-value screen.
    alias = "regional_90day_active_sales_count"
    first = tool_step(("data.query", {"sql": f"SELECT region AS period, count(*) AS {alias} FROM sales GROUP BY 1"}))

    def chart(ctx):
        return tool_step(("charts.render", {"query_ref": query_refs(ctx)[-1], "title": "Sales by region"}))

    def retry(ctx):
        notices.append(tool_texts(ctx)[-1])
        return script[1]

    def write(ctx):
        ref = re.search(r"chart_ref: (art_[a-f0-9]+)", tool_texts(ctx)[-1])[1]
        return tool_step(draft(f"Sales counts by region\n![Chart](artifact:{ref})", query_refs(ctx)[-1]))

    def submit(ctx):
        ref = re.search(r"chart_ref: (art_[a-f0-9]+)", "\n".join(tool_texts(ctx)))[1]
        return result_step("Ready.", {"analysis": written_artifact(ctx), "chart": ref}, query_refs(ctx))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [script[0], first, chart, retry, chart, write, submit],
        goal="Report counts by region.", required=["analysis"], model_calls=7)
    assert "[chart_preview]" in notices[0] and "markdown_embed:" not in notices[0]
    assert alias not in notices[0]
    assert task.status == "succeeded" and verdict.status == "passed"


@pytest.mark.asyncio
async def test_workflow_review_tracks_the_actual_write_after_a_failed_draft(tmp_path):
    source, steps = setup_queries(tmp_path)
    notes = []
    plan = tool_step(("data.workflow_plan", {
        "goal": "Compare regions", "objectives": ["West volume", "East volume"],
    }))

    def query(n):
        return tool_step(("data.query", {"sql": f"/* [goal {n}] */ SELECT region AS period, count(*) AS units "
                                                "FROM sales GROUP BY 1 ORDER BY 1"}))

    def invalid(ctx):
        a, b = query_refs(ctx)
        return tool_step(draft("West {{west}}. East {{east}}.", a, number_refs=[
            cell(a, row=0), cell(b, label="east", column="absent", period="East", row=0)]))

    def partial(ctx):
        notes.append(tool_texts(ctx)[-1])
        a, _ = query_refs(ctx)
        return tool_step(draft("West {{west}}.", a, number_refs=[cell(a)]))

    def complete(ctx):
        notes.append(tool_texts(ctx)[-1])
        a, b = query_refs(ctx)
        return tool_step(draft("West {{west}}. East {{east}}.", a, number_refs=[
            cell(a), cell(b, label="east", period="East", row=0)]))

    def submit(ctx):
        notes.append(tool_texts(ctx)[-1])
        return result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], plan, query(1), query(2), invalid, partial, complete, submit],
        goal="Compare regional sales volumes.", required=["analysis"], model_calls=8)
    assert "west" in notes[0] and "east" in notes[0] and "reference_column" in notes[0]
    assert "Review goals without a numeric citation: [2]" in notes[1]
    assert "Review goals without a numeric citation" not in notes[2]
    assert task.status == "succeeded" and verdict.status == "passed"


@pytest.mark.asyncio
async def test_outline_feedback_covers_other_headings_without_exempting_claims(tmp_path):
    source, script = setup_queries(tmp_path)
    notes = []

    def report(ctx, first, second):
        ref, = query_refs(ctx)
        return tool_step(draft(f"### {first}West\n{{{{west}}}}\n### {second}East\n{{{{east}}}}", ref,
                               number_refs=[cell(ref), cell(ref, label="east", period="East", row=0)]))

    def check(ctx, prefix):
        notes.append(tool_texts(ctx)[-1])
        return report(ctx, prefix, "")

    task, verdict, _ = await run_analysis(
        tmp_path, source, [*script[:2], lambda ctx: report(ctx, "1. ", "2. "),
                           lambda ctx: check(ctx, "876 units in "), lambda ctx: check(ctx, ""),
                           lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))],
        goal="Show sales counts by region.", required=["analysis"], model_calls=6)
    assert "wrote artifact" in notes[0]
    assert "ambiguous_cell" in notes[1] and "heading" not in notes[1]
    assert task.status == "succeeded" and verdict.status == "passed"


@pytest.mark.asyncio
async def test_no_patch_offer_after_the_last_repair(tmp_path):
    source, steps = setup_queries(tmp_path)
    notes = []

    def invalid(ctx):
        ref, = query_refs(ctx)
        return tool_step(draft("West {{west}}.", ref, number_refs=[cell(ref, row=0)]))

    def retry(ctx):
        base = re.search(r"repair.base=(act_[0-9a-f]{32})", tool_texts(ctx)[-1])[1]
        ref, = query_refs(ctx)
        return tool_step(("artifacts.write", {"name": "analysis", "content": "",
                          "repair": {"base": base}, "number_refs": [cell(ref, row=0)]}))

    def rewrite(ctx):
        notes.append(tool_texts(ctx)[-1])
        ref, = query_refs(ctx)
        return tool_step(draft("West {{west}}.", ref, number_refs=[cell(ref)]))

    script = [*steps[:2], invalid, *([retry] * 8), rewrite,
              lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Count West.", required=["analysis"],
                                          model_calls=len(script), total_tokens=300_000)
    assert "repair.base=" not in notes[0] and "full draft" in notes[0]
    assert task.status == "succeeded" and verdict.status == "passed"


@pytest.mark.asyncio
async def test_ranking_review_tracks_the_metrics_actually_cited(tmp_path):
    source, steps = setup_queries(tmp_path)
    plan = tool_step(("data.workflow_plan", {"goal": "Rank regions by volume and typical order"}))
    ranking = tool_step(("data.query", {"sql": """
        SELECT region AS period, sum(units) AS total_units, median(units) AS median_units,
               rank() over (order by sum(units) desc) AS total_rank,
               rank() over (order by median(units) desc) AS median_rank
        FROM sales GROUP BY region ORDER BY region
    """}))

    def total_only(ctx):
        ref, = query_refs(ctx)
        return tool_step(draft("West {{west}}.", ref, number_refs=[cell(ref, column="total_units")]))

    def complete(ctx):
        assert "without direct citations: medians." in tool_texts(ctx)[-1]
        ref, = query_refs(ctx)
        return tool_step(draft("West {{west}}, median {{typical}}.", ref, number_refs=[
            cell(ref, column="total_units"), cell(ref, column="median_units", label="typical")]))

    def submit(ctx):
        assert "without direct citations" not in tool_texts(ctx)[-1]
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], plan, ranking, total_only, complete, submit],
        goal="Rank regions by volume and typical order.", required=["analysis"], model_calls=6)
    assert task.status == "succeeded" and verdict.status == "passed"
