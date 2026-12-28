"""Submission keeps the complete checked report and uses its explicit citations."""
import re

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["first", "repair", "wrong_id"])
async def test_warehouse_handoff(tmp_path, mode):
    paths, refs, saved = [], [], []
    goal = "Report inbound and outbound parcels at North and note any missing information."
    caveat = "Parcel weights were not recorded."
    limits = Limits(max_model_calls=6 if mode == "repair" else 5, max_tool_calls=14, max_total_tokens=240_000)

    def write(body):
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 3
        inbound = "{{cell:" + refs[1] + ":0:2}}"
        outbound = "{{cell:" + refs[2] + (":0:9}}" if mode == "repair" else ":0:2}}")
        return write("## Question\n" + goal + "\n## Answer\nNorth inbound " + inbound +
                     ".\nNorth outbound " + outbound + ".\n" + caveat + "\n## Evidence\n" + "\n".join(refs[1:]))

    def repair(ctx):
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return write(header + "\nL2|North outbound {{cell:" + refs[2] + ":0:2}}.")

    def submit(ctx):
        assert [t.name for t in ctx.tool_specs] == ["submit_result"]
        receipt = tool_text(ctx)
        selected, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", receipt)
        saved.append(selected)
        assert goal in ctx.model_dump_json() and "@cited" in receipt
        assert all(r in ctx.model_dump_json() for r in refs)
        if mode == "wrong_id" and len(saved) == 1:
            return result_step("Ready.", {"analysis": selected}, ["bad-reference"])
        if mode == "wrong_id":
            assert any(m.get("kind") == "analysis_preflight" for m in ctx.messages)
            assert saved[0] == selected and "Yard0" in receipt
        return result_step("Ready.", {"analysis": selected}, ["@cited"])

    steps = [
        lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "stock"})),
        tool_step(("data.query", {"sql": "SELECT depot AS period, inbound, outbound FROM stock ORDER BY depot"}),
                  ("data.query", {"sql": "SELECT depot AS period, inbound FROM stock WHERE depot = 'North'"}),
                  ("data.query", {"sql": "SELECT depot AS period, outbound FROM stock WHERE depot = 'North'"})),
        draft, *([repair] if mode == "repair" else []), submit, *([submit] if mode == "wrong_id" else []),
    ]
    adapter = ScriptedModelAdapter(steps, max_output_tokens=8192)
    model = RecordingModel(adapter, limits.max_model_calls, (), focus_report_edits=True)
    model.reserve_long_drafts()
    data = "depot,inbound,outbound\nNorth,24,13\n" + "".join(f"Yard{k},{k*2},{k}\n" for k in range(120))
    worker = tmp_path / "warehouse"
    worker.mkdir()
    result = await _project(worker.resolve(), model, goal, [("depot.csv", data.encode())], paths, limits=limits)
    task = result["task"]
    submit_at = 4 if mode == "repair" else 3
    handoff = adapter.calls[submit_at]
    receipt = tool_text(handoff)
    assert result["verified"] and task["result_ref"] == saved[-1]
    assert result["answer"] == "North inbound 24.\nNorth outbound 13.\n" + caveat
    checks = {c["id"]: c for c in task["verification"][-1]["checks"]}
    assert checks["query_evidence"]["evidence_refs"] == refs[1:]
    assert checks["report_numbers"]["evidence_refs"] == refs[1:]
    assert "Yard0" not in receipt
    assert goal in receipt and caveat in receipt and "## Evidence" in receipt
    assert "North inbound 24" in receipt and "North outbound 13" in receipt
    assert receipt.count("<!-- da-ref:") == 2
