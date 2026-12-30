
import pytest

from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_w5_da1_analysis import outlet, rendered_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "missing_item", "uncited_item", "wrong_row", "normal", "limitation", "ignored",
    "missing_column", "wrong_report_row", "optional", "export",
])
async def test_required_report_coverage_before_submit(tmp_path, case):
    source = tmp_path / "repairs.csv"
    source.write_text("period,arrived,fixed\n2024-03,31,15\n2024-04,38,27\n", encoding="utf-8")
    goal = "1. How many arrived in March?\n2. How many were fixed in April?"
    if case == "export":
        goal += "\nfull_csv=true"
    if case == "limitation":
        goal = "1. How many arrived in March?\n2. How many repairs needed replacement parts?"
    required = ["analysis"] if case == "optional" else ["analysis", "report"]
    retry = case in {"missing_item", "uncited_item", "wrong_row"}

    def write(ctx, corrected=False):
        query, = query_refs(ctx)
        answer = "1. March arrivals {{a}}."
        refs = [outlet("a", query, "arrived", 0, "2024-03")]
        if corrected or case in {"normal", "wrong_row", "missing_column", "wrong_report_row"}:
            answer += "\n2. April fixes {{b}}."
            row = 0 if case == "wrong_row" and not corrected else 1
            refs.append(outlet("b", query, "fixed", row, "2024-04"))
        elif case == "uncited_item":
            answer += "\n2. See the table."
        elif case == "limitation":
            answer += "\n2. No data on replacement parts."
        return draft(answer, query, number_refs=refs)

    def produce(ctx):
        calls = [write(ctx)]
        if "report" in required:
            columns = ["period", "arrived"] if case == "missing_column" else ["period", "arrived", "fixed"]
            query, = query_refs(ctx)
            section = {"type": "table", "query_ref": query, "columns": columns}
            if case == "wrong_report_row":
                section = {"type": "narrative", "text": "March arrivals {{a}}, March fixes {{b}}.",
                           "number_refs": [outlet("a", query, "arrived", 0, "2024-03"),
                                           outlet("b", query, "fixed", 0, "2024-03")]}
            calls.append(("reports.render", {"title": "Workshop totals", "sections": [section]}))
        return tool_step(*calls)

    def submit(ctx):
        artifacts = {"analysis": written_artifact(ctx)}
        if "report" in required:
            artifacts["report"] = rendered_ref(ctx, "report")
        return result_step("Workshop totals.", artifacts, query_refs(ctx))

    def decide(ctx):
        receipt, = [m["content"] for m in ctx.messages if m.get("name") == "artifacts.write"]
        if case == "wrong_row":
            assert "period_mismatch" in receipt and "wrote artifact" not in receipt
            return tool_step(write(ctx, True))
        assert "wrote artifact" in receipt
        if retry and "report_coverage" in receipt:
            assert "item 2" in receipt.lower() and "number_refs" in receipt
            assert "March arrivals" not in receipt and "April fixes" not in receipt
            return tool_step(write(ctx, True))
        if case in {"normal", "limitation", "optional", "export"}:
            assert "report_coverage" not in receipt
        return submit(ctx)

    script = [tool_step(("data.connect", {"path": str(source), "name": "repairs"})),
              tool_step(("data.query", {"sql": "SELECT * FROM repairs ORDER BY period"})),
              produce, decide, submit]
    task, verdict, html = await run_analysis(tmp_path, source, script, goal=goal, required=required,
                                             model_calls=5 if retry else 4, total_tokens=40_000)
    failure = [c.detail for c in verdict.checks if c.status == "failed"]
    if case == "export":
        assert verdict.status == "failed" and any("[full_csv_required]" in error for error in failure)
        return
    if case in {"ignored", "missing_column", "wrong_report_row"}:
        assert verdict.status == "failed" and any("[report_coverage]" in error for error in failure)
        assert any("item 2" in error.lower() for error in failure)
        return
    assert task.status == "succeeded" and verdict.status == "passed", failure
    assert task.usage.model_calls == (5 if retry else 4)
    if "report" in required:
        assert "<td>2024-04</td><td>38</td><td>27</td>" in html["report_numbers"]
