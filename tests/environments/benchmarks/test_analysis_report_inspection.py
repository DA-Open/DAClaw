"""Current-data report revisions share an inspection budget across reads and SQL."""
import json
import re

import pytest

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["same", "different", "batch", "last_slot", "ready"])
async def test_inventory_report_preserves_scope_and_delivery_slots(tmp_path, mode):
    files, refs = [], []
    missing = mode in {"same", "different"}
    february = 31 if mode == "different" else 17
    data = f"observed,units\n2026-01-01,17\n2026-02-01,{february}\n".encode()
    sql = "SELECT observed AS period, units FROM stock WHERE observed = '2026-01-01'"

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 1
        if missing:
            line = f"2026-02-01: {february} units."
        else:
            value = "{{cell:" + refs[0] + ":0:2}}" if mode == "ready" else "99"
            line = "2026-01-01: " + value + " units."
        return write("## Question\nStock?\n## Answer\n" + line + "\nKeep this qualification.\n## Evidence\n" + refs[0])

    def inspect(ctx):
        if missing:
            assert "call data.query alone once" in ctx.model_dump_json()
            return tool_step(("data.query", {"sql": sql.replace("2026-01", "2026-02")}))
        assert "call data.query alone once" not in ctx.model_dump_json()
        return tool_step(*[("artifacts.read", {"artifact_id": refs[0]}) for _ in range(3)])

    def repair(ctx):
        text = ctx.model_dump_json()
        assert "call data.query alone once" not in text
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", text)
        if missing:
            packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
            fresh, = [q for q in packet["queries"] if q["ref"] != refs[0]]
            assert "2026-02-01" in fresh["preview"][0]
            refs.append(fresh["ref"])
        date = "2026-02-01" if missing else "2026-01-01"
        return write(header + "\n1|" + date + ": {{cell:" + refs[-1] + ":0:2}} units.")

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            artifacts = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            artifacts = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Inventory checked.", artifacts, refs[-1:])

    steps = [lambda _: tool_step(("data.connect", {"path": files[0]["path"], "name": "stock"})),
             tool_step(("data.query", {"sql": sql})), draft]
    if mode != "ready":
        steps.append(inspect)
        if mode == "batch":
            steps.append(inspect)
        steps.append(repair)
    steps.append(submit)
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), (),
                           focus_report_edits=True)
    model.reserve_long_drafts()
    limits = Limits(max_model_calls=9, max_tool_calls=4 if mode == "last_slot" else 9, max_total_tokens=120000)
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report the observed inventory.",
                            [("inventory.csv", data)], files, limits=limits)
    assert result["verified"], result["task"]["error"]
    assert "Keep this qualification." in result["answer"]
    actions = [s["tool"] for s in result["tool_results"]]
    assert actions.count("data.query") == 1 + int(missing)
    assert actions.count("artifacts.read") == int(mode == "batch")
    assert actions.count("artifacts.write") == (1 if mode == "ready" else 2)
    assert len(model.calls) == len(steps)
    if missing:
        assert "2026-02-01" in result["answer"] and str(february) in result["answer"]
        assert model.calls[2]["analysis_writes"][0]["review"] == "no_same_period_cell"
