"""Keep the complete export available while the author corrects unsupported prose."""
import json
import re

import pytest

from harness.contracts import Limits, RunLane
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product import data_delivery, product
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF
from environments.benchmarks.harness_product.session import product_session


@pytest.mark.asyncio
@pytest.mark.parametrize("repair,budget,prefix,padding,invalid", [
    (True, 92_000, 15_100, 0, False), (False, 92_000, 15_100, 0, False),
    (True, 56_300, 2_300, 450, False),  # the failed draft and receipt do not fit the optional compressed view
    (True, 92_000, 0, 0, True),
])
async def test_export_after_uncitable_preview(tmp_path, repair, budget, prefix, padding, invalid):
    limits = Limits(max_model_calls=6 + int(invalid), max_tool_calls=5, max_total_tokens=budget, timeout_sec=600)
    chosen, receipts = [], []
    goal = ("Export the parcel counts by depot in output.csv with full_csv=true. Mention missing weights.\n"
            'CSV output schema: {"columns":["depot","parcels"]}')
    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    path = runtime / "workspace" / "shipments.csv"

    def write(answer):
        content = f"## Question\nParcels?\n## Answer\nWeights unavailable.\n{answer}\n## Evidence\n{chosen[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def bad_cell(ctx):
        chosen.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(chosen) == 1
        return write("Rows remain unreviewed. " * padding + "East: {{cell:" + chosen[0] + ":0:2}}")

    def unsupported(ctx):
        assert chosen[0] in tool_text(ctx)
        receipts.extend(m["content"] for m in ctx.messages if m.get("is_error"))
        return write("East: 37\n\nInvoice pending." if invalid else "East: 37")

    def wrong_edit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        revision = "{{revise:" + ref + "}}\n1|discarded\nprivate\n0|private\n5|private\n\n04|private"
        return tool_step(("artifacts.write", {"name": "analysis", "content": revision}))

    def fix_or_submit(ctx):
        feedback = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_feedback"]
        if not feedback:
            return submit(ctx)
        assert "no_same_period_cell" in feedback[-1] and "line 2" in feedback[-1]
        assert chosen[0] in tool_text(ctx)
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        assert "{{revise:" + ref + "}}" in feedback[-1]
        assert ("N=1..4 " if invalid else "N=1..2 ") in feedback[-1]
        if invalid:
            reason = [m["content"] for m in ctx.messages if m.get("is_error")][-1]
            assert "missing | at 2,5" in reason and "invalid N at 3,6" in reason and "N out of range at 4" in reason
            assert "private" not in reason
        revision = "{{revise:" + ref + "}}\n2|" + ("See the depot counts in the export." if repair else "East: 38")
        return tool_step(("artifacts.write", {"name": "analysis", "content": revision}))

    def submit(ctx):
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            refs = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            refs = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]}
        return result_step("Export prepared.", refs, chosen)

    # Simulate a long exploration before the final export, charging each actual input view.
    steps = [tool_step(("data.connect", {"name": "shipments", "path": str(path)}), text="old " * prefix),
             tool_step(("data.query", {"sql": "SELECT depot, parcels FROM shipments ORDER BY depot",
                                      "full_csv": True})), bad_cell, unsupported, fix_or_submit, submit]
    if invalid:
        steps.insert(4, wrong_edit)
    model = product.RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), limits.max_model_calls, ())
    model.reserve_long_drafts()
    async with product_session(runtime, model, limits=limits) as (system, api, _):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"depot,parcels\nWest,18\nEast,37\n")
        request = {"goal": goal, "input_refs": [f"file:{path}"], "capability_ref": "data_analysis@5",
                   "prefer_background": True, "limits": limits.model_dump(mode="json"),
                   "acceptance": {"required_artifacts": ["analysis"], "checks": [
                       {"id": k} for k in ("analysis_time_evidence", "chart_provenance", "report_numbers")]}}
        (await api.post("/tasks", json=request, headers={"Idempotency-Key": "export"})).raise_for_status()
        report = await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await product.record_task(api, system, report)
        writes = [w for c in model.calls for w in c.get("analysis_writes", [])]
        assert task["usage"]["total_tokens"] <= limits.max_total_tokens
        assert writes[0]["rejected"] == "cell_preview"
        assert writes[1]["review"] == "no_same_period_cell" and writes[-1]["revision_lines"] == 1
        if invalid:
            assert not writes[2]["saved"] and writes[2]["rejected"] == "revision_line"
            assert "missing | at 2,5" in writes[2]["invalid_edit_rows"] and "private" not in str(writes[2])
        assert receipts and "no bindable preview" in receipts[0]
        if repair:
            receipt = await data_delivery.export_table(api, task, tmp_path)
            assert receipt["query_ref"] == chosen[0]
            assert (tmp_path / "output.csv").read_text() == "depot,parcels\nEast,37\nWest,18\n"
            report = (await api.get(f"/artifacts/{task['result_ref']}")).raise_for_status().text
            assert "Weights unavailable." in report and "See the depot counts" in report
        else:
            assert task["error"]["code"] == "verification_failed"
            assert any(c["id"] == "report_numbers" and c["status"] == "failed"
                       for c in task["verification"][-1]["checks"])
            with pytest.raises(data_delivery.TableExportUnavailable):
                await data_delivery.export_table(api, task, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [True, False])
