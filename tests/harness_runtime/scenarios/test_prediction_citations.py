"""Lock predicted claims to a row key and period, including repair through the real Worker."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness.contracts import TaskStatus, canonical_hash
from harness.results.checkers.analysis_artifacts import bind_markdown
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_w5_da1_analysis import annotated, outlet, query_rows, rendered_ref


@pytest.mark.asyncio
async def test_alias_must_match_the_entire_key_sequence_even_for_an_uncited_claim():
    def table(ref, keys):
        audit = {"spec": {"target": "y", "key": "code", "keep": ["alias", "period"], "output": "estimate"},
                 "scored_key_hash": canonical_hash(["Hill", "Dale"])}
        record = SimpleNamespace(columns=["alias", "period", "estimate"], series_numeric_columns=["estimate"],
                                 science=audit)
        return QueryTable(ref, record, [[keys[0], "2026-08", "3.1"], [keys[1], "2026-09", "6.1"]])

    good = table("verified", ["Hill", "Dale"])
    cell = NumberReference(**outlet("amount", good.ref, "estimate", 0, "2026-08"))
    assert good.number(cell) == "3.1"
    with pytest.raises(AnalysisEvidenceError, match="reference_period"):
        good.number(cell.model_copy(update={"row": 1}))
    evidence = SimpleNamespace(table=AsyncMock(return_value=good), use_columns=Mock(),
                               valid_query_tables=AsyncMock(return_value=[good]))
    assert await verify_numbers(evidence, "2026-08 3.1") == [good.ref]
    with pytest.raises(AnalysisEvidenceError, match="placeholder_binding"):
        await bind_markdown(evidence, "## Answer\n{{amount}} and {{amount}}", [cell])
    for keys in (["Dale", "Hill"], ["Hill", "Hill"]):
        bad = table("wrong", keys)
        claim = annotated("3.1", cell.model_dump() | {"query_ref": bad.ref})
        evidence = SimpleNamespace(table=AsyncMock(return_value=bad), use_columns=Mock(),
                                   valid_query_tables=AsyncMock(return_value=[bad]))
        for text in (claim, "2026-08 3.1"):
            with pytest.raises(AnalysisEvidenceError, match="reference_prediction_key"):
                await verify_numbers(evidence, text)
        evidence.valid_query_tables.return_value = [good, bad]
        with pytest.raises(AnalysisEvidenceError, match="ambiguous_cell"):
            await verify_numbers(evidence, "2026-08 3.1")
        evidence.use_columns.assert_not_called()
    with pytest.raises(AnalysisEvidenceError, match="no_same_period_cell") as failure:
        await verify_numbers(evidence, "2026-10 3.1")
    assert "science.keep: key and period." in ("analysis Answer: " + str(failure.value))[:300]


@pytest.mark.asyncio
async def test_worker_repairs_missing_key_then_missing_period_in_budget(tmp_path):
    pytest.importorskip("sklearn")
    source = tmp_path / "points.csv"
    source.write_text("code,month,x,y,cohort\nDale,2026-08,4,,predict\nHill,2026-08,5,,predict\n"
                      "A,2026-07,1,3,train\nB,2026-07,3,7,train\n"
                      "West,2026-08,-1,,predict\n", encoding="utf8")

    def query(*keep):
        return tool_step(("data.query", {
            "sql": "SELECT *, code AS label, month AS period FROM points WHERE x > 0 ORDER BY code DESC",
            "science": {"method": "linear_regression", "key": "code", "features": ["x"], "target": "y",
                        "split": "cohort", "output": "estimate", "keep": list(keep)},
        }))

    def write(ctx, manual=False):
        ref = query_refs(ctx)[-1]
        rows = query_rows(ctx, ref)
        row = rows[0]
        assert "scored_key_hash" not in tool_texts(ctx)[-1]
        assert canonical_hash(["Hill", "Dale"]) not in tool_texts(ctx)[-1]
        if len(query_refs(ctx)) == 3:
            assert [r[:2] for r in rows] == [["Hill", "2026-08"], ["Dale", "2026-08"]]
        binding = outlet("first", ref, "estimate", 0, "2026-08")
        if len(query_refs(ctx)) <= 2:
            assert "science.keep" in tool_texts(ctx)[-1]
        if manual:
            return tool_step(draft("Hill " + annotated(row[-1], binding), ref))
        return tool_step(draft("Hill {{first}}", ref, number_refs=[binding]))

    def after_missing_key(ctx):
        error = tool_texts(ctx)[-1]
        assert "reference_prediction_key" in error and "science.keep" in error
        assert "wrote artifact" not in error
        return query("label", "cohort")

    def repair(ctx):
        hint, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        assert all(word in hint for word in ("reference_period_column", "science.keep", "number_refs"))
        assert "Hill" not in hint and "<!--" not in hint
        return query("label", "period")

    def submit(ctx):
        return result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[-1:])

    script = [tool_step(("data.connect", {"path": str(source), "name": "points"})),
              query("period"), write, after_missing_key, lambda ctx: write(ctx, True), submit, repair, write, submit]
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal="Report Hill's estimate for August.",
                                           required=["analysis"], model_calls=9, total_tokens=96_000)
    assert task.status is TaskStatus.SUCCEEDED and verdict.status == "passed", task.error
    assert (task.usage.model_calls, task.usage.tool_calls) == (9, 7)


@pytest.mark.asyncio
async def test_uncited_wrong_period_is_repaired_with_two_cells_from_one_report_table(tmp_path):
    source = tmp_path / "stock.csv"
    source.write_text("period,sold,returned\n2026-08,37,9\n", encoding="utf8")

    def write(ctx):
        ref, = query_refs(ctx)
        section = {"type": "table", "query_ref": ref}
        return tool_step(draft("2026-07 Sold 37 units.", ref),
                         ("reports.render", {"title": "Inventory", "sections": [section]}))

    def submit(ctx):
        return result_step("Ready.", {"analysis": written_artifact(ctx), "report": rendered_ref(ctx, "report")},
                           query_refs(ctx))

    def repair(ctx):
        hint, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        assert "uncited_number:no_same_period_cell" in hint and "number_refs" in hint
        assert "Sold 37" not in hint and "2026-08" not in hint
        ref, = query_refs(ctx)
        cells = [outlet(col, ref, col, 0, "2026-08") for col in ("sold", "returned")]
        return tool_step(draft("1. 2026-08 Sold {{sold}} units.\n2. 2026-08 Returned {{returned}} units.",
                               ref, number_refs=cells))

    script = [tool_step(("data.connect", {"path": str(source), "name": "stock"})),
              tool_step(("data.query", {"sql": "SELECT period, sold, returned FROM stock"})),
              write, submit, repair, submit]
    goal = "Prepare an HTML report.\n1. How many units sold in August?\n2. How many units returned in August?"
    task, verdict, outputs = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis", "report"])
    assert task.status is TaskStatus.SUCCEEDED and verdict.status == "passed", task.error
    html = outputs["report_numbers"]
    assert html.count("<table") == 1 and 'data-query-ref="' in html
    assert "<td>2026-08</td><td>37</td><td>9</td>" in html


@pytest.mark.asyncio
async def test_file_only_delivery_can_remove_incidental_counts_without_changing_csv(tmp_path):
    source = tmp_path / "products.csv"
    source.write_text("product,units\nElm,7\nAsh,4\n", encoding="utf8")

    def write(ctx, repair=False):
        ref, = query_refs(ctx)
        if repair:
            hint, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
            assert "uncited_number:no_same_period_cell" in hint and "incidental counts" in hint
            assert "requested values" in hint and "number_refs" in hint
        return tool_step(draft("Units by product." if repair else "Exported 2 rows.", ref))

    def submit(ctx):
        return result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    script = [tool_step(("data.connect", {"path": str(source), "name": "products"})),
              tool_step(("data.query", {"sql": "SELECT product, units FROM products ORDER BY product", "full_csv": True})),
              write, submit, lambda ctx: write(ctx, True), submit]
    goal = 'Export units by product.\nCSV output schema: {"columns":["product","units"],"nonempty":["units"]}'
    task, verdict, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"], model_calls=6)
    assert task.status is TaskStatus.SUCCEEDED and verdict.status == "passed", task.error
    assert task.usage.tool_calls == 4
