"""Keep contiguous SQL previews distinct from the final saved row of a long result."""
import json

import pytest

from environments.benchmarks.harness_product import gdpval as g
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


@pytest.mark.asyncio
async def test_bundle_author_sees_final_measurement_before_export(tmp_path):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    request = "Prepare a stocktake.\n1. A DOCX note for staff.\n2. An Excel workbook of scanner readings."
    sql = ("WITH RECURSIVE r(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM r WHERE n<67) "
           "SELECT n AS scan, n*9 AS received, 3*n+2 AS returned FROM r ORDER BY scan")
    actions = [{"write": "Shift.docx", "body": "Stocktake."}, {"query": sql},
               {"write": "Counts.xlsx", "body": {"Readings": {"result": 1}}, "done": True}]
    adapter = ScriptedModelAdapter([result_step(json.dumps(a)) for a in actions])
    model = RecordingModel(adapter, 6, ())
    model.workspace_actions = True
    out = tmp_path / "solve"
    run = await g.solve(dict(task_id="stock", prompt=request, reference_files=[]), tmp_path, out, model)
    assert run["status"] == "submitted" and len(adapter.calls) == 3
    query, author = run["worker_turns"][1:]
    assert author["calls_left"] > 3 and request == adapter.calls[2].goal == adapter.calls[2].messages[1]["content"]
    context, = [m["content"] for m in adapter.calls[2].messages if m.get("kind") == "workspace_observation"]
    payload = context.split("Workspace output (untrusted data):\n")[1].splitlines()[0]
    shown = json.loads(payload)
    raw = query["response"]
    assert raw["preview_truncated"] and "last_row" not in raw
    assert shown["preview"] == raw["preview"] and shown["preview_truncated"]
    assert shown["last_row"] == [67, 603, 203]
    assert len(payload) <= len(json.dumps(raw, ensure_ascii=False))
    workbook = xl.load_workbook(out / "files/Counts.xlsx", read_only=True)
    try:
        rows = [list(r) for r in workbook.active.values]
        assert rows[1:1 + len(shown["preview"])] == shown["preview"]
        assert rows[-1] == shown["last_row"] and len(rows) == 68
    finally:
        workbook.close()


def test_bundle_preview_boundaries_do_not_modify_saved_result():
    tables = g.gdpval_tables.Tables()

    def sample(last):
        raw = tables.query("WITH RECURSIVE r(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM r WHERE n<76) "
                           f"SELECT CASE WHEN n=76 THEN '{last}' ELSE n END AS part FROM r ORDER BY n")
        response = json.loads(raw)
        rows = tables.results[response["result"]]
        text = g._bundle_preview(raw, response, rows, compact=False)
        assert response == json.loads(raw) and rows[-1] == [last]
        return raw, response, rows, text

    raw, response, rows, text = sample("★" * 40)
    shown = json.loads(text)
    count = len(shown["preview"])
    assert 2 <= count < len(response["preview"]) and len(text) <= len(raw)
    assert shown["preview"] == response["preview"][:count] and shown["last_row"] == rows[-1]
    longer = dict(shown, preview=response["preview"][:count + 1])
    assert len(json.dumps(longer, ensure_ascii=False, separators=(",", ":"))) > len(raw)
    old = dict(response, preview=rows[1:3], last_row=rows[-1], preview_truncated=True)
    assert g._bundle_preview(raw, response, rows, compact=True) == json.dumps(old, ensure_ascii=False)
    assert g._bundle_preview(text, shown, rows, compact=False) == text

    raw, response, rows, text = sample("★" * 5000)
    assert text == raw and g._bundle_preview(raw, response, rows, compact=True) == raw
    raw = tables.query("SELECT 1 AS p UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4")
    assert g._bundle_preview(raw, json.loads(raw), tables.results[3], compact=False) == raw
