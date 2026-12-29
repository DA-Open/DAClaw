from io import BytesIO
import json

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from harness.context.builder import _entity_review
from harness.contracts import RunLane, TaskStatus, Usage
from harness.results.checkers.analysis_evidence import CsvOutputSchema, requires_full_csv
from harness.runtime import context_sizes
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.tools.formula_workbook import formula_copy, open_formula_workbook, sheet_prompt

from ..fakes import ACTOR
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, rendered_ref


def test_public_output_schema_and_entity_review_use_user_request_only():
    task = ('Calculate the Score for each eligible record. Save output.csv with one row per record, '
            'containing columns "Record ID", "Score", and "Optional Notes".')
    schema = CsvOutputSchema.from_goal(task)
    assert schema.columns == ["Record ID", "Score", "Optional Notes"]
    assert schema.nonempty == ["Score"]
    assert CsvOutputSchema.from_goal("The input contains a column named score. Export the result.") is None
    assert CsvOutputSchema.from_goal('Save ledger.csv containing columns "ID", score and note.') is None
    aliases = "Rank locations by total revenue. Duplicate records from different sources can describe the same location."
    assert _entity_review(aliases)
    assert _entity_review("按供应商别名归并后给出总额排名。")
    assert not _entity_review("Count imported rows by date.")
    assert not _entity_review("List possible aliases in a note.")


def test_formula_copy_preserves_styles_and_keeps_formula_cells_editable():
    original = Workbook()
    original.calculation.fullCalcOnLoad = False
    sheet = original.active
    sheet["A1"], sheet["A2"], sheet["B1"] = 2, 5, "Share"
    target = sheet["B2"]
    target.number_format = "0.0%"
    target.font = Font(bold=True, color="00112233")
    target.fill = PatternFill("solid", fgColor="00445566")
    target.alignment = Alignment(horizontal="right")
    sheet.column_dimensions["B"].width = 19
    payload = BytesIO()
    original.save(payload)
    source_bytes = payload.getvalue()

    with_source = open_formula_workbook(source_bytes)
    assert 'B2="0.0%"' in sheet_prompt(with_source.active, "Compute the share in B2")
    result = formula_copy(with_source, '{"edits":{"B2":"=A1/A2"}}')
    copy = load_workbook(BytesIO(result))
    assert copy.active["B2"].value == "=A1/A2"
    assert copy.active["B2"]._style == target._style
    assert copy.active.column_dimensions["B"].width == 19
    assert copy.calculation.fullCalcOnLoad
    assert load_workbook(BytesIO(source_bytes)).active["B2"].value is None


async def run_analysis(tmp_path, source, script, *, goal, required, model_calls=10, total_tokens=100_000,
                       capability="data_analysis@4"):
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, ScriptedModelAdapter(script, max_output_tokens=12_000))
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "output-check"}, json={
            "goal": goal, "capability_ref": capability, "prefer_background": True,
            "limits": {"max_model_calls": model_calls, "max_total_tokens": total_tokens}, "input_refs": [f"file:{source}"],
            "acceptance": {"required_artifacts": required, "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        verdicts = await repos.verifications.list_for_task(task_id)
        assert len(verdicts) == 1, (task.error, task.usage)
        terminal, = verdicts
        outputs = {}
        for check in terminal.checks:
            if check.id in {"chart_provenance", "report_numbers"} and terminal.status == "passed":
                for ref in check.evidence_refs:
                    artifact = (await api.get(f"/artifacts/{ref}")).raise_for_status()
                    if artifact.headers["content-type"].startswith("text/html"):
                        outputs[check.id] = artifact.text
        return task, terminal, outputs


def analysis_artifact(ctx):
    ref = query_refs(ctx)[-1]
    return ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content":
                               f"## Question\nPrepare the table.\n## Answer\nThe query was run.\n## Evidence\n{ref}"})


