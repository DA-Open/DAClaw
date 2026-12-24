import json
import re

import pytest
from pydantic import ValidationError

from harness.dialogue_presentation import analysis_text
from harness.results.checkers.analysis_artifacts import bind_markdown
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import draft, setup_queries
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_verified_analysis_tables import TABLE, TEMPLATE, ledger

pytestmark = pytest.mark.asyncio


async def test_selected_rows_quote_visible_cells_at_source_offsets_only():
    evidence = ledger(goal="Use two decimal places.")
    query = evidence.table.return_value
    query.rows.extend([["current", "Hidden", "18", "5", ""]] * 20)
    query.rows.append(["all", "Overall", "379", "4.567", ""])
    query.record.row_count = len(query.rows)
    spec = TABLE | {"rows": [22, 0]}
    text = TEMPLATE.replace("Summary", "Overall {{rankings.22.avg}}.")
    content = await bind_markdown(evidence, text, [], tables=[spec])
    visible = analysis_text(content)
    assert "Selected rows" in visible and "Overall 4.57." in visible
    assert visible.index("| Tier 2") < visible.index("| Overall")
    assert "Hidden" not in visible and "| C " not in visible
    refs = [json.loads(item) for item in re.findall(r"<!-- da-ref: (.*?) -->", content)]
    assert [(ref["row"], ref["period"]) for ref in refs if ref["column"] == "avg"] == [
        (22, "all"), (0, "current"), (22, "all"),
    ]
    with pytest.raises(AnalysisEvidenceError, match="table_cell"):
        await bind_markdown(evidence, text.replace(".22.avg", ".1.count"), [], tables=[spec])
    with pytest.raises(AnalysisEvidenceError, match="table_size"):
        await bind_markdown(evidence, TEMPLATE, [], tables=[TABLE])


@pytest.mark.parametrize("rows", [[], [False], [1.0], ["0"], [-1], list(range(21))])
async def test_row_selection_requires_one_to_twenty_nonnegative_integers(rows):
    with pytest.raises(ValidationError):
        await bind_markdown(ledger(), TEMPLATE, [], tables=[TABLE | {"rows": rows}])


@pytest.mark.parametrize("rows,capped", [([0, 0], False), ([0, 2], False), ([0], True)])
async def test_invalid_or_capped_selection_never_returns_partial_results(rows, capped):
    with pytest.raises(AnalysisEvidenceError, match="table_size"):
        await bind_markdown(ledger(capped=capped), TEMPLATE, [], tables=[TABLE | {"rows": rows}])


async def test_selected_table_cannot_quote_hidden_columns_or_display_sensitive_ones():
    evidence = ledger()
    spec = TABLE | {"rows": [0], "columns": ["category", "count"]}
    with pytest.raises(AnalysisEvidenceError, match="table_cell"):
        await bind_markdown(evidence, TEMPLATE.replace("Summary", "{{rankings.0.avg}}"), [], tables=[spec])
    evidence.table.return_value.record.columns[-1] = "api_key"
    with pytest.raises(AnalysisEvidenceError, match="table_columns"):
        await bind_markdown(evidence, TEMPLATE, [], tables=[spec | {"columns": ["count", "api_key"]}])


async def test_worker_publishes_summary_and_subgroup_from_one_large_query(tmp_path):
    source, steps = setup_queries(tmp_path)
    source.write_text("region,units\n" + "".join(f"Site{i:02d},{i}\n" for i in range(1, 26)), encoding="utf8")
    sql = ("SELECT coalesce(region, 'Overall') AS period, sum(units) AS total FROM sales "
           "GROUP BY GROUPING SETS ((region), ()) ORDER BY period")

    def write(ctx):
        ref, = query_refs(ctx)
        return tool_step(draft("Overall {{sales.0.total}}. Site {{sales.25.total}}.\n\n{{sales}}", ref,
                               tables=[{"label": "sales", "query_ref": ref, "rows": [0, 25]}]))

    def submit(ctx):
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], tool_step(("data.query", {"sql": sql})), write, submit],
        goal="Compare total units and one site.", required=["analysis"], model_calls=4)
    assert task.status == "succeeded", verdict
    check = next(c for c in verdict.checks if c.id == "report_numbers")
    assert check.status == "passed" and len(check.evidence_refs) == 1


@pytest.mark.parametrize("single", [False, True])
async def test_writer_can_find_a_missing_group_and_reuse_the_original_query(tmp_path, single):
    source, steps = setup_queries(tmp_path)
    source.write_text("region,units\n" + "".join(f"Site{i:02d},{i}\n" for i in range(1, 26)), encoding="utf8")
    goal = "Compare total units with the first two sites."
    plan = tool_step(("data.workflow_plan", {"goal": goal, "objectives": ["Total", "Site details"]}))
    sql = ("SELECT 'now' AS period, CASE WHEN region IS NULL THEN 'Overall' ELSE 'Local' END AS level_name, "
           "coalesce(region, 'ZZ') AS site, sum(units) AS units FROM sales "
           "GROUP BY GROUPING SETS ((region), ()) ORDER BY site")

    def write(ctx, rows):
        ref, = query_refs(ctx)
        return tool_step(draft("{{results}}", ref, tables=[{"label": "results", "query_ref": ref, "rows": rows}]))

    def revise(ctx):
        note = tool_texts(ctx)[-1]
        if single:
            assert "Groups without direct citations" not in note
        else:
            assert "column 1" in note and "rows [25]" in note
        assert "Overall" not in note and "level_name" not in note
        return write(ctx, [0, 1, 25])

    def submit(ctx):
        assert "column 1" not in tool_texts(ctx)[-1]
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], plan, tool_step(("data.query", {"sql": sql})),
                           lambda ctx: write(ctx, [0] if single else [0, 1]), revise, submit],
        goal=goal, required=["analysis"])
    assert task.status == "succeeded" and verdict.status == "passed", (task.error, verdict)
