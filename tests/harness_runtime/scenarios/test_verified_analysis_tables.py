"""Query projections must be regenerated from the same task when published."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.results.checkers.analysis_artifacts import _check_answer, bind_markdown
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, QueryTable
from harness.runtime.models import result_step, tool_step
from harness.contracts import ToolCall

from .test_analysis_delivery import cell, draft, setup_queries
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact

pytestmark = pytest.mark.asyncio
REF = "art_" + "c" * 32
TABLE = {"label": "rankings", "query_ref": REF, "columns": ["category", "count", "avg"]}
TEMPLATE = draft("Summary\n\n{{rankings}}", REF)[1]["content"]


def ledger(*, capped=False, goal="Compare groups."):
    record = SimpleNamespace(columns=["period", "category", "count", "avg", "excluded"],
                             series_numeric_columns=["count", "avg"], row_count=2, row_count_capped=capped,
                             science=None)
    rows = [["current", "Tier 2 | A", "12", "3.246", "secret"], ["current", "C & D", "7", "", "secret"]]
    query = QueryTable(REF, record, rows)
    args = {"name": "analysis", "content": TEMPLATE, "tables": [TABLE]}
    action = SimpleNamespace(task_id="t", tool="artifacts.write", status="succeeded", receipt_ref="report", id="a",
                             request_hash=ToolCall(tool="artifacts.write", args=args).request_hash())
    return SimpleNamespace(task=SimpleNamespace(id="t", goal=goal), actions=[action], tool_args=AsyncMock(return_value=args),
                           table=AsyncMock(return_value=query), use_columns=lambda *args: None)


@pytest.mark.parametrize("goal,shown", [("Compare groups.", "3.246"), ("Round to two decimal places.", "3.25")])
async def test_visible_rows_are_exact_replay_even_without_rounding(goal, shown):
    evidence = ledger(goal=goal)
    content = await bind_markdown(evidence, TEMPLATE, [], tables=[TABLE])
    assert content.count("<!-- da-ref:") == 3 and f"{shown}<!-- da-ref:" in content
    assert "| category | count | avg |" in content and "Tier 2 \\| A" in content
    assert "secret" not in content and "—" in content and "rankings" not in content
    metadata = SimpleNamespace(id="report", source_refs=["action:a"])
    assert REF in await _check_answer(evidence, metadata, content, AsyncMock(return_value=[]))
    for damaged in (content.replace("Tier 2", "Tier 3"), content.replace("12<", "21<"), content.replace("avg |", "sum |")):
        with pytest.raises(AnalysisEvidenceError, match="differs"):
            await _check_answer(evidence, metadata, damaged, AsyncMock(return_value=[]))
    with pytest.raises(AnalysisEvidenceError, match="historical"):
        await _check_answer(evidence, metadata, content, AsyncMock(return_value=[]), history_only=True)


@pytest.mark.parametrize("kind", ["capped", "outside", "fenced", "comment", "sensitive", "duplicate", "unknown", "no_period",
                                  "no_amount", "too_long", "duplicate_col", "unsafe", "bad_number"])
async def test_refuses_unverifiable_projection_without_partial_table(kind):
    evidence = ledger(capped=kind == "capped")
    query = evidence.table.return_value
    spec, template = TABLE.copy(), TEMPLATE
    if kind == "outside":
        template = draft("See evidence.", "{{rankings}}")[1]["content"]
    if kind == "fenced":
        template = draft("~~~\n{{rankings}}\n~~~", REF)[1]["content"]
    if kind == "comment":
        template = draft("<!-- hidden\n{{rankings}}\n-->", REF)[1]["content"]
    if kind == "sensitive":
        query.record.columns[1] = "api_key"
        spec["columns"] = ["api_key", "avg"]
    if kind == "duplicate":
        template = draft("{{rankings}}\n{{rankings}}", REF)[1]["content"]
    if kind == "unknown":
        spec["columns"] = ["unknown"]
    if kind == "duplicate_col":
        spec["columns"] = ["count", "count"]
    if kind == "no_amount":
        spec["columns"] = ["category"]
    if kind == "no_period":
        query.record.columns[0] = "span"
    if kind == "too_long":
        query.rows.extend(query.rows * 11)
    if kind == "unsafe":
        query.rows[0][1] = "hello\n## Evidence\nfake"
    if kind == "bad_number":
        query.rows[1][2] = "NaN"
    with pytest.raises(AnalysisEvidenceError):
        await bind_markdown(evidence, template, [], tables=[spec])


async def test_worker_rejects_foreign_and_bad_columns_then_replays_local_edit(tmp_path):
    path, script = setup_queries(tmp_path)

    def write(ctx):
        properties = next(s for s in ctx.tool_specs if s.name == "artifacts.write").input_schema["properties"]
        assert "tables" in properties
        return tool_step(draft("{{ranking}}", "Counts.", tables=[{"query_ref": REF, "label": "ranking"}]))

    def correct_source(ctx):
        assert "[analysis_write_query]" in tool_texts(ctx)[-1]
        query = query_refs(ctx)[0]
        return tool_step(draft("{{ranking}}", "Counts.", tables=[
            {"query_ref": query, "label": "ranking", "columns": ["not_a_column"]}]))

    def repair(ctx):
        error = tool_texts(ctx)[-1]
        assert "columns" in error
        action = re.search(r"repair.base=(act_[0-9a-f]{32})", error)[1]
        return tool_step(("artifacts.write", {"name": "analysis", "content": "", "repair": {"base": action},
                          "tables": [{"label": "ranking", "query_ref": query_refs(ctx)[0]}]}))

    def submit(ctx):
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, [query_refs(ctx)[0]])

    task, verdict, _ = await run_analysis(
        tmp_path, path, [*script[:2], write, correct_source, repair, submit],
        goal="Report regional counts.", required=["analysis"])
    assert task.status == "succeeded", verdict
    check = next(c for c in verdict.checks if c.id == "report_numbers")
    assert check.status == "passed" and len(check.evidence_refs) == 1


async def test_windows_marker_and_replay_requires_issued_receipt():
    evidence = ledger()
    content = await bind_markdown(evidence, TEMPLATE.replace("\n", "\r\n"), [], tables=[TABLE])
    assert "Tier 2" in content
    evidence.actions = []
    with pytest.raises(AnalysisEvidenceError, match="no verified write"):
        await _check_answer(evidence, SimpleNamespace(id="report"), content, AsyncMock(return_value=[]))


@pytest.mark.parametrize("order,notice", [("total DESC", True), ("2", True), ("period", False),
                                            ("total DESC LIMIT 2 OFFSET 1", False)])
async def test_worker_reconciles_original_objective_and_same_query_coverage(tmp_path, order, notice):
    source, steps = setup_queries(tmp_path)
    source.write_text("region,units\nEast,2\nNorth,4\nWest,6\n", encoding="utf-8")
    plan = tool_step(("data.workflow_plan", {"goal": "Summarize the regions"}))
    sql = "SELECT region AS period, sum(units) AS total, count(*) AS n FROM sales GROUP BY 1 ORDER BY "
    top = tool_step(("data.query", {"sql": sql + order + ("" if "LIMIT" in order else " LIMIT 2")}))
    other = tool_step(("data.query", {"sql": "SELECT 'all' AS period, sum(units) AS total FROM sales"}))

    def answer(ctx):
        workflow = next(t for t in tool_texts(ctx) if "planned_layers" in t)
        assert "ranking_check" in workflow and "effect_check" not in workflow
        ref = query_refs(ctx)[-1]
        return tool_step(draft("Overall {{value}}.", ref, number_refs=[
            cell(ref, row=0, column="total", period="all", label="value")]))

    def improve(ctx):
        ref = query_refs(ctx)[0]
        feedback = tool_texts(ctx)[-1]
        assert ("ordered metric" in feedback) is notice
        if notice:
            assert ref in feedback
        return tool_step(draft("Ranked regions\n\n{{regions}}", ref, tables=[
            {"query_ref": ref, "label": "regions", "columns": ["period", "total"]}]))

    def submit(ctx):
        assert "ordered metric" not in tool_texts(ctx)[-1]
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], plan, top, other, answer, improve, submit],
        goal="Rank regions by total.\n\n## Deliverable rules\nNo separate regression appendix.",
        required=["analysis"], model_calls=7)
    assert task.status == "succeeded" and verdict.status == "passed"


@pytest.mark.parametrize("mention", ["rankings.2.avg", "rankings.1.avg", "private.0.avg", "rankings.1.category",
                                     "rankings.0.excluded", "rankings.-1.avg", "rankings.00.avg"])
async def test_cell_quotes_never_infer_a_hidden_missing_or_unknown_value(mention):
    with pytest.raises(AnalysisEvidenceError, match="table_cell"):
        await bind_markdown(ledger(), TEMPLATE.replace("Summary", "{{" + mention + "}}"), [], tables=[TABLE])


async def test_exact_cell_quotes_use_the_same_period_and_rounding_and_reject_changed_prose():
    evidence = ledger(goal="Use two decimal places.")
    template = TEMPLATE.replace("Summary", "Average {{rankings.0.avg}}. Count {{rankings.1.count}}.")
    args = evidence.tool_args.return_value
    args["content"] = template
    evidence.actions[0].request_hash = ToolCall(tool="artifacts.write", args=args).request_hash()
    content = await bind_markdown(evidence, template, [], tables=[TABLE])
    metadata = SimpleNamespace(id="report", source_refs=["action:a"])
    assert content.count("3.25<!--") == 2 and "Count 7<!--" in content
    assert REF in await _check_answer(evidence, metadata, content, AsyncMock(return_value=[]))
    with pytest.raises(AnalysisEvidenceError, match="differs"):
        await _check_answer(evidence, metadata, content.replace("Count 7", "Count 8"), AsyncMock(return_value=[]))


async def test_report_feedback_combines_labels_headings_and_table_errors():
    from harness.results.checkers.analysis_numbers import CitationProblem

    evidence = ledger()
    evidence.table.return_value.record.columns[0] = "wrong"
    with pytest.raises(CitationProblem, match="period") as error:
        await bind_markdown(evidence, TEMPLATE.replace("Summary", "### 1. Score {{score}}"), [], tables=[TABLE])
    assert "missing: score" in error.value.write_hint and "unnumbered headings" in error.value.write_hint


@pytest.mark.parametrize("goal,explore", [("Why does volume vary by branch?", True),
                                         ("按区统计数量。", False), ("哪些因素影响数量？", True),
                                         ("Estimate the contribution of branch size to revenue.", True)])
async def test_worker_probes_only_for_driver_questions_and_uses_rendered_cells(tmp_path, goal, explore):
    source, steps = setup_queries(tmp_path)
    source.write_text("region,units,order_id\n" + "".join(
        f"{'West' if n % 2 else 'East'},{n + 4},{n + 2}\n" for n in range(20)), encoding="utf8")

    def answer(ctx):
        profile = tool_texts(ctx)[-2]
        assert ("possible group contrasts" in profile) is explore
        assert profile.count("possible numeric relationships") == int(explore)
        ref, = query_refs(ctx)
        return tool_step(draft("West {{locations.1.units}}.\n\n{{locations}}", ref,
                               tables=[{"label": "locations", "query_ref": ref}]))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [*steps[:2], answer,
                           lambda ctx: result_step("Checked.", {"analysis": written_artifact(ctx)}, query_refs(ctx))],
        goal=goal, required=["analysis"])
    assert task.status == "succeeded", verdict


@pytest.mark.parametrize("table", [True, False])
@pytest.mark.parametrize("goal", ["Explain.", "Use two decimal places."])
async def test_method_numbers_share_the_write_receipt_without_moving_the_answer(goal, table):
    from harness.results.checkers.analysis_evidence import NumberReference
    from harness.results.checkers.analysis_artifacts import markdown_answer

    evidence = ledger(goal=goal)
    ref = NumberReference.model_validate(cell(REF, label="n", column="count", row=0, period="current"))
    args = evidence.tool_args.return_value
    if table:
        template = TEMPLATE + "\nChecked {{n}} records. Mean {{rankings.0.avg}}."
    else:
        args.pop("tables")
        template = draft("Summary.", REF)[1]["content"] + "\nChecked {{n}} records."
    args.update(content=template, number_refs=[ref.model_dump()])
    evidence.actions[0].request_hash = ToolCall(tool="artifacts.write", args=args).request_hash()
    content = await bind_markdown(evidence, template, [ref], tables=args.get("tables", ()))
    assert "Checked 12<!-- da-ref:" in content and "Checked" not in markdown_answer(content)
    metadata = SimpleNamespace(id="report", source_refs=["action:a"])
    check = AsyncMock(return_value=[REF])
    assert REF in await _check_answer(evidence, metadata, content, check)
    assert "Checked 12<!-- da-ref:" in check.call_args.args[1]
    for bad in (content.replace("Checked 12", "Checked 13"), content.partition("\nChecked")[0]):
        with pytest.raises(AnalysisEvidenceError, match="differs"):
            await _check_answer(evidence, metadata, bad, check)


@pytest.mark.parametrize("notes", ["~~~\n{{n}}\n~~~", "<!-- {{n}} -->", "{{n}} {{n}}", "{{n}} {{bad}}"])
async def test_evidence_cannot_hide_duplicate_or_unbound_amounts(notes):
    from harness.results.checkers.analysis_evidence import NumberReference

    ref = NumberReference.model_validate(cell(REF, label="n", column="count", row=0, period="current"))
    with pytest.raises(AnalysisEvidenceError, match="placeholder_binding"):
        await bind_markdown(ledger(), TEMPLATE + "\n" + notes, [ref], tables=[TABLE])


async def test_one_repair_turn_can_address_missing_labels_and_wrong_period():
    from harness.results.checkers.analysis_evidence import NumberReference
    from harness.results.checkers.analysis_numbers import CitationProblem

    ref = NumberReference.model_validate(cell(REF, column="count", row=0, period="past"))
    template = draft("Count {{west}} and {{other}}.", REF)[1]["content"]
    with pytest.raises(CitationProblem, match="placeholder_binding") as error:
        await bind_markdown(ledger(), template, [ref])
    assert "missing: other" in error.value.write_hint and "west [period_mismatch]" in error.value.write_hint


async def test_batch_feedback_marks_each_period_and_uncited_claim_without_guessing_a_correction():
    from harness.results.checkers.analysis_evidence import NumberReference
    from harness.results.checkers.analysis_numbers import CitationProblem

    evidence = ledger()
    evidence.valid_query_tables = AsyncMock(return_value=[evidence.table.return_value])
    refs = [NumberReference.model_validate(cell(REF, column="count", label=label, period="current"))
            for label in ("east", "west")]
    template = draft("In June {{east}}.\nIn August {{west}}.\nTotal 54321.", REF)[1]["content"]
    with pytest.raises(CitationProblem, match="period_mismatch") as error:
        await bind_markdown(evidence, template, refs)
    hint = error.value.write_hint
    assert "east" in hint and "west" in hint and "54321" in hint
    assert "54321" not in str(error.value)
    with pytest.raises(AnalysisEvidenceError, match="uncited_number"):
        await bind_markdown(evidence, template.replace("In June", "East").replace("In August", "West"), refs)


async def test_worker_distinguishes_a_connected_filename_from_unsupported_claims(tmp_path):
    path = tmp_path / "shipment-815.csv"
    path.write_text("region,units\nEast,11\nWest,43\n", encoding="utf8")
    script = [tool_step(("data.connect", {"path": str(path), "name": "shipments"})),
              tool_step(("data.query", {"sql": "SELECT region AS period, units FROM shipments ORDER BY 1"}))]

    def propose(ctx, note):
        ref = query_refs(ctx)[0]
        return tool_step(draft("West: {{west}}.", note, number_refs=[cell(ref), cell(ref, label="east",
                                                                                  row=0, period="East")]))

    def unknown(ctx):
        return propose(ctx, "Source: `shipment-816.csv`. East: {{east}}.")

    def extra_claim(ctx):
        assert "uncited_number" in tool_texts(ctx)[-1]
        return propose(ctx, "Source: `shipment-815.csv`. East: {{east}}. Total 999.")

    def checked(ctx):
        assert "uncited_number" in tool_texts(ctx)[-1]
        return propose(ctx, "Source: **shipment-815.csv**. East: {{east}}.")

    def submit(ctx):
        return result_step("Checked.", {"analysis": written_artifact(ctx)}, [query_refs(ctx)[0]])

    task, verdict, _ = await run_analysis(tmp_path, path, [*script, unknown, extra_claim, checked, submit],
                                          goal="Report regional units.", required=["analysis"])
    assert task.status == "succeeded", verdict


async def test_worker_reports_ties_without_changing_rank_or_forcing_a_retry(tmp_path):
    source, steps = setup_queries(tmp_path)
    source.write_text("region,units\nEast,2\nNorth,4\nWest,4\n", encoding="utf-8")
    sql = "SELECT region AS period, sum(units) AS total FROM sales GROUP BY 1 ORDER BY total DESC"
    top = tool_step(("data.query", {"sql": sql + " LIMIT 2"}))

    def answer(ctx):
        assert "Order check:" in tool_texts(ctx)[-1]
        return tool_step(draft("Leaders\n\n{{sites}}", query_refs(ctx)[0],
                               tables=[{"label": "sites", "query_ref": query_refs(ctx)[0]}]))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], top, answer,
                           lambda ctx: result_step("Done.", {"analysis": written_artifact(ctx)}, query_refs(ctx))],
        required=["analysis"], goal="Report the leading regions.")
    assert task.status == "succeeded", verdict
    assert any(c.id == "delivery_evidence" and c.status == "passed" for c in verdict.checks)


@pytest.mark.parametrize("table_error", [False, True])
async def test_column_repair_keeps_method_slots_and_omits_private_output_names(table_error):
    from harness.results.checkers.analysis_evidence import NumberReference
    from harness.results.checkers.analysis_numbers import CitationProblem

    evidence = ledger()
    table = evidence.table.return_value
    table.record.columns[-1] = "access_token"
    table.record.series_numeric_columns.append("access_token")
    text = TEMPLATE + "\nChecked {{population}}."
    ref = NumberReference.model_validate(cell(REF, label="population", period="current",
                                                column="count" if table_error else "bad_name"))
    spec = TABLE | {"columns": ["category", "missing"]} if table_error else TABLE
    reason = "table_columns" if table_error else "reference_column"
    with pytest.raises(CitationProblem, match=reason) as err:
        await bind_markdown(evidence, text, [ref], tables=[spec])
    hint = err.value.write_hint
    assert "unused" not in hint and "placeholder_binding" not in hint
    assert ("rankings" if table_error else "population") in hint
    assert "count" in hint and "avg" in hint and "access_token" not in hint and "secret" not in hint


@pytest.mark.parametrize("goal,matched", [
    ("Quantify the impact of shift length on monthly fuel use.", True),
    ("按季度分析各类支出对成本波动的贡献。", True),
    ("Report the total fuel used.\n\nData dictionary:\n- impact: value per month", False),
    ("Summarize fuel use.\n字段说明：\n- 影响：每月消耗值", False),
    ("Report weekly fuel use.\nData dictionary:\n- fuel: litres\nHow did shifts affect it?", True),
])
async def test_window_guidance_follows_the_requested_effect_not_the_dictionary(tmp_path, goal, matched):
    source, steps = setup_queries(tmp_path)
    plan = tool_step(("data.workflow_plan", {"goal": "Summarize the data."}))

    def write(ctx):
        workflow = next(t for t in tool_texts(ctx) if "planned_layers" in t)
        assert ("window_check" in workflow) is matched
        return tool_step(draft("West {{west}}.", query_refs(ctx)[0],
                               number_refs=[cell(query_refs(ctx)[0])]))

    task, verdict, _ = await run_analysis(
        tmp_path, source, [steps[0], plan, steps[1], write,
                           lambda ctx: result_step("Done.", {"analysis": written_artifact(ctx)}, query_refs(ctx))],
        required=["analysis"], goal=goal)
    assert task.status == "succeeded", verdict


async def test_table_repair_reports_both_marker_and_columns_without_values():
    from harness.results.checkers.analysis_numbers import CitationProblem

    evidence = ledger()
    with pytest.raises(CitationProblem) as problem:
        await bind_markdown(evidence, TEMPLATE.replace("{{rankings}}", "Inline {{rankings}}"), [],
                            tables=[TABLE | {"columns": ["missing"]}])
    assert "table_label" in str(problem.value) and "table_columns" in problem.value.write_hint
    assert "secret" not in problem.value.write_hint and "3.246" not in problem.value.write_hint
    assert "3.246" in await bind_markdown(evidence, TEMPLATE, [], tables=[TABLE])
