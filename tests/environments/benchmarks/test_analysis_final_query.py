"""Under delivery pressure keep one chance to produce a *real* result table."""

import re

import pytest

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from environments.benchmarks.harness_product.data_delivery import verified_query_ref
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens", [47_000, 240_000])
async def test_final_csv_still_allowed_after_diagnostic_before_write(tmp_path, tokens):
    # With the smaller budget only a compact submission leaves room for the last SQL.
    limits = Limits(max_model_calls=5, max_tool_calls=4, max_total_tokens=tokens, timeout_sec=600)
    bound, chosen = [], []
    goal = ('Export output.csv with full_csv=true.\n'
            'CSV output schema: {"columns":["item","units"],"nonempty":["units"]}')
    diagnostic = ("data.query", {"sql": "SELECT item, units FROM sales LIMIT 1"})
    final = ("data.query", {"sql": "SELECT item, units FROM sales ORDER BY item", "full_csv": True})

    def prepare(ctx):
        assert any("full_csv=true" in m.get("content", "") for m in ctx.messages
                   if m.get("kind") == "budget_reminder")
        return tool_step(diagnostic, final)

    def write(ctx):
        first, exported = QUERY_REF.findall(tool_text(ctx))
        assert first != exported
        assert [m.get("name") for m in ctx.messages if m.get("is_error")] == ["data.query"]
        chosen.append(exported)
        body = f"## Question\nSales?\n## Answer\nSee the complete CSV.\n## Evidence\n{exported}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        assert [spec.name for spec in ctx.tool_specs] == ["submit_result"]
        note = next(m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"
                    or m.get("name") == "artifacts.write")
        assert chosen[0] in note and "exactly one" in note
        ref, = re.findall(r"""['"]analysis['"](?: as |:\s*")(art_[a-f0-9]{32})""", note)
        return result_step("Table ready.", {"analysis": ref}, chosen)

    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"})),
              tool_step(diagnostic), prepare, write, submit]
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192)
    model = RecordingModel(adapter, 5, ("PRIVATE_LABEL",))
    model.reserve_long_drafts()
    root = tmp_path / "runtime"
    root.mkdir()
    record = await _project(root.resolve(), model, goal,
                            [("sales.csv", b"item,units\nA,8\nB,3\n")], bound, limits=limits)
    task = record["task"]
    assert record["verified"] and verified_query_ref(task) == chosen[0], task["error"]
    assert task["usage"]["model_calls"] == 5 and task["usage"]["tool_calls"] == 4
    assert task["usage"]["total_tokens"] <= tokens
    assert [step["tool"] for step in record["tool_results"]] == [
        "data.connect", "data.query", "data.query", "artifacts.write"]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_saved_report_does_not_hide_missing_csv(tmp_path, explicit):
    limits = Limits(max_model_calls=5, max_tool_calls=4, max_total_tokens=96_000)
    bound, selected, reports = [], [], []
    goal = ("Export sales" + (" with full_csv=true" if explicit else "") +
            '.\nCSV output schema: {"columns":["item","units"]}')

    def make_table(ctx):
        assert ctx.remaining_budget.model_calls == 2 and ctx.remaining_budget.tool_calls == 1
        assert "data.query" in [spec.name for spec in ctx.tool_specs]
        reports.extend(re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx)))
        return tool_step(("data.query", {"sql": "SELECT item, units FROM sales", "full_csv": explicit}))

    def submit(ctx):
        assert [s.name for s in ctx.tool_specs] == ["submit_result"]
        _, ref = QUERY_REF.findall(tool_text(ctx))
        selected.append(ref)
        return result_step("Complete.", {"analysis": reports[0]}, selected)

    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"})),
              tool_step(("data.query", {"sql": "SELECT count(*) AS count FROM sales"})),
              tool_step(("artifacts.write", {"name": "analysis", "content":
                         "## Question\nSales?\n## Answer\nSales are tabulated by item.\n## Evidence\nSales records."})),
              make_table, submit]
    model = RecordingModel(ScriptedModelAdapter(script), 5, ("PRIVATE_LABEL",))
    root = tmp_path / "runtime"
    root.mkdir()
    record = await _project(root.resolve(), model, goal, [("sales.csv", b"item,units\nA,2\n")], bound, limits=limits)
    assert record["verified"] and verified_query_ref(record["task"]) == selected[0], record["task"]["error"]
    assert record["task"]["usage"]["tool_calls"] == 4


@pytest.mark.asyncio
async def test_csv_without_schema_prompts_before_last_query(tmp_path):
    limits = Limits(max_model_calls=6, max_tool_calls=5, max_total_tokens=240_000, timeout_sec=600)
    bound, chosen = [], []

    def export(ctx):
        assert ctx.remaining_budget.tool_calls == 3
        assert any("full_csv=true" in m.get("content", "") for m in ctx.messages
                   if m.get("kind") == "budget_reminder")
        return tool_step(("data.query", {"sql": "SELECT item, units FROM sales ORDER BY item", "full_csv": True}))

    def write(ctx):
        chosen.append(QUERY_REF.findall(tool_text(ctx))[-1])
        body = f"## Question\nSales?\n## Answer\nSee the complete CSV.\n## Evidence\n{chosen[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        note = next(m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"
                    or m.get("name") == "artifacts.write")
        ref, = re.findall(r"""['"]analysis['"](?: as |:\s*")(art_[a-f0-9]{32})""", note)
        return result_step("Table ready.", {"analysis": ref}, chosen)

    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"})),
              tool_step(("data.query", {"sql": "SELECT item, units FROM sales LIMIT 1"})), export, write, submit]
    model = RecordingModel(ScriptedModelAdapter(script, max_output_tokens=8192), 6, ())
    model.reserve_long_drafts()
    root = tmp_path / "runtime"
    root.mkdir()
    record = await _project(root.resolve(), model, "Export output.csv with full_csv=true.",
                            [("sales.csv", b"item,units\nA,8\nB,3\n")], bound, limits=limits)
    assert record["verified"] and verified_query_ref(record["task"]) == chosen[0]
    assert record["task"]["usage"]["tool_calls"] == 4
