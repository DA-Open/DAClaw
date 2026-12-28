"""A saved invalid draft can still be corrected before an independent, verified submission."""
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,csv,correct", [
    (100_000, False, True), (22_000, False, True), (22_000, True, True), (22_000, False, False),
])
async def test_checked_rewrite_before_submission(tmp_path, remaining, csv, correct):
    limits = Limits(max_model_calls=12 if correct else 5, max_tool_calls=12, timeout_sec=600, max_total_tokens=150_000)
    bound, cited = [], []

    def connect(ctx):
        return tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"}), text="old " * 12_000)

    def write(ctx, repair=False):
        ref, = QUERY_REF.findall(tool_text(ctx))
        if repair:
            assert any(m.get("kind") == "analysis_draft_feedback" for m in ctx.messages)
            assert "2026-02-01: 8" in ctx.model_dump_json() and ref == cited[0]
            assert ("old " * 100 in ctx.model_dump_json()) == (remaining == 100_000)
        else:
            cited.append(ref)
        marker = json.dumps(dict(query_ref=ref, row=0, column="units", label="units", period="2026-01-01"))
        answer = "2026-02-01: 8"
        if repair:
            answer = "2026-01-01: 8<!-- da-ref: " + marker + " -->" if correct else "2026-04-01: 8"
        body = f"## Question\nFirst day?\n## Answer\n{answer}\n## Evidence\n{ref}"
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        if repair:
            return step
        # Simulate the remaining balance after a long analysis without spending model calls.
        used = ctx.remaining_budget.total_tokens - remaining
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=used - 1000, output_tokens=1000)})

    def submit(ctx):
        assert "submit_result" in [t.name for t in ctx.tool_specs]
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            artifact = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            refs = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
            artifact = {"analysis": refs[-1]}
        return result_step("Report ready.", artifact, cited)

    query = tool_step(("data.query", {"sql": "SELECT period, units FROM sales ORDER BY period"}))
    model = RecordingModel(ScriptedModelAdapter([connect, query, write, lambda ctx: write(ctx, True), submit],
                                               max_output_tokens=8192), limits.max_model_calls, ("PRIVATE_LABEL",))
    model.reserve_long_drafts()
    goal = "Return the first day count."
    if csv:
        goal += '\nCSV output schema: {"columns":["period","units"]}'
    out = tmp_path / "runtime"
    out.mkdir()
    result = await _project(out.resolve(), model, goal, [("sales.csv", b"period,units\n2026-01-01,8\n")],
                            bound, limits=limits)
    task = result["task"]
    assert result["verified"] == correct, task["error"]
    if not correct:
        assert task["error"]["code"] == "verification_failed" and not result["answer"]
    assert task["usage"]["total_tokens"] <= limits.max_total_tokens
    assert task["usage"]["model_calls"] == 5 and task["usage"]["tool_calls"] == 4
    assert model.calls[3]["max_output_tokens"] == 8192 and model.calls[4]["max_output_tokens"] >= 1024
    assert model.calls[3]["draft_compressed"] == (remaining == 22_000)
    assert not any(c["blocked_fixture_label"] for c in model.calls)
