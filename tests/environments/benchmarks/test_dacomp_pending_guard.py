"""An incomplete edit must never displace an unsaved report."""
import json
import re
from types import SimpleNamespace

import pytest

from harness.contracts import Limits
from harness.runtime.analysis_cells import CellBindingError, PendingReport, prepare_analysis
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
async def test_incomplete_replacement_never_becomes_a_draft():
    task = SimpleNamespace(id="t")
    pending = PendingReport("t", "current", "## Answer\nBody", {1: "cell_preview"})
    for invalid, code in [
        ("1|{{cell:q111111111111:0:2}}", "repair_incomplete"),
        ("## Answer\n## Evidence\nref", "repair_incomplete"),
        ("~~~\n## Answer\nplaceholder\n~~~", "repair_incomplete"),
        ("{{repair:old}}\n1|{{cell:q111111111111:0:2}}", "repair_base"),
        ("{{repair:current}}\n2|{{cell:q111111111111:0:2}}", "repair_position"),
    ]:
        stats = {}
        with pytest.raises(CellBindingError) as rejected:
            await prepare_analysis(invalid, task, None, None, None, None, stats, pending=pending)
        assert rejected.value.code == code and stats["cells_bound"] == 0
    valid = "## Question\nWhat is known?\n## Answer\nScope remains unresolved.\n## Evidence\nMissing."
    assert await prepare_analysis(valid, task, None, None, None, None, {}, pending=pending) == valid


@pytest.mark.asyncio
async def test_worker_five_cell_fragment_then_versioned_patch_preserves_all_49(tmp_path):
    paths, refs, headers, edits = [], [], [], []
    failed = [42, 43, 46, 47, 49]

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def initial(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        refs.append(ref)
        cell = "{{cell:" + ref + ":0:2}}"
        lines = ["Orders on 2026-01-01: " + (cell.replace(":0:", ":9:") if i in failed else cell)
                 for i in range(1, 50)]
        edits.extend(str(i) + "|" + cell for i in failed)
        return write("## Question\nOrders?\n## Answer\nKeep this text.\n" + "\n".join(lines) + "\n## Evidence\n" + ref)

    def edit(ctx):
        assert "wrote artifact 'analysis'" not in ctx.model_dump_json()
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        assert [item["index"] for item in packet["bad_cells"]] == failed
        if not headers:
            headers.append(header)
            return write("\n".join(edits))
        assert header == headers[0]
        rejected, = model.calls[-2]["analysis_writes"]
        assert not rejected["saved"] and rejected["rejected"] == "repair_incomplete"
        assert rejected["cells_requested"] == 5 and rejected["cells_bound"] == 0
        return write("\n".join([header, *edits]))

    def submit(ctx):
        report, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        return result_step("Ready.", {"analysis": report}, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": "SELECT period, orders FROM sales ORDER BY period"})),
             initial, edit, edit, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report orders on January first.",
                            [("sales.csv", b"period,orders\n2026-01-01,83\n")], paths,
                            limits=Limits(max_model_calls=len(steps), max_tool_calls=7, max_total_tokens=240_000))
    assert result["verified"], result["task"]["error"]
    assert result["answer"] == "Keep this text.\n" + "\n".join(["Orders on 2026-01-01: 83"] * 49)
    saved, = model.calls[-2]["analysis_writes"]
    assert saved["saved"] and saved["cells_bound"] == 49 and saved["repair_tokens"] == 5
