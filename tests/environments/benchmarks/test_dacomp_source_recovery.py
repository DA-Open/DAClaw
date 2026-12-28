"""Missing scope must be supplied by the author, never inferred from a draft."""
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["supported", "insufficient", "uncorrected", "batch", "last_slot"])
async def test_scoped_query_after_uncited_draft_is_bounded(tmp_path, mode):
    refs, paths = [], []
    supported = mode in {"supported", "batch"}
    recovery = mode not in {"insufficient", "last_slot"}

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 3 and not model.calls[-1]["report_bindable"]
        assert ("Still zero citable previews" in ctx.model_dump_json()) == (mode != "last_slot")
        body = ("## Question\nUnits?\n## Answer\nObserved 83 units on 2026-01-01.\nRetain my explanation."
                "\n## Evidence\n" + refs[-1])
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        target = 58_178 if mode != "insufficient" else 23_664
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=ctx.remaining_budget.total_tokens-target-700,
                                                     output_tokens=700)})

    def request(ctx):
        assert "call data.query alone once" in ctx.model_dump_json()
        assert model.calls[-2]["analysis_writes"][0]["review"] in {"no_same_period_cell", "no_matching_value"}
        sql = ("SELECT observed AS period, units FROM sales" if supported
               else "SELECT observed, units FROM sales")
        if mode == "batch":
            return tool_step(("data.query", {"sql": sql}), ("data.query", {"sql": sql}),
                             ("artifacts.write", {"name": "analysis", "content": "premature"}))
        return tool_step(("data.query", {"sql": sql}))

    def correct(ctx):
        assert "call data.query alone once" not in ctx.model_dump_json()
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        query = [q for q in packet["queries"] if q["ref"] not in refs]
        if supported:
            fresh, = query
            assert "83" in fresh["preview"][0]
            refs.append(fresh["ref"])
            replacement = "Observed {{cell:" + fresh["id"] + ":0:2}} units on 2026-01-01."
        else:
            assert len(query) == int(mode == "uncorrected") and not any("preview" in q for q in query)
            replacement = "The available results lack an explicit scope for quoting a unit count."
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", ctx.model_dump_json())
        return tool_step(("artifacts.write", {"name": "analysis", "content": header + "\n1|" + replacement}))

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            artifacts = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            saved = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
            artifacts = {"analysis": saved[-1]}
        return result_step("Report ready.", artifacts, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": "SELECT observed FROM sales"})),
             tool_step(("data.query", {"sql": "SELECT units FROM sales"}),
                       ("data.query", {"sql": "SELECT observed, units FROM sales"})), draft]
    if recovery:
        steps.append(request)
    steps.extend([correct, submit])
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=4096), 10, ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report observed units.",
                            [("sales.csv", b"observed,units\n2026-01-01,83\n")], paths,
                            limits=Limits(max_model_calls=10, max_tool_calls=6 if mode == "last_slot" else 10,
                                          max_total_tokens=240_000))
    assert result["verified"], result["task"]["error"]
    assert "Retain my explanation." in result["answer"]
    assert ("83 units" in result["answer"]) == supported
    assert sum(s.get("tool") == "artifacts.write" for s in result["task"]["steps"]) == 2
    assert sum(s.get("tool") == "data.query" and s.get("status") == "succeeded"
               for s in result["task"]["steps"]) == 3 + int(recovery)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["bounded", "insufficient", "wrong_column"])
async def test_refused_measure_after_diagnostic_can_use_one_checked_edit(tmp_path, mode):
    paths, refs = [], []
    measure = "SELECT 'overall' AS period, CAST(avg(value) AS DECIMAL(18,6)) AS mean_reading FROM meters"
    target = 32_000 if mode == "insufficient" else 44_000

    def diagnostic(ctx):
        step = tool_step(("data.query", {"sql": "SELECT site AS period, line_number FROM meters ORDER BY site"}))
        usage = Usage(model_calls=1, input_tokens=ctx.remaining_budget.total_tokens - target - 500, output_tokens=500)
        return step.model_copy(update={"usage": usage})

    def write(content):
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def draft(ctx):
        assert model.calls[-1]["query_refusals_visible"] == 1
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 1
        return write("## Question\nMean?\n## Answer\n0.011000\n## Evidence\n" + refs[0])

    def edit(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", ctx.model_dump_json())
        assert "ambiguous_cell" in ctx.model_dump_json()
        if mode == "insufficient":
            assert "unexecuted_sql" not in packet and "call data.query alone once" not in ctx.model_dump_json()
            return write(header + "\n1|The available results do not establish the requested mean.")
        if len(packet["queries"]) == 1:
            assert packet["unexecuted_sql"] == measure
            assert not any(measure in m["content"] for m in ctx.messages if m["role"] == "system")
            # The author controls the recovery query. Repeated calls in this batch cannot run.
            return tool_step(("data.query", {"sql": measure}), ("data.query", {"sql": measure}))
        assert "unexecuted_sql" not in packet and "call data.query alone once" not in ctx.model_dump_json()
        fresh, = [q for q in packet["queries"] if q["ref"] not in refs]
        refs.append(fresh["ref"])
        assert "0.011000" in fresh["preview"][0]
        if mode == "wrong_column":
            return write(header + "\n1:1|{{cell:" + refs[0] + ":0:2}}")
        return write(header + "\n1|{{cell:" + fresh["id"] + ":0:2}}")

    def submit(ctx):
        notices = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notices:
            artifacts = json.JSONDecoder().raw_decode(notices[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ids = re.findall(r"(?:wrote artifact 'analysis' as |\{\{revise:)(art_[a-f0-9]+)", ctx.model_dump_json())
            artifacts = {"analysis": ids[-1]}
        return result_step("Report ready.", artifacts, refs)

    script = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "meters"})),
              diagnostic, tool_step(("data.query", {"sql": measure})), draft, edit]
    if mode != "insufficient":
        script.append(edit)
    script.append(submit)
    model = RecordingModel(ScriptedModelAdapter(script, max_output_tokens=8192), 7, (), focus_report_edits=True)
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root, model, "Return only the mean reading with six decimals.",
                            [("meters.csv", b"site,line_number,value\nA,13,0.012\nB,31,0.010\n")], paths,
                            limits=Limits(max_model_calls=7, max_tool_calls=12, max_total_tokens=240_000))
    assert sum(t["tool"] == "data.query" for t in result["tool_results"]) == (1 if mode == "insufficient" else 2)
    assert result["verified"] == (mode != "wrong_column")
    if mode == "wrong_column":
        assert model.calls[5]["analysis_writes"][0]["rejected"] == "revision_point_mismatch"
        assert sum(t["tool"] == "artifacts.write" for t in result["tool_results"]) == 1
    if mode == "bounded":
        assert result["answer"] == "0.011000"
