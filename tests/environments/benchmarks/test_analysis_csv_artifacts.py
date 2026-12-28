"""Resubmit from verified receipts when full history no longer fits."""
import csv
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.data_delivery import verified_query_ref
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_error", [False, True])
async def test_csv_extra_artifact_key_repair_with_compact_receipts(tmp_path, repeat_error):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240_000, timeout_sec=600)
    bound, ids = [], {}
    goal = ('Export shelf counts in ascending order with full_csv=true.\n'
            'CSV output schema: {"columns":["shelf","units"],"nonempty":["units"]}')

    def write(ctx):
        ids["query"], = QUERY_REF.findall(tool_text(ctx))
        text = f"## Question\nShelves?\n## Answer\nCounts are in the CSV.\n## Evidence\n{ids['query']}"
        step = tool_step(("artifacts.write", {"name": "analysis", "content": text}))
        usage = Usage(model_calls=1, input_tokens=ctx.remaining_budget.total_tokens - 52_029 - 20, output_tokens=20)
        return step.model_copy(update={"usage": usage})

    def submit(ctx):
        assert ctx.remaining_budget.total_tokens == 52_029
        ids["analysis"], = set(re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]{32})", tool_text(ctx)))
        step = result_step("Ready.", {"analysis": ids["analysis"], "csv": ids["query"]}, [ids["query"]])
        usage = Usage(model_calls=1, input_tokens=32_397, output_tokens=272)
        return step.model_copy(update={"usage": usage})

    def repair(ctx):
        assert ctx.remaining_budget.total_tokens == 19_360
        note, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        assert all(ref in note for ref in ids.values())
        assert "shelf ledger" not in note
        selected = {"analysis": ids["analysis"]}
        if repeat_error:
            selected["csv"] = ids["query"]
        return result_step("Ready.", selected, [ids["query"]])

    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "stock"})),
              tool_step(("data.query", {"sql": "SELECT shelf, units FROM stock ORDER BY shelf", "full_csv": True}),
                        text="shelf ledger " * 5000),
              write, submit, repair]
    model = RecordingModel(ScriptedModelAdapter(script, max_output_tokens=8192), limits.max_model_calls, ())
    model.reserve_long_drafts()
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root.resolve(), model, goal, [("stock.csv", b"shelf,units\nB,2\nA,4\n")],
                            bound, limits=limits, query_columns=("shelf", "units"))
    task = result["task"]
    assert task["usage"]["model_calls"] == len(script), task["error"]
    assert task["usage"]["total_tokens"] <= limits.max_total_tokens
    assert model.calls[-1]["tools"] == ["submit_result"]
    assert [item["tool"] for item in result["tool_results"]] == ["data.connect", "data.query", "artifacts.write"]
    if repeat_error:
        assert not result["verified"] and not result["answer"]
        failed, = [c for c in task["verification"][-1]["checks"] if c["status"] == "failed"]
        assert (failed["id"], failed["reason"]) == ("result_schema", "artifact_refs")
    else:
        assert result["verified"] and verified_query_ref(task) == ids["query"]
        assert task["result_ref"] == ids["analysis"]
        assert list(csv.reader(result["query_component"]["csv"].splitlines())) == [
            ["shelf", "units"], ["A", "4"], ["B", "2"]]
