"""A checked rewrite needs a tool slot and enough room to replay the original query evidence."""
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime import context_sizes, messages
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["batch", "replay", "truncated_revision"])
async def test_reserve_checked_rewrite_before_first_submission(tmp_path, scenario):
    long = scenario != "batch"
    recover = scenario == "truncated_revision"
    bound, evidence = [], []
    limits = Limits(max_model_calls=10, max_tool_calls=6, timeout_sec=600,
                    max_total_tokens=66_000 if long else 140_000)

    def connect(ctx):
        step = tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"}), text="old " * 2700)
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=5000, output_tokens=3800)})

    def query(condition):
        return ("data.query", {"sql": f"SELECT period, units FROM sales WHERE {condition}"})

    def gather(ctx):
        step = tool_step(query("units > 8"), query("units = 8"))
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=9100, output_tokens=1100)})

    def write(ctx, repair=False):
        if repair:
            if not any(m.get("kind") == "analysis_draft_feedback" for m in ctx.messages):
                return submit(ctx)
            assert any(m.get("kind") == "analysis_draft_feedback" and "no_same_period_cell" in m["content"]
                       for m in ctx.messages)
            if recover:
                assert any(m.get("kind") == "analysis_draft_compression" for m in ctx.messages)
                assert "old " * 200 not in ctx.model_dump_json()
                assert "2026-02-01: 8" in ctx.model_dump_json() and "shorter" in ctx.model_dump_json()
            else:
                assert "old " * 200 in ctx.model_dump_json()
        refs = QUERY_REF.findall(tool_text(ctx))
        ref = refs[1]
        marker = json.dumps(dict(query_ref=ref, row=0, column="units", label="units", period="2026-01-01"))
        evidence[:] = [ref]
        answer = "2026-01-01: 8<!-- da-ref: " + marker + " -->" if repair else "2026-02-01: 8"
        body = f"## Question\nFirst day?\n## Answer\n{answer}\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        refs = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": refs[-1]}, evidence)

    script = [connect, gather]
    if not long:
        # Three tool slots remain. Let one more query through, but retain both writes.
        script.append(tool_step(query("units >= 8"), query("units <> 8")))
    def exhaust_rewrite(ctx):
        # Leave space for the full history or the long draft plus submission, but not both.
        assert "old " * 200 in ctx.model_dump_json()
        est = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        original = [m for m in ctx.messages if m["role"] in ("user", "system") and m.get("kind") != "budget_reminder"]
        submit = context_sizes.measure(original, [messages.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC]).est_tokens
        # Keep ~8k beyond both input envelopes. At least 1k must go to the submit action.
        usage = Usage(model_calls=1, input_tokens=ctx.remaining_budget.total_tokens - est - submit - 8000 - 8192,
                      output_tokens=8192)
        raise ModelError("actionless", retryable=True, usage=usage)

    script.append(write)
    if recover:
        script.append(exhaust_rewrite)
    script.extend([lambda ctx: write(ctx, repair=True), submit])
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192)
    model = RecordingModel(adapter, limits.max_model_calls, ())
    model.reserve_long_drafts()
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report the count on the first day.",
                            [("sales.csv", b"period,units\n2026-01-01,8\n2026-01-02,9\n")], bound, limits=limits)
    task = result["task"]
    assert result["verified"], task["error"]
    assert [step["tool"] for step in result["tool_results"]] == (
        ["data.connect"] + ["data.query"] * (2 if long else 3) + ["artifacts.write"] * 2)
    assert len(model.calls) == len(script)
    assert model.calls[-3 - int(recover)]["draft_compressed"] is long
    assert adapter.max_tokens_seen[-3 - int(recover)] == 8192
    if recover:
        assert adapter.max_tokens_seen[-3:-1] == [8192, 8192]
    assert model.calls[-2]["draft_feedback"]
    assert any("da-ref" in m.get("content", "") for m in adapter.calls[-3 - int(recover)].messages
               if m.get("kind") in {"budget_reminder", "analysis_draft_compression"})
    assert task["usage"]["total_tokens"] <= limits.max_total_tokens
