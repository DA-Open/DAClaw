"""Full period disclosures must be exact, visible, row-scoped and bounded."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.results.checkers.analysis_evidence import QueryTable
from harness.results.checkers.analysis_preview import (
    MAX_NOTICE, period_disclosures, period_notice, visible_periods,
)
from harness.runtime.analysis_cells import CellBindingError, PendingReport, expand_cells, query_alias
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import _report_edit_view
from harness.tools.connectors.data import _to_csv


REF = "art_" + "a"*32
SCOPE = "2026-01 observed window for all registered retail locations"
COLUMNS = ["group", "period", "units"]


def _token(row, col):
    return "{{cell:" + REF + f":{row}:{col}" + "}}"


def test_exact_period_supplement_respects_size_rows_and_special_characters():
    special = "计量范围" * 12 + "|<tag> --> & \x60{{cell:x}}"
    periods = [special, "", "A"*40, "B"*128, "C"*129, "D"*50 + "\nnext", "E"*50 + "\u202e",
               "F"*40 + "\x00", "hidden"*10]
    text = _to_csv(COLUMNS, [("", v, 18) for v in periods])
    shown, blocked = period_disclosures(text, COLUMNS, 8, 6000)
    notice = period_notice(shown)
    assert shown == {"0": special, "3": "B"*128}
    assert set(blocked) == {"1", "4", "5", "6", "7"}
    assert len(notice) <= MAX_NOTICE and len(notice.splitlines()) == 1
    assert not any(ch in notice for ch in "<>|&\x60") and "{{cell:" not in notice
    assert json.loads(notice.partition(": ")[2]) == shown
    assert not period_disclosures(text, COLUMNS, 8, 1)[0]
    assert period_disclosures(text, COLUMNS, 8, len(notice)-1)[0] == {"0": special}
    wide = _to_csv(COLUMNS, [("", "x"*128, 19)]*100)
    shown, blocked = period_disclosures(wide, COLUMNS, 100, 6000)
    assert len(period_notice(shown)) <= MAX_NOTICE and len(shown) + len(blocked) == 100
    assert not set(shown).intersection(blocked)


@pytest.mark.asyncio
async def test_visible_notice_csv_and_runtime_must_agree_before_binding():
    table = QueryTable(REF, SimpleNamespace(columns=COLUMNS, series_numeric_columns=["units"]),
                       [["a", SCOPE, "15"], ["b", "", "15"], ["c", "2026-01", "15"],
                        ["d", SCOPE, "19"], ["e", SCOPE, "1"*41]])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table))
    shown = {"0": SCOPE, "4": SCOPE}
    receipt = SimpleNamespace(data={"citation_rows": 5, "citation_periods": shown}, summary=period_notice(shown))
    sources = {REF: {"full_periods": shown}}

    async def bind(text):
        return await expand_cells(text, SimpleNamespace(id="t"), evidence, {REF: (None, receipt)},
                                  sources=sources, stage=True)

    assert SCOPE in await bind(_token(0, 3))
    text = "\n".join(_token(r, c) for r, c in [(1, 3), (2, 2), (3, 3), (4, 3), (5, 3)])
    with pytest.raises(CellBindingError) as error:
        await bind(text)
    assert error.value.pending.errors == {1: "cell_period_missing", 2: "cell_period_column",
                                          3: "cell_period", 4: "cell_value", 5: "cell_preview"}
    # Neither a forged notice, mismatched metadata nor a partial replay grants visibility.
    for data, summary, actual in [({}, "", {}), (shown, "", shown), (shown, period_notice(shown)[:-1], shown),
                                  (shown, period_notice(shown), {}), ({"0": SCOPE+"x"},
                                   period_notice({"0": SCOPE+"x"}), {"0": SCOPE+"x"})]:
        receipt.data["citation_periods"] = data
        receipt.summary = summary
        sources[REF]["full_periods"] = actual
        with pytest.raises(CellBindingError) as error:
            await bind(_token(0, 3))
        assert error.value.code == "cell_period"
        assert "15<!--" in await bind(_token(2, 3))
    assert not visible_periods(SimpleNamespace(data={"citation_rows": 1, "citation_periods": shown},
                                               summary=period_notice(shown)))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["", "nan", "inf"])
async def test_missing_measure_is_not_a_zero_or_an_archive_failure(missing):
    table = QueryTable(REF, SimpleNamespace(columns=COLUMNS, series_numeric_columns=["units"]),
                       [["a", "all", missing], ["b", "all", "0"]])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table))
    receipt = SimpleNamespace(data={"citation_rows": 2}, summary="")

    async def bind(row):
        return await expand_cells(_token(row, 3), SimpleNamespace(id="t"), evidence,
                                  {REF: (None, receipt)}, sources={REF: {}}, stage=True)

    with pytest.raises(CellBindingError) as err:
        await bind(0)
    assert err.value.pending.errors == {1: "cell_non_numeric"}
    assert "not zero" in str(err.value)
    assert (await bind(1)).startswith("0<!--")


def test_minimal_edit_view_keeps_scope_index_overshoot_and_new_read():
    periods = {"0": SCOPE}
    pending = PendingReport("t", "key", "## Question\nUnits?\n## Answer\n" + _token(8, 3)
                            + "\n## Evidence\n" + REF, {1: "cell_preview"})
    messages = [
        {"role": "assistant", "tool_calls": [{"name": "data.query", "id": "q", "args": {"sql": "select"}}]},
        {"role": "tool", "name": "data.query", "tool_call_id": "q", "content": "status: succeeded\nquery_ref: "
         + REF + "\n" + period_notice(periods) + "\n| group | period | units |\n|---|---|---|\n| a | ... | 15 |"},
        {"role": "tool", "name": "artifacts.write", "kind": "analysis_pending_feedback",
         "content": pending.header, "is_error": True},
        {"role": "assistant", "tool_calls": [{"name": "artifacts.read", "id": "read",
                                              "args": {"artifact_id": REF}}]},
        {"role": "tool", "tool_call_id": "read", "name": "artifacts.read", "content": "new information"}]
    source = {"id": query_alias("t", REF), "columns": COLUMNS, "full_periods": periods, "numeric_columns": [3]}
    run = SimpleNamespace(pending_report=pending, messages=messages, focus_report=True, draft_lines={},
                          report_sources={REF: source}, report_rows={REF: 1})
    packet = json.loads(_report_edit_view(run, minimal=True)[0]["content"])
    query, = packet["queries"]
    assert query["full_periods"] == periods and query["columns"] == ["1=group", "2=period", "3=units"]
    assert query["rows"] == 1 and query["row0_range"] == [0, 0] and query["preview"] == ["0: | a | ... | 15 |"]
    assert packet["bad_cells"][0]["attempted"].endswith(":8:3}}")
    assert packet["follow_up"][0]["result"] == "new information"
    assert source["columns"] == COLUMNS


@pytest.mark.asyncio
async def test_versioned_query_worker_can_bind_only_explicitly_shown_long_period(tmp_path):
    paths, refs = [], []

    def write(ctx):
        receipt = tool_text(ctx)
        refs.extend(QUERY_REF.findall(receipt))
        assert period_notice({"0": SCOPE}) in receipt.splitlines()
        assert '"2=period"' in receipt and '"3=units"' in receipt
        body = ("## Question\nUnits?\n## Answer\n2026-01: {{cell:" + refs[0] + ":0:3}}"
                "\n## Evidence\n" + refs[0])
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        ids = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        if not ids:
            msg, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
            ids = [json.JSONDecoder().raw_decode(msg.split("Artifact IDs: ", 1)[1])[0]["analysis"]]
        return result_step("Ready.", {"analysis": ids[-1]}, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": 'SELECT "group", period, units FROM sales'})), write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps), len(steps), ())
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report January units.",
                            [("sales.csv", f"group,period,units\na,{SCOPE},15\n".encode())], paths,
                            limits=Limits(max_model_calls=4, max_tool_calls=4, max_total_tokens=180_000))
    assert result["verified"] and result["answer"] == "2026-01: 15", result["task"]["error"]
