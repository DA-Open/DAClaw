"""Under pressure, a first usable result can replace one optional revision."""
import re

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("slots,unmarked", [(8, False), (12, False), (8, True)])
async def test_last_measure_keeps_preview_write_and_submission(tmp_path, slots, unmarked):
    bound, refs = [], []
    limits = Limits(max_model_calls=7, max_tool_calls=slots, max_total_tokens=240_000, timeout_sec=600)
    data = "site,minutes\n" + "".join(f"Clinic_{i:02},{i}\n" for i in range(40))

    def query(sql):
        return "data.query", {"sql": sql, "limit": 40}

    def measure(ctx):
        assert ctx.remaining_budget.model_calls == 3
        assert any("One final data.query" in m["content"] for m in ctx.messages
                   if m.get("kind") == "budget_reminder")
        assert "Clinic_39" in tool_text(ctx)
        return tool_step(query("SELECT 'all' AS period, sum(minutes) AS wait_minutes FROM visits"),
                         query("SELECT * FROM visits"))

    def write(ctx):
        assert "Stop querying" in tool_text(ctx)
        assert sum(m.get("kind") == "report_bindable" for m in ctx.messages) == 1
        refs.append(QUERY_REF.findall(tool_text(ctx))[-1])
        amount = "9000" if unmarked else "{{cell:" + refs[0] + ":0:2}}"
        text = f"## Question\nTotal wait?\n## Answer\n{amount}\n## Evidence\n{refs[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Analysis ready.", {"analysis": ref}, refs)

    script = [
        lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "visits"})),
        tool_step(query("SELECT site, minutes FROM visits ORDER BY site"),
                  query("SELECT site FROM visits LIMIT 1"), query("SELECT minutes FROM visits LIMIT 1")),
        tool_step(query("SELECT site FROM visits WHERE minutes = 3")),
        tool_step(query("SELECT site FROM visits WHERE minutes = 5")),
        measure, write, submit,
    ]
    model = RecordingModel(ScriptedModelAdapter(script, max_output_tokens=8192), 7, (), focus_report_edits=True)
    root = tmp_path / "runtime"
    root.mkdir()
    record = await _project(root.resolve(), model, "Total wait in minutes across clinics?",
                            [("visits.csv", data.encode())], bound, limits=limits)
    task = record["task"]
    assert task["usage"]["model_calls"] == 7 and task["usage"]["tool_calls"] == 8
    assert task["usage"]["total_tokens"] <= limits.max_total_tokens
    assert model.calls[5]["query_refusals_visible"] == 1
    assert [m["tool"] for m in record["tool_results"]][-2:] == ["data.query", "artifacts.write"]
    if unmarked:
        assert not record["verified"] and task["verification"][0]["checks"][-1]["id"] == "report_numbers"
    else:
        assert record["verified"] and record["answer"] == str(sum(range(40)))