async def test_repeated_csv_refusals_keep_latest_and_all_choices(tmp_path, fault):
    from harness.contracts import Usage
    limits = Limits(max_model_calls=11, max_tool_calls=14, max_total_tokens=240_000, timeout_sec=600)
    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    path = runtime / "workspace" / "fuel.csv"
    goal = ("Use the attached fuel log. " * 235 + 'List fuel deliveries in ascending date order. Mention missing invoices. Use full_csv=true.\n'
            'CSV output schema: {"columns":["period","litres"]}')
    candidates = []
    seen = []

    def write(answer):
        content = f"## Question\nFuel deliveries?\n## Answer\nInvoices unavailable.\n{answer}\n## Evidence\n{candidates[0]}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def refuse(ctx):
        if not candidates:
            candidates.extend(QUERY_REF.findall(tool_text(ctx)))
            assert len(candidates) == 2
        attempt = len(seen)
        seen.append(ctx)
        heading = "Earlier draft. " * 930 if not attempt else "Latest draft. " * 220
        bad = "{{cell:" + candidates[0] + ":440:2}}"
        action = write(heading + bad)
        # Simulate long earlier work and the cost of two separate rejected writes.
        cost = ctx.remaining_budget.total_tokens - (56_000 if not attempt else 38_000)
        return action.model_copy(update={"usage": Usage(model_calls=1, input_tokens=cost - 1000, output_tokens=1000)})

    def replace(ctx):
        seen.append(ctx)
        return write("Delivered: 82376" if fault else "See the exported log.")

    def finish(ctx):
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            refs = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            refs = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]}
        return result_step("Export ready.", refs, candidates[:1])

    def amend(ctx):
        feedback = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_feedback"]
        if not feedback:
            return finish(ctx)
        assert "ambiguous_cell" in feedback[-1]
        assert all(ref in tool_text(ctx) for ref in candidates)
        return write("See the exported log.")

    sql = "SELECT period, litres FROM fuel ORDER BY period"
    steps = [tool_step(("data.connect", {"name": "fuel", "path": str(path)}), text="old " * 8_270),
             tool_step(("data.query", {"sql": sql, "full_csv": True})),
             tool_step(("data.query", {"sql": sql + " DESC", "full_csv": True})),
             refuse, refuse, replace, amend, finish]
    model = product.RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192, output_tokens=1800), limits.max_model_calls, ())
    model.reserve_long_drafts()
    async with product_session(runtime, model, limits=limits) as (system, api, _):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"period,litres\n2026-01-02,82376\n2026-01-01,82376\n")
        request = {"goal": goal, "input_refs": [f"file:{path}"], "capability_ref": "data_analysis@5",
                   "prefer_background": True, "limits": limits.model_dump(mode="json"),
                   "acceptance": {"required_artifacts": ["analysis"], "checks": [
                       {"id": k} for k in ("analysis_time_evidence", "chart_provenance", "report_numbers")]}}
        (await api.post("/tasks", json=request, headers={"Idempotency-Key": "fuel"})).raise_for_status()
        report = await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await product.record_task(api, system, report)
        writes = [w for c in model.calls for w in c.get("analysis_writes", [])]
        assert task["usage"]["total_tokens"] <= limits.max_total_tokens
        assert [w.get("rejected") for w in writes[:2]] == ["cell_preview"] * 2
        assert len(seen) == 3
        final = seen[-1]
        assert all(ref in tool_text(final) for ref in candidates) and goal in final.goal
        assert "Latest draft." in final.model_dump_json() and any(m.get("is_error") for m in final.messages)
        assert "Earlier draft." not in final.model_dump_json()
        assert writes[2]["review"] == ("ambiguous_cell" if fault else "no_issue")
        assert len(model.calls) == (8 if fault else 7)
        receipt = await data_delivery.export_table(api, task, tmp_path)
        assert receipt["query_ref"] == candidates[0]
        assert (tmp_path / "output.csv").read_text() == "period,litres\n2026-01-01,82376\n2026-01-02,82376\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "recover", "unsupported", "ample", "all_required", "one_tool", "paired_csv", "paired_csv_unsupported",
    "dense", "dense_unsupported", "dense_saved", "dense_saved_unsupported", "dense_saved_last",
])
async def test_csv_revision_window(tmp_path, scenario):
    from harness.contracts import Usage
    from harness.runtime import context_sizes
    from harness.runtime.models.base import ModelError

    retry = scenario in ("recover", "unsupported")
    dense = scenario.startswith("dense")
    paired = scenario.startswith("paired_csv")
    saved = scenario.startswith("dense_saved")
    final_pair = scenario == "dense_saved_last"
    limits = Limits(max_model_calls=6 if final_pair else 10,
                    max_tool_calls=5 if scenario == "one_tool" or saved else 9,
                    max_total_tokens=240_000, timeout_sec=600)
    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    path = runtime / "workspace" / "stock.csv"
    goal = "List quantities by site. Export the result to output.csv. Mention missing returns."
    refs, edits = [], []
    old = "old " * (0 if scenario == "all_required" else 14_500 if paired else 9000)
    retained = "kept " * (15000 if scenario == "all_required" else 7550)
    if dense:
        old, retained = "", "Sites are not transactions."

    def receipts(ctx):
        sources = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_report_sources"]
        return "\n".join(r["content"] for group in sources for r in group if r["name"] == "data.query") or tool_text(ctx)

    def write(answer, extra=""):
        content = f"## Question\nStock?\n## Answer\nNo returns file.\n{answer}\n## Evidence\n{refs[-1]}{extra}"
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(receipts(ctx)))
        assert len(refs) == 2
        # Model a long earlier exploration. Charge all later inputs at the actual view size.
        left = 37_225 if paired else 130_000 if scenario == "ample" else 58_524
        if dense:
            left = 33_000
        spent = ctx.remaining_budget.total_tokens - left
        extra = ""
        if paired:
            preview, _ = re.findall(r"^csv_ref \(result CSV\): (art_[a-f0-9]{32})$", tool_text(ctx), re.M)
            extra = f"\nSource preview CSV: {preview}"
        return write("East: 78", extra).model_copy(update={
            "usage": Usage(model_calls=1, input_tokens=spent - 1200, output_tokens=1200)})

    def amend(ctx):
        if [spec.name for spec in ctx.tool_specs] == ["submit_result"]:
            return submit(ctx)
        assert goal == ctx.messages[1]["content"]
        assert QUERY_REF.findall(receipts(ctx)) == refs
        if dense:
            assert "private work" not in ctx.model_dump_json() and retained in ctx.model_dump_json()
            assert "ORDER BY site" in ctx.model_dump_json() and "East" in receipts(ctx)
            assert context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens < 20_000
        assert "no_same_period_cell" in tool_text(ctx) and "East: 78" in ctx.model_dump_json()
        assert [c["id"] for m in ctx.messages for c in m.get("tool_calls", ())] == [
            m["tool_call_id"] for m in ctx.messages if m["role"] == "tool"]
        edits.append(ctx)
        if saved:
            # An invalid replacement of a saved draft must not waste the final write.
            assert ctx.remaining_budget.tool_calls == 1
            if len(edits) == 1:
                return write("West: 79")
            assert "Draft not saved" in tool_text(ctx) and "West: 79" in ctx.model_dump_json()
            assert len(re.findall(r"wrote artifact 'analysis'", tool_text(ctx))) == 1
            return write("West: 89" if scenario.endswith("unsupported") else "See the exported quantities.")
        if retry and len(edits) == 1:
            size = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
            raise ModelError("no action", retryable=True,
                             usage=Usage(model_calls=1, input_tokens=size, output_tokens=4096))
        if retry:
            notice = next(m["content"] for m in reversed(ctx.messages) if "last response reached" in m["content"])
            assert "saved draft" in notice and "line edit" in notice and "## Question" not in notice
            hint = next(m["content"] for m in reversed(ctx.messages) if m.get("kind") == "analysis_draft_feedback")
            assert "2|" in hint and "No bindable preview" in hint
            ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", hint)
            answer = "East: 79" if scenario.endswith("unsupported") else "See the exported quantities."
            return tool_step(("artifacts.write", {"name": "analysis", "content": "{{revise:" + ref + "}}\n2|" + answer}))
        return write("East: 79" if scenario.endswith("unsupported") else "See the exported quantities.")

    def submit(ctx):
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            saved = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            saved = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]}
        return result_step("Export ready.", saved, refs[-1:])

    steps = [tool_step(("data.connect", {"name": "stock", "path": str(path)}), text=old),
             tool_step(("data.query", {"sql": "SELECT site, units FROM stock"})),
             tool_step(("data.query", {"sql": "SELECT site, units FROM stock ORDER BY site",
                                      "full_csv": True}), text=retained), draft, amend]
    if dense:
        # Full SQL and both receipts fit. Replaying spent reasoning displaces the correction.
        steps[2] = steps[2].model_copy(update={
            "message": dict(steps[2].message, reasoning="private work " * 7200)})
    if retry or (saved and not final_pair):
        steps.append(amend)
    steps.append(submit)
    model = product.RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=4096), limits.max_model_calls, ())
    async with product_session(runtime, model, limits=limits) as (system, api, _):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"site,units\nWest,11\nEast,48\n")
        request = {"goal": goal, "input_refs": [f"file:{path}"], "capability_ref": "data_analysis@5",
                   "prefer_background": True, "limits": limits.model_dump(mode="json"),
                   "acceptance": {"required_artifacts": ["analysis"], "checks": [
                       {"id": k} for k in ("analysis_time_evidence", "chart_provenance", "report_numbers")]}}
        submitted = (await api.post("/tasks", json=request, headers={"Idempotency-Key": "stock"})).raise_for_status()
        worker = system.worker(lanes=[RunLane.BACKGROUND])
        report = await product.run_with_request(worker, submitted.json()["task_id"], goal)
        task = await product.record_task(api, system, report)
        if not saved:
            assert model.calls[3]["csv_checks"]["candidate"] == 1
        else:
            assert refs and model.calls[3]["draft_compressed"]
        assert len(edits) == 1 + int(retry or (saved and not final_pair)), [(c["remaining"]["total_tokens"], len(c["tools"])) for c in model.calls]
        assert model.calls[4]["draft_compressed"] is (retry or paired or dense)
        assert task["usage"]["total_tokens"] <= limits.max_total_tokens
        if saved:
            assert task["usage"]["tool_calls"] == 5
            assert len(model.calls) == (6 if final_pair else 7)
        if scenario.endswith("unsupported") or final_pair:
            assert task["error"]["code"] == "verification_failed"
            with pytest.raises(data_delivery.TableExportUnavailable):
                await data_delivery.export_table(api, task, tmp_path)
        else:
            export = await data_delivery.export_table(api, task, tmp_path)
            assert export["query_ref"] == refs[-1]
            assert (tmp_path / "output.csv").read_text() == "site,units\nEast,48\nWest,11\n"
            report = (await api.get(f"/artifacts/{task['result_ref']}")).raise_for_status().text
            assert "No returns file." in report and "See the exported quantities." in report


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "line", "outside", "ineligible", "unsupported", "saved_replacement", "saved_replacement_original",
    "saved_replacement_unsupported", "saved_replacement_stale",
])
async def test_csv_pending_repair(tmp_path, case):
    from harness.contracts import Usage

    saved = case.startswith("saved_replacement")
    limits = Limits(max_model_calls=10, max_tool_calls=5 + int(saved), max_total_tokens=180_000, timeout_sec=600)
    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    path = runtime / "workspace" / "parcels.csv"
    goal = "List deliveries by day. Save the results to output.csv. State missing invoices."
    refs = []
    outside = case == "outside"

    def write(content):
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def original(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        marker = json.dumps(dict(label="parcels", query_ref=ref, row=0, column="parcels", period="2026-08-01"))
        text = "## Question\nDeliveries?\n## Answer\nInvoices not supplied.\n"
        action = write(text + "2026-08-01: 18372<!-- da-ref: " + marker + " -->\n## Evidence\n" + ref)
        return action.model_copy(update={"usage": Usage(
            model_calls=1, input_tokens=ctx.remaining_budget.total_tokens - 78_166 - 3308, output_tokens=3308)})

    def draft(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        refs.append(ref)
        if saved:
            assert "reference_period_column" in tool_text(ctx)
        token = "{{cell:" + ref + (":7:2}}" if outside else ":0:2}}")
        text = "## Question\nDeliveries?\n## Answer\nInvoices unavailable.\n"
        text += "Opening day: " + token + "\nClosing day: " + token + "\n## Evidence\n" + ref
        action = write(text)
        if saved:
            return action.model_copy(update={"usage": Usage(model_calls=1, input_tokens=24941, output_tokens=3458)})
        if case != "line":
            return action
        # Reproduce the remaining budget after a failed write during long exploration.
        return action.model_copy(update={"usage": Usage(
            model_calls=1, input_tokens=ctx.remaining_budget.total_tokens - 59_020 - 3500, output_tokens=3500)})

    def amend(ctx):
        refusal = [m["content"] for m in ctx.messages if m.get("is_error")][-1]
        assert ("wrote artifact" in tool_text(ctx)) == saved
        if saved:
            assert ctx.remaining_budget.total_tokens == 49_767 and ctx.remaining_budget.tool_calls == 3
        assert ("available rows are 0-1" if outside else "no bindable preview") in refusal
        if case == "ineligible":
            assert "{{repair:" not in refusal
            return write("{{repair:ffffffffffffffff}}\nL2|See file.")
        assert "Invoices unavailable." not in refusal and "48219" not in refusal
        header, = re.findall(r"\{\{repair:[0-9a-f]{16}\}\}", refusal)
        assert "2, 3" in refusal
        if case in ("saved_replacement_original", "saved_replacement_stale"):
            base, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
            if case.endswith("_stale"):
                base = refs[0]
            return write("{{revise:" + base + "}}\n2|See exported quantities.")
        if outside:
            return write(header + "\n1|{{cell:" + refs[0] + ":7:2}}\n2|{{cell:" + refs[0] + ":1:2}}")
        last = "Last day: 299." if case.endswith("unsupported") else "Last day included."
        return write(header + "\nL2|First day included.\nL3|" + last)

    def submit(ctx):
        ids = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Export prepared.", {"analysis": ids[-1]} if ids else {}, refs)

    sql = "SELECT day" + (" AS period" if outside else "") + ", parcels FROM parcels ORDER BY day"
    steps = [tool_step(("data.connect", {"name": "parcels", "path": str(path)}), text="old " * 13600),
             tool_step(("data.query", {"sql": sql, "full_csv": case != "ineligible"})), draft, amend, submit]
    if saved:
        steps.insert(2, original)
    adapter = ScriptedModelAdapter(steps, max_output_tokens=4096 if saved else 8192)
    model = product.RecordingModel(adapter, limits.max_model_calls, ())
    if not saved:
        model.reserve_long_drafts()
    async with product_session(runtime, model, limits=limits) as (system, api, _):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"day,parcels\n2026-08-02,48219\n2026-08-01,18372\n")
        request = {"goal": goal, "input_refs": [f"file:{path}"], "capability_ref": "data_analysis@5",
                   "prefer_background": True, "limits": limits.model_dump(mode="json"),
                   "acceptance": {"required_artifacts": ["analysis"], "checks": [
                       {"id": k} for k in ("analysis_time_evidence", "chart_provenance", "report_numbers")]}}
        submitted = (await api.post("/tasks", json=request, headers={"Idempotency-Key": "parcels"})).raise_for_status()
        worker = system.worker(lanes=[RunLane.BACKGROUND])
        report = await product.run_with_request(worker, submitted.json()["task_id"], goal)
        task = await product.record_task(api, system, report)
        writes = [w for c in model.calls for w in c.get("analysis_writes", [])]
        if saved:
            assert writes[0]["saved"] and writes[0]["review"] == "reference_period_column"
            writes = writes[1:]
        assert writes[0]["rejected"] == "cell_preview" and not writes[0]["saved"]
        assert len(writes) == 2 and task["usage"]["total_tokens"] <= limits.max_total_tokens
        if case in ("line", "saved_replacement", "saved_replacement_original"):
            assert model.calls[3 + int(saved)]["draft_compressed"]
            export = await data_delivery.export_table(api, task, tmp_path)
            assert export["query_ref"] == refs[0]
            assert (tmp_path / "output.csv").read_text() == "day,parcels\n2026-08-01,18372\n2026-08-02,48219\n"
            body = (await api.get(f"/artifacts/{task['result_ref']}")).raise_for_status().text
            if case == "saved_replacement_original":
                assert "Invoices not supplied.\nSee exported quantities." in body
            else:
                assert "Invoices unavailable.\nFirst day included.\nLast day included." in body
        else:
            if case.endswith("unsupported"):
                assert writes[1]["saved"] and writes[1]["review"] == "no_same_period_cell"
                assert task["error"]["code"] == "verification_failed"
            elif case == "saved_replacement_stale":
                assert not writes[1]["saved"] and writes[1]["rejected"] == "revision_base"
            else:
                assert not writes[1]["saved"]
                assert writes[1]["rejected"] == ("cell_preview" if outside else "repair_base")
            with pytest.raises(data_delivery.TableExportUnavailable):
                await data_delivery.export_table(api, task, tmp_path)
