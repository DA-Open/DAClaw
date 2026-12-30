"""A saved draft with open checker feedback still needs an edit before a valid submission."""
import json
import re

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits, Usage
from harness.runtime import context_sizes
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["correct", "repeat", "short_tokens", "one_call"])
async def test_saved_report_after_unlinked_text(tmp_path, mode):
    paths, refs, drafts = [], [], []
    limits = Limits(max_model_calls=5 if mode == "one_call" else 7, max_tool_calls=6,
                    max_total_tokens=240_000, timeout_sec=180)
    balance = 4_000 if mode == "short_tokens" else 32_355

    def write(body):
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        refs.append(ref)
        first = "{{cell:" + ref + ":0:2}}"
        return write(f"## Question\nReturns?\n## Answer\nNorth received {first} and returned 12.\n## Evidence\n{ref}")

    def premature(ctx):
        assert model.calls[-2]["analysis_writes"][0]["review"] == "ambiguous_cell"
        assert model.calls[-1]["line_excerpt"]
        used = ctx.remaining_budget.total_tokens - balance
        assert used > 1000
        return result_step("Here is the answer.").model_copy(update={
            "usage": Usage(model_calls=1, input_tokens=used-1000, output_tokens=1000)})

    def edit(ctx):
        assert ctx.remaining_budget.total_tokens == balance
        assert model.calls[-1]["analysis_preflight"] and model.calls[-1]["line_excerpt"]
        assert "old notes " * 100 not in ctx.model_dump_json()
        if mode == "repeat":
            return result_step("Here is the answer again.")
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        header, = re.findall(r"\{\{revise:(art_[a-f0-9]{32})\}\}", ctx.model_dump_json())
        drafts.append(header)
        line, = packet["lines"]
        source, = packet["queries"]
        assert source["ref"] == refs[0] and "returned" in str(source["columns"])
        col, = line["uncited_columns"]
        assert line["text"][col-1:].startswith("12")
        return write("{{revise:" + header + "}}\n1:" + str(col) + "|{{cell:" + refs[0] + ":0:3}}")

    def submit(ctx):
        assert [s.name for s in ctx.tool_specs] == ["submit_result"]
        note, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        saved = json.JSONDecoder().raw_decode(note.split("Artifact IDs: ", 1)[1])[0]
        assert saved["analysis"] != drafts[0]
        return result_step("Report ready.", saved, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "stock"}),
                                 text="old notes " * 11_000),
             tool_step(("data.query", {"sql": "SELECT period, received, returned FROM stock ORDER BY period"})),
             draft, premature, edit, submit]
    script = ScriptedModelAdapter(steps, max_output_tokens=8192)
    model = RecordingModel(script, limits.max_model_calls, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    report = await _project(root.resolve(), model, "Report the received and returned items at North.",
                            [("stock.csv", b"period,received,returned\nNorth,24,12\nSouth,12,9\n")], paths, limits=limits)
    task = report["task"]
    print(mode, task["usage"], task["error"], task["verification"])
    assert len(model.calls) == {"correct": 6, "repeat": 5}.get(mode, 4)
    assert report["verified"] == (mode == "correct")
    if mode == "correct":
        sizes = [context_sizes.measure(c.messages, c.tool_specs).est_tokens for c in script.calls[-2:]]
        print("edit/submit inputs", sizes, "output limits", script.max_tokens_seen[-2:])
        assert script.max_tokens_seen[-2] >= 1536 and script.max_tokens_seen[-1] >= 1024
        assert sum(sizes) + script.max_tokens_seen[-2] + 1024 <= balance
        assert task["usage"]["total_tokens"] <= limits.max_total_tokens and task["usage"]["tool_calls"] == 4
        assert "North received 24 and returned 12." in report["answer"]
        assert all(c["status"] == "passed" for c in task["verification"][-1]["checks"])
    else:
        assert task["error"]["code"] == "verification_failed" and not report["answer"]
