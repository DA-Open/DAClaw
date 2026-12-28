"""Receipt-based checks of current report scope and bounded action recovery."""
import json
import re
from types import SimpleNamespace

import duckdb
import pytest

from harness.contracts import Limits, Usage
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.results.checkers.analysis_preview import scoped_total
from harness.runtime import context_sizes
from harness.runtime.analysis_cells import describe_answer
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.parametrize("sql", [
    "SELECT count(*) AS n FROM visits WHERE amount > 0",
    "SELECT count(*) AS n FROM visits GROUP BY customer",
    "SELECT sum(amount) AS sales FROM visits INNER JOIN costs USING(customer)",
    "SELECT count(*) AS n FROM (SELECT * FROM visits LIMIT 1) v",
    "WITH v AS (SELECT * FROM visits) SELECT count(*) AS n FROM v",
    "SELECT count(*) FILTER(WHERE amount>0) AS n FROM visits",
    "SELECT count(*) AS n FROM visits; SELECT 1",
    "SELECT count(*) AS n FROM visits -- scope",
    "SELECT count(*) AS period FROM visits",
    "SELECT min(amount) AS a, max(amount) AS A FROM visits",
    "SELECT count(*) AS n, customer FROM visits",
    "SELECT sum(amount) OVER () AS n FROM visits",
    "SELECT 'week' AS period, sum(amount) AS n FROM visits",
    "SELECT 10 AS n FROM visits",
])
def test_scope_is_not_inferred_from_a_single_result(sql):
    assert scoped_total(sql) == sql


def test_single_table_whole_aggregates_keep_nulls_distinct_and_column_coordinates():
    original = ("SELECT Count(DISTINCT customer) AS clients, count(*) AS visits, sum(amount) AS spent, "
                "min(amount) AS low, MAX(amount) AS high, avg(amount) AS mean FROM visits;")
    sql = scoped_total(original)
    assert scoped_total(sql) == sql
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE visits(customer varchar, amount int)")
        for insert in ("", "INSERT INTO visits VALUES ('A',2),('A',3),('B',NULL)"):
            if insert:
                con.execute(insert)
            baseline = con.execute(original).fetchone()
            assert con.execute(sql).fetchone() == (*baseline, "All rows of visits")
            assert [c[0] for c in con.description][-1] == "period"


def test_review_counts_task_condition_proposal_basis_and_observed_numbers_separately():
    marker = json.dumps({"query_ref": "art_"+"a"*32, "column": "wait_days", "row": 0,
                         "label": "wait", "period": "window"})
    goal = "Check wait above 5 days."
    body = ('## Answer\nTask condition: "wait above 5 days"\n'
            'Proposal (unvalidated): wait_days > 7 days based on 4<!-- da-ref: ' + marker + ' --> days\n'
            'Observed 3 exceptions.')
    assert describe_answer(body, goal) == {"inline_citations": 1, "unmarked_candidates": 1}
    assert describe_answer(body.replace("5 days", "6 days"), goal)["unmarked_candidates"] == 2
    assert describe_answer(body.replace("7 days", "7 pp"), goal)["unmarked_candidates"] == 2


@pytest.mark.asyncio
async def test_time_bucket_needs_exact_source_and_only_masks_scope():
    source = "art_" + "a"*32
    label = "Weeks -3 to -1"
    record = SimpleNamespace(columns=["period", "orders", "returns"], series_numeric_columns=["orders", "returns"], sql="")
    table = QueryTable(source, record, [[label, "70", "5"], ["Weeks 1 to 3", "70", "5"]])
    async def lookup(ref):
        assert ref == source
        return table
    async def tables():
        return [table]
    evidence = SimpleNamespace(table=lookup, valid_query_tables=tables, use_columns=lambda *args: None)
    def cell(col, row):
        ref = dict(query_ref=source, column=record.columns[col], row=row, label="v", period=table.rows[row][0])
        return table.rows[row][col] + "<!-- da-ref: " + json.dumps(ref) + " -->"
    text = "| period | orders | returns |\n|---|---|---|\n| " + label + " | " + cell(1,0) + " | " + cell(2,0) + " |"
    assert await verify_numbers(evidence, text) == [source]
    for invalid in (text.replace(label, "Weeks 1 to 3", 1), text.replace("Weeks", "Days", 1),
                    text.replace(cell(2,0), cell(2,1)), text.replace(label, label+" and 99", 1),
                    text.replace(cell(1,0), "71"), text.replace("period |", "sales |", 1)):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [0, 1, 2])
async def test_checked_correction_does_not_repeat_full_reasoning_window(tmp_path, failures):
    paths, refs, caps = [], [], []
    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 1
        assert "All rows of visits" in tool_text(ctx)
        return write("## Question\nVisits?\n## Answer\nTotal visits: 99\nKeep this note.\n## Evidence\n"+refs[0])

    def correct(ctx):
        cap = model.calls[-1]["max_output_tokens"]
        caps.append(cap)
        if len(caps) <= failures:
            size = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
            raise ModelError("no action", retryable=True, usage=Usage(model_calls=1, input_tokens=size, output_tokens=cap))
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", ctx.model_dump_json())
        return write(header + "\n1|Total visits: {{cell:" + refs[0] + ":0:1}}")

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            ids = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ids = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Report ready.", ids, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "visits"})),
             tool_step(("data.query", {"sql": "SELECT count(*) AS visits FROM visits"})),
             draft, *([correct] * (failures+1)), submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 9, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report total visits.", [("visits.csv", b"name\nA\nB\nA\n")],
                            paths, limits=Limits(max_model_calls=9, max_tool_calls=8, max_total_tokens=140_000))
    assert caps == ([8192] if not failures else [8192, 4096])
    assert len([s for s in result["tool_results"] if s["tool"] == "data.query"]) == 1
    if failures == 2:
        assert not result["verified"] and result["task"]["error"]["code"] == "model_error"
        assert result["task"]["usage"]["output_tokens"] == 3 * 20 + sum(caps)
        assert not result["task"]["verification"]
    else:
        assert result["verified"], result["task"]["error"]
        assert "Total visits: 3" in result["answer"] and "Keep this note." in result["answer"]
