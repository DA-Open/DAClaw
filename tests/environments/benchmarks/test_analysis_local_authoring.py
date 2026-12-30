"""End-to-end report repairs through the normal worker and evidence checker."""
import json
import re
from types import SimpleNamespace

import pytest

from harness.contracts import Limits, Usage
from harness.runtime import context_sizes
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from harness.runtime.runner import (
    _compact_exploration, _query_revision_reserve, _report_work_input, analysis_query_capacity, msg,
)
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def _write(body):
    return tool_step(("artifacts.write", {"name": "analysis", "content": body}))


def _submit(ctx, refs):
    notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
    if notes:
        ids = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
    else:
        ids = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
    return result_step("Report ready.", ids, refs)


def _excerpt(ctx):
    packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
    return packet


async def _run(tmp_path, model, paths):
    root = tmp_path / "worker"
    root.mkdir()
    model.reserve_long_drafts()
    data = b"day,carrier,parcels\n2025-03-01,West,23\n2025-03-01,East,37\n2025-03-02,East,46\n"
    return await _project(root.resolve(), model, "Compare parcel volumes by date.", [("parcels.csv", data)], paths,
                          limits=Limits(max_model_calls=10, max_tool_calls=10, max_total_tokens=180_000))


@pytest.mark.asyncio
async def test_unusable_table_repaired_in_place_without_rewriting_unseen_prose(tmp_path):
    paths, refs = [], []
    explanation = "Coverage differs by carrier. " * 130

    def draft(ctx):
        text = tool_text(ctx)
        refs.extend(QUERY_REF.findall(text))
        token, = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", text)
        assert len(refs) == 2
        return _write("## Question\nShipments?\n## Answer\nDaily totals\n" + token + "\n" + explanation +
                      "\n{{table:" + refs[1] + "}}\n## Evidence\n" + "\n".join(refs))

    def repair(ctx):
        packet = _excerpt(ctx)
        assert packet["bad_cells"] == []
        assert [row["line"] for row in packet["repair_lines"]] == [2, 4]
        assert explanation not in ctx.model_dump_json()
        daily, raw = packet["queries"]
        assert daily["cell_cost"] == 2 and "table" not in raw
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return _write(header + "\nL4|Individual shipment groups share a date.")

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "shipments"})),
             tool_step(("data.query", {"sql": "SELECT day AS period, SUM(parcels) AS volume FROM shipments "
                                              "GROUP BY day ORDER BY day"}),
                       ("data.query", {"sql": "SELECT day AS period, parcels FROM shipments ORDER BY day"})),
             draft, repair, lambda ctx: _submit(ctx, refs)]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 10, (), focus_report_edits=True)
    result = await _run(tmp_path, model, paths)
    assert result["verified"] and explanation.strip() in result["answer"]
    assert "| 2025-03-01 | 60 |" in result["answer"] and "| 2025-03-02 | 46 |" in result["answer"]
    # The rejected preview did not dispatch an artifacts.write to the store.
    assert result["task"]["usage"]["tool_calls"] == 4 and len(model.calls) == 5


