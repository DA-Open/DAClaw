"""Keep numerical citations attached to values when a reply uses a choice label."""
import json

import pytest

from harness.contracts import TaskStatus, VerificationStatus
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.results.checkers.analysis_numbers import _REFERENCE_PLACEMENT, verify_numbers
from harness.results.checkers.analysis_time import HistoricalNumbers
from harness.runtime.models import result_step, tool_step

from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, written_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize(("goal", "chosen", "other"), [
    ("Choose a greenhouse fan based on its airflow. Give only the choice label.", "J", "K"),
    ("选择承载量较高的起重设备，只填写选项字母。", "M", "N"),
    ("选择每小时发电量更高的机型，只写小写选项。", "p", "q"),
], ids=["ventilation", "materials-handling", "lowercase"])
async def test_choice_feedback_repairs_the_artifact_with_the_same_query(tmp_path, goal, chosen, other):
    readings = tmp_path / "readings.csv"
    readings.write_text(f"choice,reading\n{chosen},29\n{other},13\n", encoding="utf-8")
    query = "SELECT 'current' AS period, choice, reading FROM readings ORDER BY reading DESC LIMIT 1"

    def write(ctx, *, repaired=False):
        ref, = query_refs(ctx)
        pointer = json.dumps({"label": "reading", "query_ref": ref, "column": "reading", "row": 0, "period": "current"})
        answer = chosen if repaired else f"{chosen}<!-- da-ref: {pointer} -->"
        body = f"## Question\nChoose a configuration.\n## Answer\n{answer}\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    def submit(ctx):
        return result_step("Analysis ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    def repair(ctx):
        feedback, = [message["content"] for message in ctx.messages if message.get("kind") == "analysis_preflight"]
        assert "analysis Answer: line 1, column 2" in feedback
        assert "[misplaced_reference] Keep the choice label plain and cite the query in result evidence." in feedback
        assert "29" not in feedback and len(query_refs(ctx)) == 1
        return write(ctx, repaired=True)

    script = [tool_step(("data.connect", {"path": str(readings), "name": "readings"})),
              tool_step(("data.query", {"sql": query})), write, submit, repair, submit]
    task, verdict, _ = await run_analysis(tmp_path, readings, script, goal=goal, required=["analysis"], model_calls=6)
    assert task.status == TaskStatus.SUCCEEDED and task.usage.model_calls == 6 and task.usage.tool_calls == 4
    assert {check.id: check.status for check in verdict.checks}["report_numbers"] == VerificationStatus.PASSED


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    "**14**<!-- da-ref: {} -->",
    "J<!-- da-history: {} -->",
    "J<!-- da-ref: {} --> plus a reported quantity",
], ids=["quantity", "historical", "not-standalone"])
async def test_other_misplaced_references_keep_the_original_instruction(body):
    with pytest.raises(AnalysisEvidenceError, match="immediately after the numeric value"):
        await verify_numbers(None, body)


@pytest.mark.asyncio
async def test_v5_uses_the_same_choice_hint_without_accepting_the_marker():
    history = HistoricalNumbers(None, None, frozenset())
    with pytest.raises(AnalysisEvidenceError, match="Keep the choice label plain") as failure:
        await history.check("Q<!-- da-ref: {} -->", allow_history=False, history_only=False)
    hint = str(failure.value).split("column 2: ", 1)[1]
    assert len(hint) <= len(_REFERENCE_PLACEMENT)
