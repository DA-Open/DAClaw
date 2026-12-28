"""Stress the serialized correction view rather than a nominal output ceiling."""
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime import context_sizes
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("balance", [23_664, 6_000])
async def test_correction_and_separate_submission(tmp_path, balance):
    paths, refs = [], []
    limits = Limits(max_model_calls=6, max_tool_calls=10, max_total_tokens=240_000, timeout_sec=600)

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 2
        body = ("## Question\nOrders?\n## Answer\n" + "Scope retained. " * 520 +
                "\nOrders on 2026-01-01: 83 and returns 25."
                "\n## Evidence\n" + " ".join(refs))
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        return step.model_copy(update={"usage": Usage(model_calls=1, output_tokens=5402,
                                 input_tokens=ctx.remaining_budget.total_tokens - 5402 - balance)})

    def correct(ctx):
        assert balance == ctx.remaining_budget.total_tokens == 23_664
        measured = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        cap = model.calls[-1]["max_output_tokens"]
        assert cap >= 5402 and measured + cap + 1024 <= balance
        assert "Scope retained." not in ctx.model_dump_json()
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", ctx.model_dump_json())
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        assert {s["ref"] for s in packet["queries"]} == set(refs)
        line, = packet["lines"]
        body = header + "\n" + "\n".join(
            f"{line['line']}:{pos}|" + "{{cell:" + ref + ":0:2}}"
            for pos, ref in zip(line["uncited_columns"], refs, strict=True))
        print(f"balance={balance} serialized_input={measured} cap={cap} reserved={balance-measured-cap}")
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=measured, output_tokens=5402)})

    def submit(ctx):
        saved, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        artifacts = json.JSONDecoder().raw_decode(saved.split("Artifact IDs: ", 1)[1])[0]
        return result_step("Report ready.", artifacts, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": "SELECT period, orders FROM sales"}),
                       ("data.query", {"sql": "SELECT period, returns FROM sales"}), text="history " * 8500),
             draft, correct, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Analyze the count of orders and returns.",
                            [("sales.csv", b"period,orders,returns\n2026-01-01,83,25\n")], paths, limits=limits)
    if balance == 23_664:
        assert result["verified"], result["task"]["error"]
        assert result["answer"].count("Scope retained.") == 520
        assert model.calls[-2]["analysis_writes"][0]["point_citations"] == 2
    else:
        assert not result["verified"] and len(model.calls) == 3
        assert "budget_exhausted" in str(result["task"]["error"]).lower()