@pytest.mark.asyncio
async def test_scoped_repair_preserves_edit_grammar_and_retries_one_line(tmp_path):
    paths, refs, packets = [], [], []

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        return _write("## Question\nShipments?\n## Answer\nOn 2025-04-01 we shipped 60 parcels.\n"
                      "On 2025-04-02 we shipped 46 parcels.\n" + "Keep the scope clear. " * 160 +
                      "\n## Evidence\n" + refs[0])

    def patch(ctx):
        packet = _excerpt(ctx)
        packets.append([row["line"] for row in packet["lines"]])
        text = ctx.model_dump_json()
        assert [line["prefix"] for line in packet["lines"]] == [f"{n}|" for n in packets[-1]]
        assert "N|replacement" not in text
        if len(packets) == 1:
            assert "call data.query alone once" in text
            size = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
            raise ModelError("no action", retryable=True, usage=Usage(
                model_calls=1, input_tokens=size, output_tokens=model.calls[-1]["max_output_tokens"]))
        n, = packets[-1]
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", text)
        return _write(header + "\n" + packet["lines"][0]["prefix"] + f"On 2025-03-0{n} we shipped " +
                      "{{cell:" + refs[0] + f":{n-1}:2" + "}} parcels.")

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "shipments"})),
             tool_step(("data.query", {"sql": "SELECT day AS period, SUM(parcels) AS volume FROM shipments "
                                              "GROUP BY day ORDER BY day"})),
             draft, patch, patch, patch, lambda ctx: _submit(ctx, refs)]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 10, (), focus_report_edits=True)
    result = await _run(tmp_path, model, paths)
    assert packets == [[1, 2], [1], [2]]
    assert result["verified"] and "On 2025-03-01 we shipped 60 parcels." in result["answer"]
    assert "On 2025-03-02 we shipped 46 parcels." in result["answer"]
    assert result["task"]["usage"]["tool_calls"] == 5 and len(model.calls) == 7


@pytest.mark.asyncio
async def test_global_counts_still_need_a_comparable_result(tmp_path):
    paths, refs = [], []

    def query(sql):
        return "data.query", {"sql": sql}

    def compare(ctx):
        text = ctx.model_dump_json()
        assert "Only whole-table counts" in text and "AS period" in text
        assert "prefer the citation shortcuts" in text.casefold()
        return tool_step(query("SELECT team AS period, SUM(tickets) AS tickets FROM support GROUP BY team ORDER BY team"))

    def draft(ctx):
        text = tool_text(ctx)
        assert ctx.model_dump_json().count("Only whole-table counts") == 1
        source, _, _, by_team = QUERY_REF.findall(text)
        refs.extend([source, by_team])
        cell = re.findall(r"\{\{cell:(q[0-9a-f]{12}):", text)[0] + ":0:1"
        table = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", text)[-1]
        return _write("## Question\nTickets?\n## Answer\nDistinct agents: {{cell:" + cell + "}}\n"
                      "Ticket volume by team\n" + table + "\n## Evidence\n" + "\n".join(refs))

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "support"})),
             tool_step(query("SELECT COUNT(DISTINCT agent) AS agents FROM support")),
             tool_step(query("SELECT team FROM support GROUP BY team"), query("SELECT queue FROM support GROUP BY queue")),
             compare, draft, lambda ctx: _submit(ctx, refs)]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 10, (), focus_report_edits=True)
    root = tmp_path / "worker"
    root.mkdir()
    model.reserve_long_drafts()
    data = b"team,queue,agent,tickets\nRed,A,K,6\nRed,B,L,8\nBlue,A,M,9\n"
    result = await _project(root.resolve(), model, "Compare ticket volumes and report overall agent coverage.",
                            [("support.csv", data)], paths, limits=Limits(max_model_calls=10, max_tool_calls=10,
                                                                         max_total_tokens=180_000))
    assert result["verified"] and "Distinct agents: 3" in result["answer"]
    assert "| Red | 14 |" in result["answer"] and "| Blue | 9 |" in result["answer"]
    assert len(model.calls) == 6 and result["task"]["usage"]["tool_calls"] == 6


