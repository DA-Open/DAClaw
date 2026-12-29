import pytest

from harness.contracts import TaskStatus, Usage
from harness.runtime import messages
from harness.runtime.models import tool_step
from harness.runtime.models.base import build_step

from .test_analysis_delivery import draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_w5_da1_analysis import rendered_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "report", "chart", "requested", "required", "wrong_id", "wrong_report", "complete",
    "unavailable", "bad_number", "drop_evidence",
])
async def test_last_call_can_reuse_rendered_output(tmp_path, case):
    source = tmp_path / "dispatch.csv"
    source.write_text("period,units\nSpring,17\nSummer,23\n", encoding="utf-8")
    goal = "Create an HTML report of dispatch totals." if case == "requested" else "Show dispatch totals."
    required = ["analysis", "report"] if case == "required" else ["analysis"]
    kind = "chart" if case in {"chart", "unavailable"} else "report"
    field = "analysis" if case == "wrong_id" else kind

    def produce(ctx):
        ref = query_refs(ctx)[-1]
        answer = "See chart." if kind == "chart" else "See HTML report."
        if case in {"requested", "required"}:
            answer = "Dispatch totals by season."
        if case == "bad_number":
            answer = "Spring had 999 units."
        chart = ("charts.render", {"query_ref": ref, "title": "Dispatch totals"})
        report = ("reports.render", {"title": "Dispatch totals", "sections": [{"type": "table", "query_ref": ref}]})
        return tool_step(draft(answer, ref), chart if case == "chart" else report)

    def submit(ctx, retry=False):
        artifacts = {"analysis": written_artifact(ctx)}
        if case in {"complete", "wrong_id", "bad_number"}:
            artifacts[kind] = rendered_ref(ctx, kind)
        if case in {"wrong_id", "wrong_report"}:
            artifacts[field] = query_refs(ctx)[0]
        evidence = query_refs(ctx)
        if retry:
            note, = [m for m in ctx.messages if m.get("kind") == "analysis_preflight"]
            assert note["tool_call_id"] == "initial"
            assert [spec.name for spec in ctx.tool_specs] == ["submit_result"]
            receipt = written_artifact(ctx) if field == "analysis" else rendered_ref(ctx, kind)
            assert f"artifacts.{field}" in note["content"] and receipt in note["content"]
            assert "Spring" not in note["content"] and "Summer" not in note["content"]
            artifacts[field] = receipt
            if case == "drop_evidence":
                evidence = []
        return build_step(model="scripted", protocol="scripted", text="", usage=Usage(), calls=[messages.ToolCallPart(
            id="retry" if retry else "initial", name="submit_result",
            args={"summary": "Dispatch totals.", "artifacts": artifacts, "evidence": evidence},
        )])

    script = [tool_step(("data.connect", {"path": str(source), "name": "dispatch"})),
              tool_step(("data.query", {"sql": "SELECT period, units FROM dispatch ORDER BY period"})),
              produce, submit, lambda ctx: submit(ctx, retry=True)]
    task, verdict, html = await run_analysis(tmp_path, source, script, goal=goal, required=required,
                                             model_calls=5, total_tokens=40_000)
    if case in {"unavailable", "bad_number", "drop_evidence"}:
        problem = {"unavailable": "[missing_attachment]", "bad_number": "analysis Answer",
                   "drop_evidence": "no query evidence"}[case]
        assert verdict.status == "failed" and any(problem in c.detail for c in verdict.checks), verdict
        assert task.usage.model_calls == (5 if case == "drop_evidence" else 4)
        return
    assert task.status is TaskStatus.SUCCEEDED, [c.detail for c in verdict.checks if c.status == "failed"]
    assert task.usage.model_calls == (4 if case == "complete" else 5)
    if kind == "report":
        assert "<td>Spring</td><td>17</td>" in html["report_numbers"]
    else:
        assert "ch.setOption(" in html["chart_provenance"]
