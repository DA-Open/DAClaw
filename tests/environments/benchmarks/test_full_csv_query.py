import asyncio
from dataclasses import replace
import re

import duckdb
import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import run_case
from harness.runtime.models import result_step, tool_step
from harness.tools.connectors.data import FullCsvLimit, MAX_FULL_CSV_ROWS, run_readonly


@pytest.mark.parametrize("oversized", [False, True])
def test_complete_csv_crosses_preview_row_cap_in_real_worker(tmp_path, monkeypatch, oversized):
    source = tmp_path / "ledger.csv"
    source.write_bytes(("row_id\n" + "".join(f"{i}\n" for i in range(10_005))).encode("utf-8"))
    question = 'Export the complete CSV.\nCSV output schema: {"columns":["row_id"]}'
    case = replace(normalize("dacomp-da", {"task_id": "complete-export", "question": question,
                                          "files": [source.name]}, tmp_path), export_csv=True)

    def write(ctx):
        visible = "\n".join(message.get("content", "") for message in ctx.messages)
        assert source.name in visible and out.name not in visible
        texts = demo.tool_text(ctx)
        if oversized:
            assert "limits_exceeded" in texts and "50,000-row limit" in texts
            return result_step("The complete export exceeds the allowed row count.")
        assert "10,005 rows; showing 2" in texts and "(capped)" not in texts
        ref = re.findall(r"^query_ref: (\S+)", texts, re.M)[-1]
        text = f"## Question\nCan the table be exported?\n## Answer\nThe complete table is attached.\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": text}))

    def submit(ctx):
        texts = demo.tool_text(ctx)
        query = re.findall(r"^query_ref: (\S+)", texts, re.M)[-1]
        analysis = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", texts)[-1]
        return result_step("Export ready.", {"analysis": analysis}, [query])

    def script(case, path):
        sql = ("SELECT row_id FROM ledger CROSS JOIN range(5) ORDER BY row_id" if oversized
               else "SELECT row_id FROM ledger ORDER BY row_id")
        return [tool_step(("data.connect", {"path": path, "name": "ledger"})),
                tool_step(("data.query", {"sql": sql, "full_csv": True, "limit": 2})), write, submit]

    monkeypatch.setattr(demo, "analysis_steps", script)
    out = tmp_path / "private-run-marker"
    result = asyncio.run(run_case(case, out, max_calls=3 if oversized else 8, retries=0, url=None, model_name="scripted"))
    if oversized:
        assert result["status"] == "failed" and not (out / "output.csv").exists()
        assert any(step.get("tool") == "data.query" and step.get("status") == "failed" for step in result["tasks"][-1]["steps"])
        return
    assert result["status"] == "delivered", (result.get("runner_error"), result.get("tasks"))
    assert result["receipt"]["export"]["rows"] == 10_005
    assert (out / "output.csv").read_bytes() == source.read_bytes()


def test_full_csv_refuses_overflow_and_default_query_keeps_its_row_cap():
    with duckdb.connect() as con:
        default = run_readonly(con, "SELECT range FROM range(10005)")
        assert default.capped and len(default.rows) == 10_000 and default.csv is None
        with pytest.raises(FullCsvLimit, match="row limit"):
            run_readonly(con, f"SELECT range FROM range({MAX_FULL_CSV_ROWS + 1})", full_csv=True)
        with pytest.raises(FullCsvLimit, match="byte limit"):
            run_readonly(con, "SELECT repeat('é', 3000) FROM range(1024)", full_csv=True)