@pytest.mark.asyncio
async def test_failed_query_after_coverage_keeps_a_checked_revision(tmp_path):
    bound, refs = [], []
    limits = Limits(max_model_calls=8, max_tool_calls=7, max_total_tokens=180_000, timeout_sec=600)

    def query(sql):
        return tool_step(("data.query", {"sql": sql}))

    def recover(ctx):
        assert ctx.remaining_budget.tool_calls == 3 and "Binder Error" in tool_text(ctx)
        assert any("One final data.query" in m["content"] for m in ctx.messages if m.get("kind") == "budget_reminder")
        return tool_step(("data.query", {"sql": "SELECT 'all' AS period, sum(units) AS shipped FROM stock"}),
                         ("artifacts.read", {"artifact_id": QUERY_REF.findall(tool_text(ctx))[0]}))

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def draft(ctx):
        refs.append(QUERY_REF.findall(tool_text(ctx))[-1])
        assert ctx.remaining_budget.tool_calls == 2
        assert "Review the final query receipt" in tool_text(ctx)
        return write("## Question\nShipped?\n## Answer\n9900\n## Evidence\n" + refs[0])

    def fix(ctx):
        assert ctx.remaining_budget.tool_calls == 1
        note, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_feedback"]
        header, = re.findall(r"\{\{revise:art_[a-f0-9]+\}\}", note)
        return write(header + "\n1|{{cell:" + refs[0] + ":0:2}}")

    def submit(ctx):
        ref = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]
        return result_step("Analysis ready.", {"analysis": ref}, refs)

    script = [
        lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "stock"})),
        query("SELECT site FROM stock LIMIT 1"),
        query("SELECT site AS period, count(*) AS entries FROM stock GROUP BY site"),
        query("SELECT 'all' AS period, sum(qty) AS shipped FROM stock"),
        recover, draft, fix, submit,
    ]
    model = RecordingModel(ScriptedModelAdapter(script, max_output_tokens=4096), 8, (), focus_report_edits=True)
    root = tmp_path / "runtime"
    root.mkdir()
    record = await _project(root.resolve(), model, "Total shipped units?",
                            [("shipments.csv", b"site,units\nWest,31\nEast,26\n")], bound, limits=limits)
    assert record["verified"] and record["answer"] == "57", record["task"]["error"]
    assert model.calls[5]["analysis_writes"][0]["review"] != "no_issue"
    assert model.calls[6]["analysis_writes"][0]["revision_lines"] == 1
    # No tool slot remains for another edit, so check the final verdict itself.
    verdict, = record["task"]["verification"]
    assert verdict["status"] == "passed" and all(c["status"] == "passed" for c in verdict["checks"])
    assert verdict["result_ref"] == record["tool_results"][-1]["result"]["artifact_refs"][0]
    assert record["task"]["usage"]["model_calls"] == 8 and record["task"]["usage"]["tool_calls"] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["identifiers", "unscoped", "text"])
async def test_last_query_for_ordered_entries(tmp_path, kind):
    bound, refs, notices = [], [], []
    limits = Limits(max_model_calls=7, max_tool_calls=8, max_total_tokens=240_000)
    ordered = "East, West" if kind == "text" else "6231, 1078"

    def query(columns):
        return "data.query", {"sql": f"SELECT {columns} FROM depots ORDER BY site"}

    def project(ctx):
        notices.extend(m["content"] for m in ctx.messages if m.get("kind") == "budget_reminder"
                       and "One final data.query" in m["content"])
        columns = {"identifiers": "site AS period, depot_id", "unscoped": "depot_id", "text": "site"}
        return tool_step(query(columns[kind]))

    def write(ctx):
        refs.append(QUERY_REF.findall(tool_text(ctx))[-1])
        answer = ordered
        if kind == "identifiers":
            answer = ", ".join("{{cell:" + refs[0] + f":{row}:2" + "}}" for row in (0, 1))
        body = f"## Question\nDepots?\n## Answer\n{answer}\n## Evidence\n{refs[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("List ready.", {"analysis": ref}, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "depots"})),
             tool_step(query("site"), query("depot_id"), query("site, depot_id")),
             tool_step(query("site")), tool_step(query("depot_id")), project, write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps), 7, (), focus_report_edits=True)
    root = tmp_path / "runtime"
    root.mkdir()
    goal = "List " + ("site names" if kind == "text" else "depot IDs") + " in ascending site order."
    record = await _project(root.resolve(), model, goal, [("depots.csv", b"site,depot_id\nWest,1078\nEast,6231\n")],
                            bound, limits=limits)
    if kind == "unscoped":
        assert not record["verified"] and record["task"]["verification"][0]["checks"][-1]["id"] == "report_numbers"
    else:
        assert record["verified"] and record["answer"] == ordered
    notice, = notices
    assert "AS period" in notice and "numeric IDs" in notice and "separate numeric" in notice
    assert "text-only" in notice and "requested order" in notice
