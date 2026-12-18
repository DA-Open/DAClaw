import asyncio
import csv
from dataclasses import replace
import json
import re

import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import ProductCase, run_case
from harness.runtime.models import result_step, tool_step


NORTH = b"site,status,grams,observed\nOak,open,2000,yes\nOak,open,2000,yes\nAsh,open,0,yes\nLarch,closed,,no\n"
SOUTH = b"site,status,kilos\nOak,uncollected,\nBeech,open,3\n"
SCHEMA = {
    "columns": ["source", "site", "status", "quantity", "observed"],
    "stack": {"source_column": "source", "inputs": [
        {"table": "north", "fields": {"site": "site", "status": "status", "quantity": "grams", "observed": "observed"},
         "scale": {"quantity": "0.001"}},
        {"table": "south", "fields": {"site": "site", "status": "status", "quantity": "kilos", "observed": None}},
    ]},
}
GOAL = "Append the complete reports in kilograms.\nCSV output schema: " + json.dumps(SCHEMA)
STACK = ("SELECT 'north' AS source, site, status, grams * 0.001 AS quantity, observed FROM north "
         "UNION ALL SELECT 'south', site, status, kilos, NULL FROM south")


@pytest.mark.parametrize("variant", ["matched", "distinct", "zero_fill", "wrong_scale"])
def test_r8_stack_checks_row_multiplicity_units_and_missing_values(tmp_path, monkeypatch, variant):
    (tmp_path / "north.csv").write_bytes(NORTH)
    (tmp_path / "south.csv").write_bytes(SOUTH)
    case = replace(normalize("dacomp-da", {"task_id": "append-reports", "question": GOAL,
                                          "files": ["north.csv", "south.csv"]}, tmp_path), export_csv=True)
    sql = {"matched": STACK, "distinct": STACK.replace("UNION ALL", "UNION"),
           "zero_fill": STACK.replace("kilos, NULL", "coalesce(kilos, 0), NULL"),
           "wrong_scale": STACK.replace("0.001", "0.01")}[variant]
    paths = {}
    turn = ProductCase.turn

    async def capture_sources(self, endpoint, sources, retries):
        paths.update({item["name"]: item["path"] for item in sources})
        return await turn(self, endpoint, sources, retries)

    def write(ctx):
        receipts = demo.tool_text(ctx)
        assert ("Declared CSV stack: matched" if variant == "matched" else "Declared CSV stack: mismatch") in receipts
        ref = re.findall(r"^query_ref: (\S+)", receipts, re.M)[-1]
        content = f"## Question\nAppend the reports.\n## Answer\nThe result is attached.\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": content}))

    def submit(ctx):
        receipts = demo.tool_text(ctx)
        report = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", receipts)[-1]
        ref = re.findall(r"^query_ref: (\S+)", receipts, re.M)[-1]
        return result_step("Append ready.", {"analysis": report}, [ref])

    def script(case, path):
        connect = tool_step(*[("data.connect", {"path": paths[f"{name}.csv"], "name": name})
                              for name in ("north", "south")])
        return [connect, tool_step(("data.query", {"sql": sql, "full_csv": True})), write, submit]

    monkeypatch.setattr(ProductCase, "turn", capture_sources)
    monkeypatch.setattr(demo, "analysis_steps", script)
    out = tmp_path / "run"
    result = asyncio.run(run_case(case, out, max_calls=4, retries=0, url=None, model_name="scripted", token_budget=55_000))
    task = result["tasks"][-1]
    verdict, = task["verification"]
    checks = {item["id"]: item["status"] for item in verdict["checks"]}
    if variant != "matched":
        assert checks["report_numbers"] == "failed"
        assert not (out / "output.csv").exists()
        return
    assert result["status"] == "delivered", task
    with (out / "output.csv").open(encoding="utf-8", newline="") as stream:
        header, *rows = csv.reader(stream)
    assert header == SCHEMA["columns"]
    assert sorted(rows) == sorted([
        ["north", "Oak", "open", "2.000", "True"], ["north", "Oak", "open", "2.000", "True"],
        ["north", "Ash", "open", "0.000", "True"], ["north", "Larch", "closed", "", "False"],
        ["south", "Oak", "uncollected", "", ""], ["south", "Beech", "open", "3.000", ""],
    ])