def test_price_the_delivered_preview_without_dropping_a_citable_row():
    rows = ["| k | v |", "|---|---|"] + [f"| {i} | {'x' * 145} |" for i in range(32)]
    history = [{"role": "user", "content": "Compare locations."}]
    for kind in ["report_missing_period"] * 5 + ["report_bindable"] * 2:
        history.extend([{"role": "assistant", "content": "Inspect"},
                        {"role": "tool", "name": "data.query", "kind": kind, "content": "\n".join(rows)}])
    run = SimpleNamespace(focus_report=True, csv_delivery=None, messages=history, tools=[], report_rows={"ref": 32},
                          model=SimpleNamespace(max_draft_output_tokens=8192))
    spec = msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC
    view = _compact_exploration(history)
    work = _report_work_input(run, spec)
    full = context_sizes.measure(history, [spec]).est_tokens
    assert work == context_sizes.measure(view, [spec]).est_tokens < full
    assert view[-1]["content"] == history[-1]["content"] and rows[-1] in history[2]["content"]
    remaining = SimpleNamespace(model_calls=10, tool_calls=6, seconds=500, total_tokens=150_000)
    limits = Limits(max_model_calls=10, max_tool_calls=10, max_total_tokens=150_000)

    def room(n):
        return analysis_query_capacity(remaining, limits, work_input=n, submit_input=full,
                                       receipt_tokens=2800, draft_output=8192, dispatched=True,
                                       revision_submit=_query_revision_reserve(run, spec, n))

    remaining.total_tokens -= room(work)
    assert room(work) == 0 and room(full) < 0
    remaining.total_tokens -= 1
    assert room(work) < 0


@pytest.mark.asyncio
async def test_projection_and_prose_problems_repaired_together_without_rewriting_the_rest(tmp_path):
    paths, refs = [], []
    condition = 'Task condition: "limit of 40 parcels per day"'
    keep = "A transfer between carriers can affect the daily count."

    def draft(ctx):
        text = tool_text(ctx)
        refs.extend(QUERY_REF.findall(text))
        alias, = re.findall(r"\{\{table:(q[0-9a-f]{12})\}\}", text)
        token = "{{table:" + alias + "}}"
        # A table in prose and a bad column used to mask one another.
        return _write("## Question\nParcel volume\n## Answer\n" + condition + "\n" + keep +
                      "\nDaily totals " + token + "\nDispatch: {{cell:" + alias + ":0:9}}" +
                      "\nA 21\nB 22\nC 23\nD 24\n## Evidence\n" + refs[0])

    def repair(ctx):
        packet = _excerpt(ctx)
        assert [p["code"] for p in packet["bad_cells"]] == ["cell_coordinates"]
        assert {row["line"] for row in packet["repair_lines"]} == {3, 4, 5, 6, 7, 8}
        assert packet["existing_conditions"] == [condition] and keep not in ctx.model_dump_json()
        source, = packet["queries"]
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return _write(header + "\nL3|" + source["table"] + "\nL4|Dispatch: {{cell:" + source["id"] +
                      ":0:2}} parcels.\nL5|The first day was busier.\nL6|Both days exceeded the stated limit."
                      "\nL7|No route detail is available.\nL8|Review staffing.")

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "shipments"})),
             tool_step(("data.query", {"sql": "SELECT day AS period, SUM(parcels) AS volume FROM shipments "
                                              "GROUP BY day ORDER BY day"})),
             draft, repair, lambda ctx: _submit(ctx, refs)]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 10, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    data = b"day,parcels\n2025-03-01,60\n2025-03-02,46\n"
    res = await _project(root.resolve(), model, "Review the limit of 40 parcels per day.",
                         [("depots.csv", data)], paths, limits=Limits(max_model_calls=10, max_tool_calls=10,
                                                                     max_total_tokens=180_000))
    assert res["verified"] and keep in res["answer"] and "| 2025-03-02 | 46 |" in res["answer"]
    assert "Dispatch: 60 parcels." in res["answer"] and res["answer"].count(condition) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fix", ["label", "citation"])
