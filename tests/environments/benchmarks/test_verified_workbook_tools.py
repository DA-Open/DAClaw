"""Workbook tools must reach the Worker and produce a real, bounded XLSX."""
from hashlib import sha256
from io import BytesIO
import json

from openpyxl import Workbook, load_workbook
import pytest

from harness.runtime.models import ScriptedModelAdapter, tool_step, result_step
from environments.benchmarks.harness_product.product import RecordingModel
from environments.benchmarks.harness_product.sheet_verified_sample import workbook_turns, workbook_command


@pytest.mark.asyncio
async def test_worker_edits_after_observing_real_workbook(tmp_path):
    visible = tmp_path / "public"
    visible.mkdir()
    buf = BytesIO()
    book = Workbook()
    book.active["B2"] = "observed-input"
    book.save(buf)
    data = buf.getvalue()
    (visible / "input.xlsx").write_bytes(data)
    (visible / "task.json").write_text(json.dumps({"instruction": "Update the workbook.",
                                                 "sha256": sha256(data).hexdigest(), "hidden": "DO-NOT-RELAY"}))
    script = ScriptedModelAdapter([
        tool_step(("workbook_find", {"sheet": "Sheet", "range": "A1:D5", "text": "observed"})),
        tool_step(("workbook_read", {"sheet": "Sheet", "range": "B2:B2"})),
        tool_step(("workbook_edit", {"edits": [{"sheet": "Sheet", "cell": "C2", "formula": "=LEN(B2)"}]})),
    ])
    out = tmp_path / "out"
    await workbook_turns(RecordingModel(script, 3, ("DO-NOT-RELAY",)), visible, "Template/01_03", out, 3)
    receipt = json.loads((out / "run.json").read_bytes())
    assert receipt["actions"] == ["find", "read", "edit"] and receipt["calls"] == 3
    assert all(t["verified"] for t in receipt["worker_turns"])
    assert all(t["tools"] == ["workbook_read", "workbook_find", "workbook_edit"] for t in receipt["requests"])
    assert "observed-input" in script.calls[2].model_dump_json()
    assert load_workbook(out / "submission.xlsx").active["C2"].value == "=LEN(B2)"
    assert data == (visible / "input.xlsx").read_bytes()


def test_no_forged_or_parallel_action():
    assert not workbook_command(tool_step(("workbook_read", {"action": "edit"})))
    assert not workbook_command(tool_step(("workbook_read", {}), ("workbook_edit", {})))
    assert not workbook_command(tool_step(("unlisted", {})))
    assert not workbook_command(result_step("I cannot access the file"))
