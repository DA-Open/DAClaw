"""An isolated analysis must still be able to write and submit after token pressure sets in."""
import json
import re

import pytest

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.gateway import ToolGateway

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens,stop,extra_at", [
    pytest.param(31_000, True, "write", id="tight"),
    pytest.param(240_000, False, "write", id="ample"),
    pytest.param(31_000, True, "first", id="first-query-batch"),
    pytest.param(31_000, True, "separate", id="ignored-stop"),
])
async def test_query_after_first_receipt_respects_delivery_budget(tmp_path, monkeypatch, tokens, stop, extra_at):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=tokens, timeout_sec=600)
    binding, citations, queries = [], [], []
    first = "SELECT 'all' AS period, sum(units) AS units FROM sales"
    extra = "SELECT 'all' AS period, max(units) AS peak FROM sales"
    extra_query = ("data.query", {"sql": extra})
    invoke = ToolGateway.invoke

    async def trace(self, execution, call, **kwargs):
        if call.tool == "data.query":
            queries.append(call.args["sql"])
        return await invoke(self, execution, call, **kwargs)

    monkeypatch.setattr(ToolGateway, "invoke", trace)

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        citations.append(ref)
        marker = json.dumps(dict(query_ref=ref, column="units", row=0, period="all", label="units"))
        report = f"## Question\nTotal units?\n## Answer\n8<!-- da-ref: {marker} -->\n## Evidence\n{ref}"
        draft = ("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": report})
        return tool_step(extra_query, draft) if extra_at == "write" else tool_step(draft)

    def submit(ctx):
        receipts = [m for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if receipts:
            ids = receipts[0]["content"].split("Artifact IDs: ", 1)[1].split(". Current query receipt IDs:", 1)[0]
            artifacts = json.loads(ids)
        else:
            artifact, = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tool_text(ctx))
            artifacts = {"analysis": artifact}
        return result_step("Analysis ready.", artifacts, citations)

    batch = [("data.query", {"sql": first})]
    if extra_at == "first":
        batch.append(extra_query)
    script = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "sales"})),
              tool_step(*batch)]
    if extra_at == "separate":
        script.append(tool_step(extra_query))
    script.extend([write, submit])
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192)
    model = RecordingModel(adapter, limits.max_model_calls, ("PRIVATE_LABEL",))
    model.reserve_long_drafts()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    result = await _project(runtime.resolve(), model, "Total units?",
                            [("sales.csv", b"units\n3\n5\n")], binding, limits=limits)
    task = result["task"]
    assert (task["requested_capability"], task["effective_capability"]) == ("data_analysis@5", "data_analysis@4")
    context = adapter.calls[2]
    assert context.remaining_budget.model_calls == 18 and context.remaining_budget.tool_calls == 22
    assert queries == ([first] if stop else [first, extra])
    assert any("Stop querying" in m.get("content", "") for m in context.messages) is stop
    if extra_at == "separate":
        assert any(m.get("kind") == "budget_reminder" and "Stop querying" in m["content"]
                   for m in context.messages)
    if extra_at in ("first", "separate"):
        assert model.calls[-2]["query_refusals_visible"] == 1
        refusal, = [m for m in adapter.calls[-2].messages if m["role"] == "tool"
                    and m.get("name") == "data.query" and m.get("is_error")]
        assert "Stop querying" in refusal["content"] and "artifacts.write" in refusal["content"]
        assert any(m.get("kind") == "budget_reminder" and "last query was refused" in m["content"]
                   for m in adapter.calls[-2].messages)
    assert task["usage"]["tool_calls"] == (3 if stop else 4)
    assert len(task["model_measurements"]) == task["usage"]["model_calls"] == len(script)
    assert all(m["estimated_input_tokens"] > 0 for m in task["model_measurements"])
    assert result["verified"] and result["answer"] == "8", task["error"]