async def test_metric_conflict_keeps_checked_lines_and_revalidates_each_edit(tmp_path, fix):
    paths, refs = [], []
    retained = "Keep the later dispatch separate. " * 70

    def cell(row, col):
        return "{{cell:" + refs[0] + f":{row}:{col}" + "}}"

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        label = "Shipments carried " if fix == "label" else "Shipments: "
        return _write("## Question\nDispatch report\n## Answer\n" + retained + "\nVolume: " + cell(1, 3) +
                      ".\n" + label + cell(0, 3) + ".\nSmallest: 23.\nLargest: 37.\n"
                      "Shipments: 1.\nLargest: 46.\n## Evidence\n" + refs[0])

    def edit(ctx):
        packet = _excerpt(ctx)
        assert "complete_draft" not in packet and retained not in ctx.model_dump_json()
        assert [line["line"] for line in packet["repair_lines"]] == [3, 4, 5, 6, 7]
        bad, = packet["bad_cells"]
        assert bad["index"] == 2 and bad["code"] == "cell_metric_mismatch"
        assert "column(s) 2" in bad["metric_hint"]
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        if not views:
            change = "L3|Shipments: " + cell(0, 3) + "."  # Still binds volume to the count.
        elif fix == "label":
            change = "L3|First dispatch. Volume: " + cell(0, 3) + "."
        else:
            change = "2|" + cell(0, 2)
        if views:
            change += ("\nL4|Smallest: " + cell(0, 4) + ".\nL5|Largest: " + cell(0, 5) +
                       ".\nL6|Shipments: " + cell(1, 2) + ".\nL7|Largest: " + cell(1, 5) + ".")
        views.append(packet)
        return _write(header + "\n" + change)

    views = []
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "shipments"})),
             tool_step(("data.query", {"sql": "SELECT day AS period, count(*) AS shipments, "
                                       "sum(parcels) AS volume, min(parcels) AS smallest, max(parcels) AS largest "
                                       "FROM shipments GROUP BY 1 ORDER BY 1"})),
             draft, edit, edit, lambda ctx: _submit(ctx, refs)]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 10, (), focus_report_edits=True)
    result = await _run(tmp_path, model, paths)
    assert result["verified"] and len(views) == 2 and len(model.calls) == 6
    assert retained.strip() in result["answer"] and "Volume: 46." in result["answer"]
    assert ("First dispatch. Volume: 60." if fix == "label" else "Shipments: 2.") in result["answer"]
    assert result["task"]["usage"]["tool_calls"] == 3


@pytest.mark.asyncio
async def test_repair_prose_after_expanded_table_preserves_the_table(tmp_path):
    paths, refs = [], []

    def draft(ctx):
        text = tool_text(ctx)
        refs.extend(QUERY_REF.findall(text))
        table, = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", text)
        return _write("## Question\nParcel volumes?\n## Answer\n" + table +
                      "\nShipments: {{cell:" + refs[0] + ":0:3}}.\n"
                      "Shipments: 2.\nVolume: 60.\nShipments: 1.\nVolume: 46.\n## Evidence\n" + refs[0])

    def repair(ctx):
        packet = _excerpt(ctx)
        assert "complete_draft" not in packet
        assert [item["line"] for item in packet["repair_lines"]] == [5, 6, 7, 8, 9]
        assert packet["bad_cells"][0]["index"] == 5
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return _write(header + "\nL5|Shipments: {{cell:" + refs[0] + ":0:2}}."
                      "\nL6|First day\nL7|Volume: {{cell:" + refs[0] + ":0:3}}."
                      "\nL8|Second day\nL9|Volume: {{cell:" + refs[0] + ":1:3}}.")

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "shipments"})),
             tool_step(("data.query", {"sql": "SELECT day AS period, count(*) AS shipments, "
                                              "sum(parcels) AS volume FROM shipments GROUP BY 1 ORDER BY 1"})),
             draft, repair, lambda ctx: _submit(ctx, refs)]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 10, (), focus_report_edits=True)
    result = await _run(tmp_path, model, paths)
    assert result["verified"] and "Shipments: 2." in result["answer"]
    assert "| 2025-03-01 | 2 | 60 |" in result["answer"] and "| 2025-03-02 | 1 | 46 |" in result["answer"]
    assert model.calls[3]["analysis_writes"][0]["cells_bound"] == 7