@pytest.mark.asyncio
async def test_preflight_reports_missing_query_and_reuses_completed_write(tmp_path):
    source = tmp_path / "records.csv"
    source.write_text("item,score\nA,8\n", encoding="utf-8")
    draft = ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content":
                                 "## Question\nPrepare the table.\n## Answer\nThe source table is available.\n## Evidence\nSee query receipt."})

    goal = "Rank the total by item. There may be duplicate records."

    def repair(ctx):
        initial = [m["content"] for m in ctx.messages if m["role"] == "user" and goal in m["content"]]
        assert len(initial) == 1 and initial[0].count("Keep ambiguous matches separate") == 1
        feedback, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        assert "the result cites no query evidence" in feedback
        assert written_artifact(ctx) in feedback
        return tool_step(("data.query", {"sql": "SELECT item, score FROM records"}))

    script = [tool_step(("data.connect", {"path": str(source), "name": "records"})), tool_step(draft),
              result_step("Attempted submission."), repair,
              lambda ctx: result_step("Table ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, _, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"])
    assert task.goal == goal
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 5 and task.usage.tool_calls == 3


@pytest.mark.asyncio
async def test_token_runway_warns_while_artifact_can_still_be_written(tmp_path):
    source = tmp_path / "records.csv"
    source.write_text("item,score\nA,8\n", encoding="utf-8")

    def query(ctx):
        tools = ctx.tool_specs
        submit = [tool for tool in tools if tool.name == "submit_result"]
        full_cost = context_sizes.measure(ctx.messages, tools).est_tokens
        submit_cost = context_sizes.measure(ctx.messages, submit).est_tokens
        output = ctx.remaining_budget.total_tokens - 2 * full_cost - submit_cost - 1600
        assert 0 < output <= 12_000
        return tool_step(("data.query", {"sql": "SELECT item, score FROM records"})).model_copy(
            update={"usage": Usage(input_tokens=full_cost, output_tokens=output)})

    def write(ctx):
        assert ctx.remaining_budget.model_calls > 2
        assert any("last affordable work-tool turn" in m.get("content", "") for m in ctx.messages)
        return tool_step(analysis_artifact(ctx))

    script = [tool_step(("data.connect", {"path": str(source), "name": "records"})), query, write,
              lambda ctx: result_step("Table ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, _, _ = await run_analysis(tmp_path, source, script, goal="Prepare the table.", required=["analysis"],
                                   total_tokens=24_000)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 4 and task.usage.total_tokens <= 24_000


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["diagnostic", "blank_metric", "ready"])
async def test_csv_contract_checks_committed_query_columns_and_nonempty_cells(tmp_path, case):
    source = tmp_path / "records.csv"
    source.write_text("item,score,note\nA,8,\nB,9,\n", encoding="utf-8")
    queries = {"diagnostic": "SELECT count(*) AS total FROM records",
               "blank_metric": "SELECT item, CAST(NULL AS DOUBLE) AS score, note FROM records",
               "ready": "SELECT item, score, note FROM records ORDER BY item"}
    script = [tool_step(("data.connect", {"path": str(source), "name": "records"})),
              tool_step(("data.query", {"sql": queries[case]})), lambda ctx: tool_step(analysis_artifact(ctx)),
              lambda ctx: result_step("Query ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    goal = 'Return the final CSV.\nCSV output schema: {"columns":["item","score","note"],"nonempty":["score"]}'
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"], model_calls=4)
    detail = next(check.detail for check in verdict.checks if check.id == "report_numbers")
    if case == "ready":
        assert task.status is TaskStatus.SUCCEEDED
    else:
        assert task.status is TaskStatus.FAILED
        assert ("columns must be" if case == "diagnostic" else "'score' is blank at data row 1") in detail


@pytest.mark.asyncio
async def test_csv_query_warns_before_submission_and_repair_uses_only_final_receipt(tmp_path):
    source = tmp_path / "observations.csv"
    source.write_text("station,reading\nA,0\nB,4\n", encoding="utf-8")
    goal = ('Export readings by station.\nCSV output schema: '
            '{"columns":["station","reading"],"nonempty":["reading"]}')

    def query(sql):
        return tool_step(("data.query", {"sql": sql, "full_csv": True, "limit": 1}))

    def fix_order(ctx):
        text = tool_texts(ctx)[-1]
        assert "CSV output columns must be" in text and "Full CSV ready" not in text
        return query("SELECT station, nullif(reading, 4) AS reading FROM observations ORDER BY station")

    def fix_missing(ctx):
        text = tool_texts(ctx)[-1]
        assert "reading" in text and "required" in text and "Full CSV ready" not in text
        return query("SELECT station, reading FROM observations ORDER BY station")

    def write(ctx):
        assert "sole submit_result.evidence" in tool_texts(ctx)[-1]
        return tool_step(analysis_artifact(ctx))

    script = [tool_step(("data.connect", {"path": str(source), "name": "observations"})),
              query("SELECT reading, station FROM observations"), fix_order, fix_missing, write,
              lambda ctx: result_step("Table ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[-1:])]
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"], model_calls=6)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 6
    assert len(next(c for c in verdict.checks if c.id == "query_evidence").evidence_refs) == 1


@pytest.mark.asyncio
async def test_real_chart_and_report_preserve_missing_values(tmp_path):
    source = tmp_path / "measurements.csv"
    source.write_text("category,region,amount\nA,North,8\nB,South,\n", encoding="utf-8")

    def chart(ctx, kind):
        return tool_step(("charts.render", {"query_ref": query_refs(ctx)[-1], "title": "Recorded amounts", "chart_type": kind}))

    def draft(ctx):
        report = ("reports.render", {"title": "Recorded amounts", "sections": [
            {"type": "chart", "chart_ref": rendered_ref(ctx, "chart")},
            {"type": "table", "query_ref": query_refs(ctx)[-1], "columns": ["category", "amount"]},
        ]})
        return tool_step(analysis_artifact(ctx), report)

    def bar(ctx):
        assert any("heatmap measure has missing cells" in text for text in tool_texts(ctx))
        return chart(ctx, "bar")

    def submit(ctx):
        return result_step("Outputs ready.", {"analysis": written_artifact(ctx), "chart": rendered_ref(ctx, "chart"),
                                              "report": rendered_ref(ctx, "report")}, query_refs(ctx))

    script = [tool_step(("data.connect", {"path": str(source), "name": "measurements"})),
              tool_step(("data.query", {"sql": "SELECT category, region, amount FROM measurements ORDER BY category"})),
              lambda ctx: chart(ctx, "heatmap"), bar, draft, submit]
    task, _, html = await run_analysis(tmp_path, source, script, goal="Deliver a chart and table of recorded amounts.",
                                      required=["analysis", "chart", "report"])
    assert task.status is TaskStatus.SUCCEEDED, task.error
    for contents in html.values():
        option = json.JSONDecoder().raw_decode(contents.split("ch.setOption(", 1)[1])[0]
        assert option["series"][0]["data"] == [8.0, None]
    assert "<td>B</td><td></td>" in html["report_numbers"]

@pytest.mark.parametrize("goal", [
    "Save the results to parcels.csv with one row per shipment.",
    "Output: Save the result as amounts.csv.",
    "Please export the final table to revised.csv",
    "Write 'sample.csv'.",
])
def test_requested_file_export_requires_the_complete_query(goal):
    assert requires_full_csv(goal)


@pytest.mark.parametrize("goal", [
    'Read input.csv containing columns "Code" and "Quantity". Summarize the delivery.',
    'Do not save the result as notes.csv.',
    'Explain how to export the table to info.csv.',
    'Save the result to notes.csv.xlsx.',
    'The example runs save input.csv for the next job.',
])
def test_referencing_a_file_is_not_a_delivery_contract(goal):
    assert not requires_full_csv(goal)
    assert CsvOutputSchema.from_goal(goal) is None


def test_requested_schema_ignores_earlier_input_columns():
    request = ('Open stock.csv with columns "product" and "weight". '
               'Save the results to shipment.csv containing columns "product" and "mass".')
    assert CsvOutputSchema.from_goal(request).columns == ["product", "mass"]


def test_input_description_after_output_does_not_set_columns():
    request = 'Save the final result to items.csv. Read stock.csv with columns "ID" and "Quantity".'
    assert requires_full_csv(request) and CsvOutputSchema.from_goal(request) is None
