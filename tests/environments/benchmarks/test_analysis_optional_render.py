"""Under token pressure the analysis draft must survive optional rendering attempts."""
import json
import re

import pytest

from harness.contracts import Limits, RunLane, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.gateway import ToolGateway

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF
from environments.benchmarks.harness_product.product import RecordingModel
from environments.benchmarks.harness_product.session import SCOPE, product_session


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens,required,blocked", [
    pytest.param(31_000, None, True, id="tight-optional"),
    pytest.param(240_000, None, False, id="ample-optional"),
    pytest.param(31_000, "chart", False, id="tight-required-chart"),
    pytest.param(31_000, "report", False, id="tight-required-report"),
])
async def test_render_before_same_batch_write(tmp_path, monkeypatch, tokens, required, blocked):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=tokens, timeout_sec=600)
    invoked = []
    invoke = ToolGateway.invoke

    async def trace(self, execution, call):
        invoked.append(call.tool)
        return await invoke(self, execution, call)

    monkeypatch.setattr(ToolGateway, "invoke", trace)
    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    path = runtime / "sales.csv"
    sql = "SELECT period, sum(units) AS units FROM sales GROUP BY period ORDER BY period"
    kinds = [required] if required else ["chart", "report"]
    citations = []
    checks = ["analysis_time_evidence", "chart_provenance", "report_numbers"]

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        citations.append(ref)
        marker = json.dumps(dict(query_ref=ref, column="units", row=0, period="North", label="units"))
        text = f"## Question\nNorth units?\n## Answer\n8<!-- da-ref: {marker} -->\n## Evidence\n{ref}"
        renders = {
            "chart": ("charts.render", {"query_ref": ref, "title": "Units by period"}),
            "report": ("reports.render", {"title": "Sales", "sections": [{"type": "table", "query_ref": ref}]}),
        }
        draft = ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": text})
        return tool_step(*(renders[kind] for kind in kinds), draft)

    def submit(ctx):
        notes = [m for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            ids = notes[0]["content"].split("Artifact IDs: ", 1)[1].split(". Current query receipt IDs:", 1)[0]
            artifacts = json.loads(ids)
        else:
            text = tool_text(ctx)
            artifact, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", text)
            artifacts = {"analysis": artifact}
            artifacts.update(re.findall(r"^(chart|report)_ref: (art_[a-f0-9]+)", text, re.M))
        return result_step("Analysis ready.", artifacts, citations)

    script = [
        tool_step(("data.connect", {"path": str(path), "name": "sales"})),
        tool_step(("data.query", {"sql": sql})), write, submit,
    ]
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192)
    model = RecordingModel(adapter, limits.max_model_calls, ())
    model.reserve_long_drafts()
    async with product_session(runtime, model, limits=limits) as (system, api, _):
        path.write_text("period,units\nNorth,3\nNorth,5\nSouth,6\n", encoding="utf-8")
        response = await api.post("/tasks", headers={"Idempotency-Key": "render-budget"}, json={
            "goal": "North units?" + (f" Include a {required}." if required else ""),
            "capability_ref": "data_analysis@5", "prefer_background": True, "input_refs": [f"file:{path}"],
            "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis", *([required] if required else [])],
                           "checks": [{"id": k} for k in checks]},
        })
        assert response.status_code == 202, response.text
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(SCOPE, response.json()["task_id"])

    ctx = adapter.calls[2]
    assert (ctx.remaining_budget.model_calls, ctx.remaining_budget.tool_calls) == (18, 22)
    render_tools = [f"{kind}s.render" for kind in kinds]
    assert set(render_tools) <= {spec.name for spec in ctx.tool_specs}
    assert invoked == ["data.connect", "data.query", *([] if blocked else render_tools), "artifacts.write"]
    assert task.status == TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == len(adapter.calls) == 4
    assert [i for i, call in enumerate(model.calls) if "candidate_summary_sha256" in call] == [3]
    assert "submit_result" in model.calls[-1]["tools"]
    assert task.usage.tool_calls == len(invoked) and task.usage.total_tokens <= tokens
    if blocked:
        assert any(m.get("kind") == "budget_reminder" and "artifacts.write" in m["content"]
                   for m in ctx.messages)
        refusals = [m["name"] for m in adapter.calls[-1].messages if m["role"] == "tool" and m.get("is_error")]
        assert refusals == render_tools
