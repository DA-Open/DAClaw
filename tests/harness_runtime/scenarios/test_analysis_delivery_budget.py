"""Exercise delivery on the real tool and verification path, with no provider calls."""

import json

import pytest

from harness.contracts import EventType, Limits, RunLane, TaskStatus, Usage
from harness.runtime import context_sizes
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, rendered_ref

SQL = "SELECT period, SUM(units) AS units FROM sales GROUP BY 1 ORDER BY 1"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_kind", ["turns", "tokens"])
async def test_analysis_finishes_within_the_existing_budget(tmp_path, limit_kind):
    path = tmp_path / "sales.csv"
    path.write_text("period,units\nNorth quarter,2\nNorth quarter,3\nSouth quarter,8\n", encoding="utf-8")
    with_html = limit_kind == "turns"
    limits = Limits(max_model_calls=5 if with_html else 10, max_total_tokens=100_000 if with_html else 21_000)
    required = ["analysis", "chart", "report"] if with_html else ["analysis"]

    def write(ctx):
        ref = query_refs(ctx)[-1]
        if with_html and not any("Put its da-ref or da-history comment" in message["content"]
                                 for message in ctx.messages if message.get("kind") == "budget_reminder"):
            return tool_step(("data.query", {"sql": SQL}))
        reference = json.dumps({"label": "north_units", "query_ref": ref, "column": "units",
                                "row": 0, "period": "North quarter"})
        analysis = f"## Question\nHow many units sold?\n## Answer\nNorth quarter sold 5<!-- da-ref: {reference} --> units.\n"
        analysis += f"## Evidence\n{ref}\n```sql\n{SQL}\n```"
        artifact = ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": analysis})
        if with_html:
            return tool_step(artifact, ("charts.render", {"query_ref": ref, "title": "Units by quarter"}))

        # Leave room for a minimal submission but no more delivery tools.
        # Reserving a longer final response may compact the transcript.
        submit_specs = [spec for spec in ctx.tool_specs if spec.name == "submit_result"]
        submit_cost = context_sizes.measure(ctx.messages, submit_specs).est_tokens
        input_tokens = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        output_tokens = ctx.remaining_budget.total_tokens - submit_cost - input_tokens - 950
        assert 0 < output_tokens <= 8192
        return tool_step(artifact).model_copy(update={"usage": Usage(input_tokens=input_tokens, output_tokens=output_tokens)})

    def report(ctx):
        if not any("wrote artifact 'analysis'" in text for text in tool_texts(ctx)):
            return tool_step(("data.query", {"sql": SQL}))
        return tool_step(("reports.render", {"title": "Sales brief", "sections": [
            {"type": "chart", "chart_ref": rendered_ref(ctx, "chart")},
            {"type": "table", "query_ref": query_refs(ctx)[-1]},
        ]}))

    def submit(ctx):
        inventory = [m for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            note, = inventory
            payload = note["content"].split("Artifact IDs: ", 1)[1]
            artifacts_json, refs_json = payload.split(". Current query receipt IDs: ", 1)
            artifacts, refs = json.loads(artifacts_json), json.loads(refs_json)
            assert set(artifacts) == set(required)
            assert refs == query_refs(model.calls[2]) and len(refs) == 1
            return result_step("Analysis is ready.", artifacts, refs)
        artifacts = {}
        if any("wrote artifact 'analysis'" in text for text in tool_texts(ctx)):
            artifacts["analysis"] = written_artifact(ctx)
            if with_html:
                artifacts.update(chart=rendered_ref(ctx, "chart"), report=rendered_ref(ctx, "report"))
        return result_step("Analysis is ready.", artifacts, query_refs(ctx))

    steps = [tool_step(("data.connect", {"path": str(path), "name": "sales"})),
             tool_step(("data.query", {"sql": SQL})), write]
    model = ScriptedModelAdapter([*steps, *([report] if with_html else []), submit], max_output_tokens=8192)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "budgeted-analysis"}, json={
            "goal": "Report the North quarter units sold" + (" with a chart and HTML brief" if with_html else ""),
            "capability_ref": "data_analysis@5",
            "prefer_background": True,
            "input_refs": [f"file:{path}"],
            "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": required, "checks": [
                {"id": "artifact_readable"}, {"id": "query_evidence"}, {"id": "chart_provenance"},
                {"id": "report_numbers"}, {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)

    assert task.status == TaskStatus.SUCCEEDED, task.error
    assert task.limits == limits
    assert task.usage.model_calls == (5 if with_html else 4)
    assert task.usage.tool_calls == (5 if with_html else 3)
    assert task.usage.total_tokens <= limits.max_total_tokens
    assert [spec.name for spec in model.calls[-1].tool_specs] == ["submit_result"]
    assert any("csv_ref (result CSV): art_" in text for text in tool_texts(model.calls[2]))
    checks = (await repos.verifications.list_for_task(task_id))[-1].checks
    assert {c.id: c.status for c in checks}["report_numbers"] == "passed"
    events = await repos.events.list(ACTOR.scope_id, task_id=task_id)
    tiers = [event.payload["tier"] for event in events if event.type == EventType.BUDGET_REMINDER]
    assert "analysis_delivery" in tiers
    assert tiers[-1] == "wrap_up"
