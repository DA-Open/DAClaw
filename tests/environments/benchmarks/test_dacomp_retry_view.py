"""Check charged, actionless edit retries in a normal Worker without provider requests."""
import json
import re
from types import SimpleNamespace

import pytest

from harness.contracts import Limits, Usage
from harness.runtime import context_sizes
from harness.runtime.runner import _report_edit_view
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def test_missing_evidence_cannot_be_repaired_by_inserting_a_citation():
    ref, saved = ("art_" + k * 32 for k in "ab")
    messages = [
        {"role": "assistant", "tool_calls": [{"name": "data.query", "id": ref, "args": {"sql": "SELECT x FROM t"}}]},
        {"role": "tool", "tool_call_id": ref, "name": "data.query", "content": "query_ref: " + ref},
        {"role": "tool", "kind": "analysis_draft_feedback", "name": "artifacts.write",
         "content": f"status: succeeded\nwrote artifact 'analysis' as {saved} (64 bytes)\n"
                    "Draft check, Answer: line 1, column 8: [uncited_number:no_same_period_cell] "
                    "Also check line 2, column 8 [uncited_number:no_matching_value]."},
    ]
    run = SimpleNamespace(messages=messages, focus_report=True, draft_issue_ref=saved, pending_report=None,
                          draft_lines={1: "Count: 11", 2: "Count: 12"},
                          draft_uncited=True, report_sources={}, report_rows={})
    view = _report_edit_view(run)
    lines = json.loads(view[0]["content"])["lines"]
    assert [(item["action"], item["prefix"]) for item in lines] == [("rewrite", "1|"), ("rewrite", "2|")]
    assert "N:C|" not in view[-1]["content"] and "N|replacement" not in view[-1]["content"]


@pytest.mark.asyncio
async def test_exhausted_edit_retries_retain_actions_and_charge_actual_views(tmp_path):
    paths, refs, observations = [], [], []
    limits = Limits(max_model_calls=9, max_tool_calls=10, max_total_tokens=240_000, timeout_sec=600)

    def draft(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        refs.append(ref)
        body = ("## Question\nOrders?\n## Answer\n" + "Preserve this assessment. " * 250 +
                "\nOrders on 2026-01-01: {{cell:" + ref + ":999:2}}\n## Evidence\n" + ref)
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def correct(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        read, = packet["follow_up"]
        assert read["artifact_id"] == refs[0]
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        size = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        cap = model.calls[-1]["max_output_tokens"]
        assert cap == 8192 and size + cap + 1024 < ctx.remaining_budget.total_tokens
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_compression"]
        if observations:
            assert read.get("omitted_chars", 0) > 0
            assert "PRIVATE_FAILED_REPLY" not in ctx.model_dump_json()
            assert ("last reply hit" if len(observations) == 1 else "Repeated truncation") in notes[-1]
            assert size < observations[0][0]
        observations.append((size, ctx.remaining_budget.total_tokens, header))
        if len(observations) < 3:
            raise ModelError("PRIVATE_FAILED_REPLY", retryable=True,
                             usage=Usage(model_calls=1, input_tokens=size, output_tokens=cap))
        return tool_step(("artifacts.write", {"name": "analysis",
                         "content": header + "\n1|{{cell:" + refs[0] + ":0:2}}"}))

    def submit(ctx):
        report, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        return result_step("Ready.", {"analysis": report}, refs)

    sql = "SELECT period,orders FROM sales ORDER BY period /*" + "sample " * 600 + "*/"
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": sql})), draft,
             lambda _: tool_step(("artifacts.read", {"artifact_id": refs[0]})),
             correct, correct, correct, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report orders on January first.",
                            [("sales.csv", b"period,orders\n2026-01-01,83\n")], paths, limits=limits)
    assert result["verified"], result["task"]["error"]
    assert result["answer"].count("Preserve this assessment.") == 250
    assert len(observations) == 3 and len({x[2] for x in observations}) == 1
    for (size, before, _), (_, after, _) in zip(observations, observations[1:]):
        assert before - after == size + 8192
    print("estimated input sizes:", [x[0] for x in observations])
