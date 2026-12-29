"""The writer can fix an ineligible full export before final submission."""
import re

import pytest

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.data_delivery import verified_query_ref
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel, _query_diagnostics


def test_diagnostics_only_keep_known_error_categories_from_query_receipts():
    receipt = {"role": "tool", "name": "data.query", "is_error": True,
               "content": "error (tool_error): Binder Error: private_column"}
    assert _query_diagnostics([
        receipt,
        dict(receipt, content="error (invalid_request): private_reason"),
        dict(receipt, kind="analysis_csv_private_value", content="error (private_code): private_data"),
        dict(receipt, role="assistant"), dict(receipt, name="data.connect"),
    ]) == {"csv_checks": {}, "query_errors": {"binder": 1, "invalid_request": 1, "refused_or_unknown": 1}}


@pytest.mark.asyncio
async def test_ineligible_exports_report_structure_without_leaking_values(tmp_path):
    bound, chosen = [], []
    goal = ('Export measurements with full_csv=true.\n'
            'CSV output schema: {"columns":["label","units"],"nonempty":["units"]}')
    limits = Limits(max_model_calls=9, max_tool_calls=8, max_total_tokens=180_000)

    def query(projection):
        return tool_step(("data.query", {"sql": "SELECT " + projection + " FROM sales", "full_csv": True}))

    def last_query(ctx):
        return next(m for m in reversed(ctx.messages) if m.get("name") == "data.query")

    def fix_columns(ctx):
        last = last_query(ctx)
        assert last["kind"] == "analysis_csv_columns" and not last.get("is_error")
        assert "not eligible" in last["content"] and "order" in last["content"]
        assert "position 1" in last["content"] and "Received 2 columns, expected 2" in last["content"]
        return query("label, NULL AS units")

    def fix_blanks(ctx):
        assert last_query(ctx)["kind"] == "analysis_csv_blank"
        return query("label, units")

    def write(ctx):
        assert last_query(ctx)["kind"] == "analysis_csv_candidate"
        chosen.append(QUERY_REF.findall(tool_text(ctx))[-1])
        return tool_step(("artifacts.write", {"name": "analysis", "content":
                          "## Question\nUnits?\n## Answer\nSee the attached table.\n## Evidence\n" + chosen[0]}))

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Export ready.", {"analysis": ref}, chosen)

    adapter = ScriptedModelAdapter([
        lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"})),
        query("private_missing_field"), query("units, label"), fix_columns, fix_blanks, write, submit])
    model = RecordingModel(adapter, limits.max_model_calls, ())
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, goal, [("sales.csv", b"label,units\nprivate_sample,21\n")],
                            bound, limits=limits, query_columns=("label", "units"))
    assert result["verified"] and verified_query_ref(result["task"]) == chosen[0]
    assert model.calls[5]["csv_checks"] == {"columns": 1, "blank": 1, "candidate": 1}
    assert "private_" not in str(model.calls) and model.calls[2]["query_errors"]
    assert model.calls[2]["query_errors"] == model.calls[5]["query_errors"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [False, True])
async def test_requested_columns_visible_before_last_export_and_mismatch_located(tmp_path, extra):
    bound, selected = [], []
    goal = 'Save results to parcels.csv with columns "depot" and "weight".'
    limits = Limits(max_model_calls=6, max_tool_calls=5, max_total_tokens=120_000)

    def query(projection):
        return tool_step(("data.query", {"sql": "SELECT " + projection + " FROM parcels", "full_csv": True}))

    def export(ctx):
        assert ctx.messages[1]["content"] == goal
        notices = [m for m in ctx.messages if m.get("kind") == "budget_reminder"]
        assert any(m["role"] == "user" and '["depot","weight"]' in m["content"]
                   and "full_csv=true" in m["content"] for m in notices)
        return query("depot, weight, weight AS internal_alias" if extra else "depot")

    def repair(ctx):
        last = next(m for m in reversed(ctx.messages) if m.get("name") == "data.query")
        assert last["kind"] == "analysis_csv_columns"
        hint = last["content"].split("not eligible for CSV submission.")[-1]
        assert "internal_alias" not in hint and "private_hub" not in hint
        assert f"position {3 if extra else 2}" in hint and "expected 2" in hint
        assert ctx.remaining_budget.tool_calls == 2
        assert not any("Batch independent calls." in m["content"] for m in ctx.messages
                       if m.get("kind") == "budget_reminder")
        return query("depot, weight")

    def write(ctx):
        selected.append(QUERY_REF.findall(tool_text(ctx))[-1])
        body = "## Question\nParcels?\n## Answer\nSee the weight table.\n## Evidence\n" + selected[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Export prepared.", {"analysis": ref}, selected)

    steps = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "parcels"})),
             tool_step(("data.query", {"sql": "SELECT depot FROM parcels LIMIT 1"})),
             export, repair, write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps), limits.max_model_calls, ())
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, goal, [("parcels.csv", b"depot,weight\nprivate_hub,71\n")],
                            bound, limits=limits, query_columns=("depot", "weight"))
    assert result["verified"] and verified_query_ref(result["task"]) == selected[0]
    assert result["task"]["usage"]["tool_calls"] == 5 and len(model.calls) == 6


