"""A numeric-looking label must belong to the cited row, even when periods repeat."""

from types import SimpleNamespace

import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("label,valid", [
    ("QX72", True), ("0034.ZR", True), ("KV83.ZR", True), ("since 2017", False),
    ("QX72 kg", False), ("72", False), ("12.KG", False), ("USD72", False),
    ("QX72%", False), ("17.25", False), ("72 units", False), ("2017", False),
    ("2017-2021", False), ("FY2017", False), ("GBP72", False), ("KG72", False), ("$72", False),
])
async def test_only_exact_row_labels_are_metadata(label, valid):
    record = SimpleNamespace(columns=["symbol", "period", "amount", "note"], series_numeric_columns=["amount"])
    table = QueryTable("locked", record, [[label, "since 2017", "19", "YP95"], ["MH03", "since 2017", "24", ""]])

    class Evidence:
        async def table(self, ref):
            return table

        async def valid_query_tables(self):
            return [table]

        def use_columns(self, ref, columns):
            assert ref == table.ref and columns == ["amount"]

    def cite(row):
        ref = NumberReference(label="m", query_ref=table.ref, column="amount", row=row, period="since 2017")
        return f"{table.rows[row][2]}<!-- da-ref: {ref.model_dump_json()} -->"

    if label == "QX72":
        for text in [f"YP95: {cite(0)}", f"MH03: {cite(0)}", f"QX72: {cite(0)} and {cite(1)}",
                     f"QX72: {cite(0)} and 19 units", "QX72: 19", f"QX72: {cite(0)} and 19%"]:
            with pytest.raises(AnalysisEvidenceError, match="ambiguous_cell"):
                await verify_numbers(Evidence(), text)
    if valid:
        assert await verify_numbers(Evidence(), f"{label}: {cite(0)}") == ["locked"]
    else:
        with pytest.raises(AnalysisEvidenceError, match="ambiguous_cell"):
            await verify_numbers(Evidence(), f"{label}: {cite(0)}")


@pytest.mark.asyncio
@pytest.mark.parametrize("prediction", [False, True])
@pytest.mark.parametrize("capability", ["data_analysis@4", "data_analysis@5"])
async def test_worker_rejects_misbound_table_before_delivery(tmp_path, prediction, capability):
    source = tmp_path / "records.csv"
    if prediction:
        pytest.importorskip("sklearn")
        source.write_text("code,period,x,y,part\nWest Hill,now,5,,predict\nEast Dale,now,4,,predict\n"
                          "A,now,1,3,train\nB,now,3,7,train\n", encoding="utf8")
        request = {"sql": "select * from records order by code desc", "full_csv": True,
                   "science": {"method": "linear_regression", "key": "code", "features": ["x"],
                               "target": "y", "split": "part", "output": "estimate", "keep": ["code", "period"]}}
        text = "| code | period | estimate |\n|---|---|---|\n| East Dale | now | {{ref}} |"
    else:
        source.write_text("period,gross,net,unit\nnow,800,650,kg\n", encoding="utf8")
        request = {"sql": "select * from records"}
        text = "| period | net |\n|---|---|\n| now | *{{ref}}* |"

    def write(ctx, retry=False):
        if retry:
            error = "identifier_mismatch" if prediction else "column_mismatch"
            assert error in tool_texts(ctx)[-1]
        query, = query_refs(ctx)
        ref = dict(label="ref", query_ref=query, period="now", row=int(prediction and retry),
                   column="estimate" if prediction else ("net" if retry else "gross"))
        return tool_step(draft(text, query, number_refs=[ref]))

    steps = [tool_step(("data.connect", {"name": "records", "path": str(source)})),
             tool_step(("data.query", request)), write, lambda ctx: write(ctx, True),
             lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, verdict, _ = await run_analysis(tmp_path, source, steps, goal="Report the requested values in a table.",
                                          required=["analysis"], model_calls=5, total_tokens=40_000,
                                          capability=capability)
    assert task.status == "succeeded" and verdict.status == "passed", task.error


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["date", "code", "amount", "scope"])
async def test_worker_repair_on_repeated_periods(tmp_path, problem):
    source = tmp_path / "batches.csv"
    source.write_text("symbol,period,amount\nQX72,since 2017,19\n0034.ZR,since 2017,24\n", encoding="utf-8")

    def write(ctx, retry=False):
        query, = query_refs(ctx)
        refs = [dict(label=key, query_ref=query, column="amount", row=i, period="since 2017")
                for i, key in enumerate(("alpha", "beta"))]
        correct = "| Batch | Units |\n|---|---|\n| QX72 | {{alpha}} |\n| 0034.ZR | {{beta}} |"
        if retry:
            hint = tool_texts(ctx)[-1]
            assert "wrote artifact" not in hint and "sensitive" not in hint
            if problem == "date":
                assert "period_mismatch" in hint and "2017-06-20" in hint and "row 0" in hint
                assert "filter" in hint and "recompute" in hint and "AS period" not in hint
            else:
                assert "ambiguous_cell" in hint and "number_refs" in hint
                token = {"code": "0034", "amount": "82", "scope": "2017"}[problem]
                assert f"'{token}'" in hint
                if problem == "code":
                    assert "keep" in hint.lower() and "suffix" in hint.lower()
                if problem == "amount":
                    assert "{{table_label.0.column}}" in hint and "zero-based row" in hint
                if problem == "scope":
                    assert "year" in hint
        else:
            correct = {"date": "2017-06-20: {{alpha}}",
                       "code": "0034.ZR: {{alpha}}",
                       "scope": "since 2017: {{alpha}}",
                       "amount": "QX72: {{alpha}} and 82 units"}[problem] + " (sensitive)"
            refs = refs[:1]
        return tool_step(draft(correct, query, number_refs=refs))

    steps = [tool_step(("data.connect", {"name": "batches", "path": str(source)})),
             tool_step(("data.query", {"sql": "SELECT * FROM batches ORDER BY amount"})),
             write, lambda ctx: write(ctx, True),
             lambda ctx: result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))]
    task, verdict, _ = await run_analysis(tmp_path, source, steps, goal="Report units by batch.",
                                           required=["analysis"], model_calls=5, total_tokens=40_000)
    assert task.status == "succeeded" and verdict.status == "passed", task.error
    assert task.usage.model_calls == 5 and task.usage.tool_calls == 4
