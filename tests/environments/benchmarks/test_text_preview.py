"""Exercise versioned data.query previews through the ordinary project worker."""
import re

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["rows", "paragraph", "escaped", "prefix", "limited", "citable"])
async def test_warehouse_instructions_keep_scope_and_all_rows(tmp_path, shape):
    paths, refs, visible = [], [], []
    source = (b'bay,rule,zone\nA,"When reconciling dispatch volume, use the total weight in kilograms, '
              b'never parcel count.",east\nB,"Frozen | chilled: record ""cold"" items separately.",west\n')
    sql = {
        "rows": "SELECT * FROM bays ORDER BY bay",
        "paragraph": "SELECT string_agg(rule, E'\\n' ORDER BY bay) AS instructions FROM bays",
        "escaped": "SELECT bay, repeat('|', 1700) AS bins, zone FROM bays ORDER BY bay",
        "prefix": "SELECT bay, repeat('q', 2950) AS bins, zone FROM bays ORDER BY bay",
        "limited": "SELECT * FROM bays ORDER BY bay",
        "citable": "SELECT bay AS period, repeat('q', 3600) AS bins, 7 AS crates, zone FROM bays ORDER BY bay",
    }[shape]

    def write(ctx):
        visible.append(tool_text(ctx))
        refs.extend(QUERY_REF.findall(visible[-1]))
        return tool_step(("artifacts.write", {"name": "analysis", "content":
                          "## Question\nStorage?\n## Answer\nSee bay instructions.\n## Evidence\n" + refs[0]}))

    def submit(ctx):
        report, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": report}, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "bays"})),
             tool_step(("data.query", {"sql": sql, "limit": 1 if shape == "limited" else 10})), write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=4096), 8, (), focus_report_edits=True)
    worker = tmp_path / "worker"
    worker.mkdir()
    result = await _project(worker.resolve(), model, "Look up storage instructions.", [("bays.csv", source)], paths,
                            limits=Limits(max_model_calls=8, max_tool_calls=9, max_total_tokens=140_000))
    assert result["verified"] and len(refs) == 1
    receipt = result["tool_results"][1]["result"]
    text = receipt["summary"]
    assert text in visible[0] and len(text) <= 6000
    if shape in ("rows", "paragraph"):
        assert "total weight in kilograms, never parcel count." in text
        assert 'Frozen \\| chilled: record "cold" items separately.' in text
    elif shape == "limited":
        assert "east" in text and "west" not in text
    else:
        assert "east" in text and "west" in text
        assert "..." in text
        if shape == "citable":
            assert receipt["data"]["citation_rows"] == 2 and "{{cell:" in text
