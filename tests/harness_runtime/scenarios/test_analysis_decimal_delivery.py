"""Precision is a presentation choice, never a tolerance on submitted numbers."""
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness.dialogue_presentation import analysis_text
from harness.results.checkers.analysis_artifacts import bind_markdown
from harness.results.checkers.analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import _fixed, requested_places
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result


@pytest.mark.parametrize(("request_text", "places"), [
    ("按编号列出，保留四位小数。", 4), ("保留小数点后 3 位。", 3),
    ("Round to two decimal places.", 2), ("Show totals with 0 decimal places.", 0),
    ("Keep full precision.", None), ("不要保留两位小数", None),
    ("Do not round to 4 decimal places.", None), ("最多保留2位小数", None),
    ("不需要保留四位小数", None), ("仅价格保留两位小数", None),
    ("Show up to 3 decimal places", None), ("保留四位小数左右", None),
    ("保留 19 位小数", None), ("甲保留2位小数，乙保留4位小数。", None),
    ("Round to 3 decimal places and show 2 significant figures.", None),
])
def test_only_an_explicit_fixed_precision_can_trigger_formatting(request_text, places):
    assert requested_places(request_text) == places


def test_fixed_display_uses_decimal_ties_and_keeps_zeros():
    with localcontext(rounding=ROUND_HALF_EVEN):
        assert _fixed("1.005", 2) == "1.01"
        assert _fixed("-1.005", 2) == "-1.01"
        assert _fixed("-4.1E-9", 4) == "0.0000"
        assert _fixed("0.349995", 4) == "0.3500"
        assert _fixed("9007199254740993.5", 0) == "9007199254740994"


@pytest.mark.asyncio
async def test_fixed_places_do_not_authorize_other_claims():
    record = SimpleNamespace(columns=["period", "reading"], series_numeric_columns=["reading"], csv_ref="csv")
    table = QueryTable("query", record, [["2025-02", "0.24361"], ["2025-03", "0.24362"]])
    evidence = SimpleNamespace(task=SimpleNamespace(goal="保留四位小数。"), table=AsyncMock(return_value=table),
                               valid_query_tables=AsyncMock(return_value=[table]), use_columns=Mock())
    cell = outlet("reading", table.ref, "reading", 0, "2025-02")
    ref = NumberReference(**cell)
    template = "## Answer\n2025-02 {{reading}}\n"
    for claim, reason in [
        (annotated("0.2436", cell), "rounding_difference"),
        (annotated("0.24361", cell | {"row": 1, "period": "2025-03"}), "value_mismatch"),
        (annotated("24.361%", cell), "percentage_scale"),
        (annotated("0.25", cell), "value_mismatch"),
        (annotated("0.2436", cell | {"places": 4}), "invalid_reference"),
    ]:
        # A genuine placeholder alongside a manual claim cannot authorize rounding the latter.
        with pytest.raises(AnalysisEvidenceError, match=reason):
            await bind_markdown(evidence, template + claim, [ref])
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await bind_markdown(evidence, template.replace("2025-02", "2025-03"), [ref])
    with pytest.raises(AnalysisEvidenceError, match="reference_period"):
        await bind_markdown(evidence, template, [ref.model_copy(update={"row": 1})])
    for fragment in ("{{reading}}%", "**{{reading}}**％", "百分之{{reading}}", "{{reading}}0", "{{reading}}e2"):
        with pytest.raises(AnalysisEvidenceError, match="placeholder_binding"):
            await bind_markdown(evidence, "## Answer\n" + fragment, [ref])
    evidence.valid_query_tables.assert_not_awaited()
    table.rows[0][1] = "24.361%"
    with pytest.raises(AnalysisEvidenceError, match="non_numeric_cell"):
        await bind_markdown(evidence, template, [ref])
    table.rows[0][1] = "2025"
    assert "2025<!--" in await bind_markdown(evidence, template, [ref])
    table.rows[0][1] = "0.24361"
    evidence.task.goal = "Report readings."
    assert "0.24361<!--" in await bind_markdown(evidence, template, [ref])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["repair", "tampered", "forged"])
async def test_worker_rechecks_the_selected_write_and_keeps_source_precision(tmp_path, mode, monkeypatch):
    model = ScriptedModelAdapter()
    repos = InMemoryRepositories()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    put = system.artifacts.put

    async def alter_row(artifact):
        if artifact.name == "analysis":
            # Both rows round to the same display string. An output-only check would miss this swap.
            assert b'"row":0' in artifact.content
            artifact = artifact.model_copy(update={"content": artifact.content.replace(b'"row":0', b'"row":1')})
        return await put(artifact)

    if mode == "tampered":
        monkeypatch.setattr(system.artifacts, "put", alter_row)
    if mode == "forged":
        original = AnalysisEvidence.tool_args

        async def forged_args(reader, action):
            args = await original(reader, action)
            if action.tool == "artifacts.write":
                args["number_refs"][0]["row"] = 1
            return args

        monkeypatch.setattr(AnalysisEvidence, "tool_args", forged_args)

    async with system.lifespan(), clients(system) as (api, _, _peer):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        source = await response_json(api.post(f"/conversations/{cid}/attachments",
            params={"filename": "readings.csv"}, headers={"Idempotency-Key": "readings"},
            content=b"site,reading\nEast,1.200041\nWest,1.200039\n"))
        path = (await system.dialogue.store.lookup("attachments", source["id"]))["logical"]
        turn = await response_json(send(api, cid, "报告东区读数，保留四位小数。", "fixed", attachment_ids=[source["id"]]))

        def write(ctx, structured):
            ref, = query_refs(ctx)
            rows = query_rows(ctx, ref)
            binding = outlet("east", ref, "reading", 0, rows[0][1])
            if not structured:
                value = format(Decimal(rows[0][2]), ".4f")
                return tool_step(draft(annotated(value, binding), ref))
            if mode == "repair":
                hint, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
                assert "rounding_difference" in hint and "artifacts.write" in hint and "number_refs" in hint
                assert "1.200" not in hint
            return tool_step(draft("East **{{east}}**", ref, number_refs=[binding]))

        def submit(ctx):
            return result(ctx, "recompute")

        model._script.extend([tool_step(("data.connect", {"path": path, "name": "readings"})),
                              tool_step(("data.query", {"sql": "SELECT site, 'current' AS period, reading "
                                                               "FROM readings ORDER BY site"}))])
        if mode == "repair":
            model._script.extend([lambda ctx: write(ctx, False), submit])
        model._script.extend([lambda ctx: write(ctx, True), submit])
        if mode != "repair":
            model._script.append(submit)
        done = await system.worker().run_once()
        assert done.task_id == turn["task_id"]
        verdict, = await repos.verifications.list_for_task(done.task_id)
        numbers, = [check for check in verdict.checks if check.id == "report_numbers"]
        if mode != "repair":
            detail = "differs from its verified query cells" if mode == "tampered" else "do not match the receipt"
            assert done.status == "failed" and detail in numbers.detail
            return
        assert done.status == "succeeded", done.error
        task = await repos.tasks.get(ACTOR.scope_id, done.task_id)
        assert task.usage.model_calls == 6 and task.usage.tool_calls == 4
        ref, = numbers.evidence_refs
        record = await response_json(api.get(f"/artifacts/{ref}"))
        csv = (await api.get(f"/artifacts/{record['csv_ref']}")).raise_for_status()
        assert "East,current,1.200041" in csv.text
        text = (await system.artifacts.read(task.result_ref, ACTOR)).content.decode()
        assert analysis_text(text) == "East **1.2000**"
