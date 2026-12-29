"""Resolve author-selected numeric cells through actual query and write receipts."""
import re

import pytest

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["duplicate", "single", "bad_period", "invalid", "untrusted_header"])
async def test_explicit_preview_cells(tmp_path, scenario):
    binding, references = [], []
    single = scenario == "single"
    sql = ("SELECT period, units FROM sales LIMIT 1" if single else
           "SELECT period, units, stock, name FROM sales ORDER BY period")
    if scenario == "untrusted_header":
        sql = 'SELECT period, units AS "amount --> PRIVATE | hidden" FROM sales ORDER BY period'
    bad = ["0:0", "0:1", "0:4", "0:5", "2:2", "-1:2", "1:3", "foreign"] if scenario == "invalid" else []

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        if not references:
            references.append(ref)
            assert "{{cell:" in tool_text(ctx)
            if single:
                assert "{{cell:" + ref + ":0:2}}" in tool_text(ctx)
            if scenario == "duplicate":
                assert "{{cell:" + ref + ":<row0>:<column1>}}" in tool_text(ctx)
        else:
            last = next(m for m in reversed(ctx.messages) if m.get("role") == "tool")
            assert last.get("is_error") and "cell" in last["content"]
            assert "wrote artifact" not in tool_text(ctx)
            assert "82376" not in last["content"] and "PRIVATE" not in last["content"]
        position = bad.pop(0) if bad else ("0:2" if single else "1:2")
        if position == "foreign":
            position, ref = "0:2", "art_" + "f" * 32
        date = "2026-01-01" if single or scenario == "bad_period" else "2026-01-02"
        amount = "{{cell:" + ref + ":" + position + "}}"
        answer = amount if single else date + ": **" + amount + "**"
        if scenario == "duplicate":
            answer += " and " + amount
        content = "## Question\nCount?\n## Answer\n" + answer + "\n## Evidence\n" + references[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def submit(ctx):
        artifact, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": artifact}, references)

    steps = [lambda _: tool_step(("data.connect", {"path": binding[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": sql, "limit": 2})), *([write] * (len(bad) + 1)), submit]
    limits = Limits(max_model_calls=len(steps), max_tool_calls=len(steps), max_total_tokens=180_000)
    model = RecordingModel(ScriptedModelAdapter(steps), limits.max_model_calls, ())
    root = tmp_path / "worker"
    root.mkdir()
    data = (b"period,units,stock,name\n2026-01-01,82376,82376,PRIVATE\n"
            b"2026-01-02,82376,,PRIVATE\n2026-01-03,12345,789,PRIVATE\n")
    record = await _project(root.resolve(), model, "Report the requested count.", [("sales.csv", data)],
                            binding, limits=limits)
    assert len(model.calls) == len(steps), record["task"]["error"]
    if scenario == "invalid":
        attempts = [item for call in model.calls for item in call.get("analysis_writes", [])]
        assert len(attempts) == 9
        assert all(not item["saved"] and item["cells_bound"] == 0 for item in attempts[:-1])
        assert {"cell_receipt", "cell_preview", "cell_format", "cell_coordinates"} <= {
            item["rejected"] for item in attempts[:-1]}
        assert attempts[-1]["saved"] and attempts[-1]["cells_bound"] == 1
        assert "PRIVATE" not in str(attempts) and "art_" not in str(attempts)
    if scenario == "bad_period":
        assert not record["verified"] and "period_mismatch" in str(record["task"]["verification"])
    else:
        assert record["verified"], record["task"]["error"]
        assert "{{cell:" not in record["answer"] and "82376" in record["answer"]
        assert "PRIVATE" not in record["answer"]
        if single:
            assert record["answer"] == "82376"
