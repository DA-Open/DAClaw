"""Exercise repair and final verification through the production task and tool path."""

import json
from unittest.mock import AsyncMock

import pytest

from harness.contracts import EventType, Limits, RunLane, TaskStatus, Usage
from harness.runtime import context_sizes, messages
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.runtime.models.base import build_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, rendered_ref

SQL = "SELECT period, SUM(units) AS units FROM sales GROUP BY 1 ORDER BY 1"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["schema", "missing_evidence", "internal_keys", "markdown", "still_wrong", "compact"])
async def test_analysis_submission_preflight(tmp_path, case, monkeypatch):
    data = tmp_path / "sales.csv"
    data.write_text("period,units\nNorth quarter,2\nNorth quarter,3\n", encoding="utf-8")
    compact = case == "compact"
    # Pad the transcript without duplicating chart labels. The period used
    # for the numeric reference remains unchanged across all copies.
    query = (f"SELECT period, units, 'copy ' || range AS label, repeat('x', 150) AS note "
             f"FROM ({SQL}) AS q CROSS JOIN range(50) ORDER BY range"
             if compact else SQL)
    limits = Limits(max_model_calls=9, max_total_tokens=29_000 if compact else 90_000)

    def chart(ctx):
        return tool_step(("charts.render", {"query_ref": query_refs(ctx)[-1], "title": "Units sold"}))

    def write(ctx, *, correct=False):
        ref = query_refs(ctx)[-1]
        reference = json.dumps({"label": "north", "query_ref": ref, "column": "units", "row": 0, "period": "North quarter"})
        value = 5 if correct or case in {"schema", "missing_evidence", "internal_keys", "compact"} else 9
        body = f"## Question\nUnits sold?\n## Answer\n{value}<!-- da-ref: {reference} --> units.\n## Evidence\n{ref}"
        artifact = ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body})
        if compact:
            step = tool_step(artifact, ("reports.render", {"title": "Units sold", "sections": [
                {"type": "chart", "chart_ref": rendered_ref(ctx, "chart")},
            ]}))
            tools = [spec for spec in ctx.tool_specs if spec.name == "submit_result"]
            base = context_sizes.measure(ctx.messages[:2], tools).est_tokens
            used = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
            output = ctx.remaining_budget.total_tokens - used - base - 850
            assert 0 < output <= 8192
            return step.model_copy(update={"usage": Usage(input_tokens=used, output_tokens=output)})
        return tool_step(artifact)

    def submit(ctx, *, first=False):
        if compact:
            note, = [m for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
            inventory = note["content"].split("Artifact IDs: ", 1)[1]
            artifacts, evidence = inventory.split(". Current query receipt IDs: ", 1)
            artifacts, evidence = json.loads(artifacts), json.loads(evidence)
            assert set(artifacts) == {"analysis", "chart", "report"}
            assert [spec.name for spec in ctx.tool_specs] == ["submit_result"]
        else:
            artifacts, evidence = {"analysis": written_artifact(ctx)}, query_refs(ctx)
        if first and case == "schema":
            artifacts["table"] = artifacts["analysis"]
        if first and case == "missing_evidence":
            evidence = []
        args = ({"artifact_refs": artifacts, "evidence_refs": evidence} if first and case == "internal_keys"
                else {"artifacts": artifacts, "evidence": evidence})
        return build_step(model="scripted", protocol="scripted", text="", usage=Usage(), calls=[messages.ToolCallPart(
            id="first_submission" if first else "final_submission", name="submit_result",
            args={"summary": "Analysis ready.", **args},
        )])

    def repair(ctx):
        feedback, = [m for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        assert feedback["role"] == "tool" and feedback["tool_call_id"] == "first_submission"
        assert "referenced query cell" in feedback["content"]
        assert "analysis Answer: line 1, column 1" in feedback["content"]
        assert "5<!--" not in feedback["content"]
        return write(ctx, correct=True) if case == "markdown" else submit(ctx)

    def repair_schema(ctx):
        feedback, = [m for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        assert feedback["role"] == "tool" and feedback["tool_call_id"] == "first_submission"
        assert "result_schema" in feedback["content"]
        assert "artifact_refs" not in feedback["content"] and "evidence_refs" not in feedback["content"]
        if case == "internal_keys":
            assert "artifacts.analysis" in feedback["content"] and written_artifact(ctx) in feedback["content"]
        if case == "schema":
            assert "table" in feedback["content"] and "CSV is selected through evidence" in feedback["content"]
        else:
            assert "submit_result.evidence" in feedback["content"]
            assert query_refs(ctx)[-1] in feedback["content"]
        return submit(ctx)

    script = [tool_step(("data.connect", {"path": str(data), "name": "sales"})),
              tool_step(("data.query", {"sql": query}))]
    if compact:
        script.append(chart)
    script.extend([write, lambda ctx: submit(ctx, first=True)])
    if case in {"schema", "missing_evidence", "internal_keys"}:
        script.append(repair_schema)
    elif not compact:
        script.append(repair)
        if case == "markdown":
            script.append(submit)
    model = ScriptedModelAdapter(script, max_output_tokens=8192)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    numbers = AsyncMock(wraps=system.verifier._checkers["report_numbers"])
    monkeypatch.setitem(system.verifier._checkers, "report_numbers", numbers)
    async with system.lifespan(), api_client(system) as api:
        created = await api.post("/tasks", headers={"Idempotency-Key": "submission-preflight"}, json={
            "goal": "Use the input table to report units sold in the North quarter.", "capability_ref": "data_analysis@5",
            "input_refs": [f"file:{data}"], "prefer_background": True, "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis", "chart", "report"] if compact else ["analysis"], "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
            ]},
        })
        assert created.status_code == 202, created.text
        task_id = created.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)

    assert task.limits == limits and task.usage.total_tokens <= limits.max_total_tokens
    assert task.usage.model_calls == len(script), task.error
    terminal, = await repos.verifications.list_for_task(task_id)
    expected = TaskStatus.FAILED if case == "still_wrong" else TaskStatus.SUCCEEDED
    assert task.status is expected, task.error
    assert {check.id: check.status for check in terminal.checks}["report_numbers"] == (
        "failed" if case == "still_wrong" else "passed"
    )
    # A corrected submission must be rechecked, a valid one must not be read a second time.
    assert numbers.await_count == (1 if compact else 2)
    events = await repos.events.list(ACTOR.scope_id, task_id=task_id)
    assert sum(event.type is EventType.VERIFICATION_RECORDED for event in events) == 1
