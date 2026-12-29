"""Keep enough output room for submission and check punctuation against real receipts."""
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
@pytest.mark.parametrize("case", ["limited", "emphasis", "wrong_value", "wrong_date", "foreign", "text"])
async def test_final_report_window(tmp_path, case):
    paths, refs = [], []
    limits = Limits(max_model_calls=4, max_tool_calls=4, max_total_tokens=110_000)
    limited = case == "limited"

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        refs.append(ref)
        source = "art_" + "e"*32 if case == "foreign" else ref
        mark = json.dumps(dict(label="units", query_ref=source, row=0, column="units", period="2026-01-02"))
        date = "2026-01-03" if case == "wrong_date" else "2026-01-02"
        value = "36" if case == "wrong_value" else "35"
        prefix = "shop" if case == "text" else f"**{value}**, "
        answer = date + ": " + (value if limited else prefix) + "<!-- da-ref: " + mark + " -->"
        body = f"## Question\nTotal?\n## Answer\n{answer}\n## Evidence\n{ref}"
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        if limited:
            sub = [t for t in ctx.tool_specs if t.name == "submit_result"]
            room = context_sizes.measure(ctx.messages, sub).est_tokens + 2200
            used = ctx.remaining_budget.total_tokens - room
            return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=used-400, output_tokens=400)})
        return step

    def submit(ctx):
        if limited:
            assert [t.name for t in ctx.tool_specs] == ["submit_result"]
            assert "discardable " * 80 not in ctx.model_dump_json()
            assert "Report the total." in ctx.model_dump_json()
            note, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
            artifacts, evidence = note.split("Artifact IDs: ")[1].split(". Current query receipt IDs: ")
            assert json.loads(evidence) == refs
            return result_step("Report ready.", json.loads(artifacts), refs)
        saved, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": saved}, refs)

    steps = [lambda _: tool_step(("data.connect", {"name": "sales", "path": paths[0]["path"]}),
                                 text="discardable " * 2200 if limited else ""),
             tool_step(("data.query", {"sql": "SELECT period, units FROM sales"})), write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 4, ())
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report the total.",
                            [("sales.csv", b"period,units\n2026-01-02,35\n")], paths, limits=limits)
    assert len(model.calls) == 4
    assert result["verified"] == (case in ("limited", "emphasis")), result["task"]["error"]
    if limited:
        assert model.calls[-1]["max_output_tokens"] == 4096
        assert result["task"]["usage"]["total_tokens"] <= limits.max_total_tokens
    elif case == "emphasis":
        assert "**35**," in result["answer"]
        assert model.calls[-2]["analysis_writes"][0]["markers_moved"] == 1
    else:
        assert result["task"]["error"]["code"] == "verification_failed"
        assert not model.calls[-2]["analysis_writes"][0].get("markers_moved")