@pytest.mark.asyncio
async def test_closed_query_window_preserves_export_and_locates_bad_cell(tmp_path):
    bound, selected, hints = [], [], []
    goal = 'Save results to sensors.csv with columns "site" and "depth".'
    limits = Limits(max_model_calls=6, max_tool_calls=3, max_total_tokens=120_000)

    def write(answer):
        body = f"## Question\nReadings?\n## Answer\n{answer}\n## Evidence\n{selected[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        selected.append(QUERY_REF.findall(tool_text(ctx))[-1])
        hints.append(next(m["content"] for m in reversed(ctx.messages) if m.get("kind") == "budget_reminder"))
        return write("First: {{cell:" + selected[0] + ":0:2}} other {{cell:PRIVATE:1:2}")

    def correct(ctx):
        hints.append(next(m["content"] for m in reversed(ctx.messages) if m.get("is_error")))
        return write("See the site readings in the export.")

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Export prepared.", {"analysis": ref}, selected)

    steps = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sensors"})),
             tool_step(("data.query", {"sql": "SELECT site, depth FROM sensors", "full_csv": True})),
             draft, correct, submit]
    model = RecordingModel(ScriptedModelAdapter(steps), limits.max_model_calls, ())
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, goal, [("sensors.csv", b"site,depth\nWest,81931\n")],
                            bound, limits=limits, query_columns=("site", "depth"))
    assert result["verified"] and verified_query_ref(result["task"]) == selected[0]
    assert result["task"]["usage"]["tool_calls"] == limits.max_tool_calls
    notice, error = hints
    assert "Stop querying" in notice and "Use a supporting query" not in notice
    assert "Batch independent calls" not in notice and "period" in notice
    assert "Cell token #2" in error and "}}" in error and "PRIVATE" not in error
    assert model.calls[2]["analysis_writes"][0]["rejected"] == "cell_format"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["{{cell:PRIVATE:abc:2}}", "{{cell:PRIVATE:abc:2}"])
async def test_malformed_cell_is_located_without_echoing_fields(bad):
    from harness.runtime.analysis_cells import CellBindingError, expand_cells

    with pytest.raises(CellBindingError) as caught:
        await expand_cells("Mention " + bad, None, None, {})
    assert caught.value.code == "cell_format"
    assert "Cell token #1" in str(caught.value) and "PRIVATE" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["missing", "mixed", "valid"])
async def test_csv_cell_visibility_before_writing(tmp_path, scope):
    goal = 'Export the counts with full_csv=true.\nCSV output schema: {"columns":["dock","units"]}'
    bound, receipts, selected = [], [], []
    period = "Spring deliveries at the main receiving dock"
    other = "x" * 129 if scope == "mixed" else "Summer"
    rows = f"dock,window_name,units\nA,{period},21\nB,{other},18\nC,Autumn,12\n"
    projection = "dock, units" if scope == "missing" else "dock, window_name AS period, units"

    def draft(ctx):
        receipts.extend(m["content"] for m in ctx.messages if m.get("name") == "data.query")
        support, export = QUERY_REF.findall(tool_text(ctx))
        selected.append(export)
        body = f"## Question\nCounts?\n## Answer\nCheck loading records.\nDock A: 54321\n## Evidence\n{support}\n{export}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def repair(ctx):
        support, _ = QUERY_REF.findall(tool_text(ctx))
        hint = next(m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_feedback")
        assert "2|" in hint and "54321" not in hint
        assert ("No bindable preview" in hint) == (scope == "missing")
        if scope != "missing":
            assert "numeric columns" in hint and "blocked rows" in hint
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", hint)
        answer = "See dock counts in CSV." if scope == "missing" else "Dock A: {{cell:" + support + ":0:3}}"
        body = "{{revise:" + ref + "}}\n2|" + answer
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        ref = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]
        return result_step("Export ready.", {"analysis": ref}, selected)

    steps = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "loads"})),
             tool_step(("data.query", {"sql": f"SELECT {projection} FROM loads ORDER BY dock", "limit": 2})),
             tool_step(("data.query", {"sql": "SELECT dock, units FROM loads ORDER BY dock", "full_csv": True})),
             draft, repair, submit]
    limits = Limits(max_model_calls=8, max_tool_calls=7, max_total_tokens=120_000)
    model = RecordingModel(ScriptedModelAdapter(steps), limits.max_model_calls, ())
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, goal, [("loads.csv", rows.encode())], bound,
                            limits=limits, query_columns=("dock", "units"))
    assert result["verified"] and verified_query_ref(result["task"]) == selected[0]
    assert result["query_component"]["csv"].splitlines() == ["dock,units", "A,21", "B,18", "C,12"]
    preview, export = receipts
    assert "{{table:" not in preview + export and "{{cell:" not in export
    if scope == "missing":
        assert "No cell tokens" in preview and "AS period" in preview
    else:
        assert "No cell tokens" not in preview and period in preview and "Autumn" not in preview
        assert "Preview rows 0–1. Numeric columns (1-based): 3." in preview and "21" in result["answer"]
        assert ("Rows not usable for cells: 1." in preview) == (scope == "mixed")
    assert "No cell tokens" in export
