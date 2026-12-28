"""Fixed-display recovery must use an authorized cell and the selected original write."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.contracts import TaskStatus, canonical_hash
from harness.results.artifacts import FileArtifactStore
from harness.results.checkers.analysis_artifacts import FixedDraft
from harness.results.checkers.analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, QueryTable
from harness.runtime.models import result_step, tool_step
from harness.tools.connectors.reports import AnalysisWriteConnector

from .test_analysis_delivery import draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_w5_da1_analysis import annotated, outlet

GOAL = "按站列出预测概率，保留四位小数。"
CELL = outlet("p", "query", "risk", 0, "2026-08")


def proposal(answer, goal=GOAL):
    return FixedDraft.parse(draft(answer, "query")[1]["content"], goal)


def test_only_explicit_standalone_fixed_claims_can_be_reconstructed():
    claim = annotated("0.1429", CELL)
    assert proposal(claim, "报告预测结果。") is None
    assert proposal(claim, "保留两位小数。") is None
    assert proposal(claim, "以百分比表示，保留四位小数。") is None
    duplicate = claim.replace('"row": 0', '"row": 1, "row": 0')
    for answer in ("0.1429", claim + " and 9", claim + claim, "百分之" + claim,
                   claim + "%", claim + "**％", claim + " kg", claim + "e3", claim + "0",
                   annotated("0.1429%", CELL), annotated("0.1429", CELL | {"places": 4}),
                   claim + " {{extra}}", duplicate, claim.replace('"period"', '"date"')):
        assert proposal(answer) is None, answer


@pytest.mark.asyncio
async def test_manual_claim_must_identify_the_right_row_and_unique_rounded_cell():
    def reader(second="0.171651", *, unit=False, keys=None):
        record = SimpleNamespace(columns=["site", "period", "risk"] + (["unit"] if unit else []),
                                 series_numeric_columns=["risk"],
                                 science={"spec": {"target": "outcome", "key": "site", "output": "risk"}})
        if keys:
            record.science = {"spec": {"target": "outcome", "key": "original", "keep": ["site", "period"],
                                       "output": "risk"}, "scored_key_hash": canonical_hash(keys)}
        rows = [["Hill", "2026-08", "0.14285"], ["Dale", "2026-08", second]]
        if unit:
            for row in rows:
                row.append("kg")
        return SimpleNamespace(table=AsyncMock(return_value=QueryTable("query", record, rows)))

    claim = annotated("0.1429", CELL)
    plan = proposal("| Hill | " + claim + " |")
    assert await plan.unambiguous(reader())
    assert await plan.unambiguous(reader(keys=["Hill", "Dale"]))
    with pytest.raises(AnalysisEvidenceError, match="reference_prediction_key"):
        await plan.unambiguous(reader(keys=["Dale", "Hill"]))
    assert not await plan.unambiguous(reader("0.142901"))
    assert not await plan.unambiguous(reader(unit=True))
    conflicting = proposal("| ID | 2026-09 |\n|---|---|\n| Hill | " + claim + " |")
    assert not await conflicting.unambiguous(reader())
    for bad in ("Dale " + claim, "Hill Dale " + claim, "Hill " + annotated("0.1428", CELL),
                "Hill " + annotated("0.1429", CELL | {"row": 1})):
        assert not await proposal(bad).unambiguous(reader())
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await proposal("Hill " + annotated("0.1429", CELL | {"period": "2026-09"})).unambiguous(reader())


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,shown,accepted", [
    ("-1.005", "-1.01", True), ("-1.005", "-1.00", False),
    ("-0.0001", "0.00", True), ("-0.0001", "-0.00", False),
])
async def test_manual_display_uses_the_same_fixed_decimal_policy(raw, shown, accepted):
    plan = proposal(annotated(shown, CELL), "Keep two decimal places.")
    record = SimpleNamespace(columns=["period", "risk"], series_numeric_columns=["risk"])
    table = QueryTable("query", record, [["2026-08", raw]])
    assert await plan.unambiguous(SimpleNamespace(table=AsyncMock(return_value=table))) is accepted


@pytest.mark.asyncio
async def test_manual_citations_cannot_read_a_revoked_query(monkeypatch):
    task = SimpleNamespace(scope_id="scope", actor_id="user", id="task", capability_ref="data_analysis@4", goal=GOAL)
    record = SimpleNamespace(task_id=task.id)
    repos = SimpleNamespace(tasks=SimpleNamespace(get=AsyncMock(return_value=task)),
                            artifacts=SimpleNamespace(get=AsyncMock(return_value=record)),
                            actions=SimpleNamespace(list_for_task=AsyncMock(return_value=[])))
    allowed = AsyncMock(return_value=False)
    main = SimpleNamespace(delivery=SimpleNamespace(artifact_permitted=allowed))
    connector = AnalysisWriteConnector(None, repos, main)
    monkeypatch.setattr(AnalysisEvidence, "receipts", AsyncMock(return_value={"query": object()}))
    read = AsyncMock()
    monkeypatch.setattr(AnalysisEvidence, "table", read)
    call = SimpleNamespace(scope_id=task.scope_id, task_id=task.id,
                           args=draft(annotated("0.1429", CELL), "query")[1])
    rejected = await connector.execute(call)
    assert rejected.status == "failed" and not rejected.artifact_refs
    allowed.assert_awaited_once_with(record, require_read_sources=True)
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["valid", "forged", "tampered", "missing_receipt", "stale", "wrong", "undeclared"])
async def test_worker_replays_only_the_verified_fixed_write(tmp_path, monkeypatch, case):
    source = tmp_path / "readings.csv"
    source.write_text("site,period,risk\nHill,2026-08,0.14285\nDale,2026-08,0.171651\n", encoding="utf8")
    original = AnalysisEvidence.tool_args
    writes, mutations = [], []

    async def observe(reader, action):
        args = await original(reader, action)
        if action.tool == "artifacts.write":
            writes.append(args)
            if case == "forged":
                return args | {"content": args["content"].replace("Hill", "Dale")}
        return args

    monkeypatch.setattr(AnalysisEvidence, "tool_args", observe)
    if case in {"tampered", "missing_receipt", "stale"}:
        put = FileArtifactStore.put

        async def corrupt(store, artifact):
            if case == "tampered" and artifact.name == "analysis":
                mutations.append(case)
                artifact = artifact.model_copy(update={"content": artifact.content.replace(b"Hill", b"Dale")})
            if case != "tampered" and "/tool_result/" in artifact.name and b"fixed_citations" in artifact.content:
                mutations.append(case)
                receipt = json.loads(artifact.content)
                if case == "missing_receipt":
                    receipt["data"] = None
                elif case == "stale":
                    receipt["receipt_ref"] = "other-write"
                artifact = artifact.model_copy(update={"content": json.dumps(receipt).encode()})
            return await put(store, artifact)

        monkeypatch.setattr(FileArtifactStore, "put", corrupt)

    def write(ctx):
        ref, = query_refs(ctx)
        value = "0.1428" if case == "wrong" else "0.1429"
        claim = annotated(value, CELL | {"query_ref": ref})
        return tool_step(draft("| Hill | " + claim + " |", ref))

    def submit(ctx):
        if case == "wrong":
            assert "without rounding authorization" in tool_texts(ctx)[-1]
        return result_step("Ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    steps = [tool_step(("data.connect", {"path": str(source), "name": "readings"})),
             tool_step(("data.query", {"sql": "SELECT * FROM readings ORDER BY site DESC"})), write, submit]
    goal = "Report readings." if case == "undeclared" else GOAL
    task, verdict, _ = await run_analysis(tmp_path, source, steps, goal=goal, required=["analysis"], model_calls=4)
    check, = [c for c in verdict.checks if c.id == "report_numbers"]
    if case in {"missing_receipt", "stale", "tampered"}:
        assert mutations == [case]
    if case == "valid":
        assert task.status == TaskStatus.SUCCEEDED and check.status == "passed", task.error
        assert writes and all("number_refs" not in args and '"row": 0' in args["content"] for args in writes)
    else:
        assert task.status == TaskStatus.FAILED and check.status == "failed"
        expected = {"forged": "do not match the receipt", "tampered": "differs from its verified query cells",
                    "stale": "Cannot replay the fixed citations"}
        assert expected.get(case, "rounding_difference") in check.detail


@pytest.mark.asyncio
async def test_list_marker_feedback_allows_last_write_without_skipping_an_amount(tmp_path):
    source = tmp_path / "counts.csv"
    source.write_text("period,received,shipped\ncurrent,23,14\n", encoding="utf8")

    def write(ctx, repair=False):
        ref, = query_refs(ctx)
        if repair:
            hint = tool_texts(ctx)[-1]
            assert "list items" in hint and "number_refs" in hint
            assert "23 units" not in hint
        cells = [outlet(name, ref, name, 0, "current") for name in ("received", "shipped")]
        body = "1. Received {{received}} units.\n2. Shipped {{shipped}} units.\n3. Missing returns data."
        return tool_step(draft(body if repair else body.replace("1. ", "1、"), ref, number_refs=cells))

    steps = [tool_step(("data.connect", {"path": str(source), "name": "counts"})),
             tool_step(("data.query", {"sql": "SELECT * FROM counts"})), write, lambda c: write(c, True),
             lambda c: result_step("Ready.", {"analysis": written_artifact(c)}, query_refs(c))]
    goal = "1. How many arrived?\n2. How many shipped?\n3. How many returned?"
    task, verdict, _ = await run_analysis(tmp_path, source, steps, goal=goal, required=["analysis"], model_calls=5)
    assert task.status == TaskStatus.SUCCEEDED and verdict.status == "passed", task.error
