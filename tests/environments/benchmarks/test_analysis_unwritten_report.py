"""A rejected table is not a saved report. A single preflight may still fund an edit."""
import json
import re

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["correct", "repeat", "too_late"])
async def test_premature_submission_keeps_attested_edit_window(tmp_path, mode):
    paths, ids = [], []

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def draft(ctx):
        out = tool_text(ctx)
        ids.extend(QUERY_REF.findall(out))
        token, = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", out)
        table = "\n".join([token] * 4)
        return write("## Question\nQueue?\n## Answer\n" + table + "\n## Evidence\n" + ids[0])

    def premature(ctx):
        rejected, = model.calls[-2]["analysis_writes"]
        assert rejected["cells_requested"] == 132 and not rejected["saved"]
        assert "132 of 128" in ctx.model_dump_json()
        return result_step("The report is not saved.")

    def correct(ctx):
        assert any(m.get("kind") == "analysis_preflight" for m in ctx.messages)
        if mode == "repeat":
            return result_step("Still not saved.")
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        assert [row["line"] for row in packet["repair_lines"]] == [1, 2, 3, 4]
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return write(header + "\nL2|Openings rose.\nL3|Replies rose.\nL4|Closures lagged openings.")

    def submit(ctx):
        text = tool_text(ctx)
        if compact := next((m for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"), None):
            saved = json.JSONDecoder().raw_decode(compact["content"].split("Artifact IDs: ", 1)[1])[0]
        else:
            saved = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", text)[-1]}
        return result_step("Queue report ready.", saved, ["@cited"])

    steps = [lambda _: tool_step(("data.connect", {"name": "queue", "path": paths[0]["path"]})),
             tool_step(("data.query", {"sql": "SELECT step AS period, opened, replied, closed FROM queue ORDER BY opened"})),
             draft, premature, correct, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), (), focus_report_edits=True)
    model.reserve_long_drafts()
    csv = "step,opened,replied,closed\n" + "".join(f"step {k-3},{k+8},{k+6},{k+4}\n" for k in range(11))
    limits = Limits(max_model_calls=5 if mode == "too_late" else 6, max_tool_calls=6, max_total_tokens=95_000)
    folder = tmp_path / "queue"
    folder.mkdir()
    report = await _project(folder.resolve(), model, "Report activity by step.", [("queue.csv", csv.encode())],
                            paths, limits=limits)
    assert len(model.calls) == {"correct": 6, "repeat": 5, "too_late": 4}[mode]
    assert report["verified"] == (mode == "correct")
    if mode == "correct":
        assert report["answer"].count("| step ") == 11 and "| step 0 | 11 | 9 | 7 |" in report["answer"]
        assert model.calls[-2]["analysis_writes"][0]["cells_bound"] == 33
    else:
        assert report["task"]["error"]["code"] == "verification_failed"
