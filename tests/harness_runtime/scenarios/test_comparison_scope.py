"""Check the scope of a claim against its own locked receipt, including revisions."""
from types import SimpleNamespace

import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidence
from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import cell, draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
async def test_reach_statistic_needs_its_own_candidate_count(tmp_path):
    pytest.importorskip("scipy")
    pytest.importorskip("pandas")
    path = tmp_path / "stores.csv"
    path.write_text("store,band,margin,a,b,c\ns,w,8,1,1,1\nt,w,5,0,1,1\nu,w,2,0,0,1\nv,w,4,0,0,0\n",
                    encoding="utf8")
    goal = "Compare channel reach with margin differences and recommend a pilot."
    spec = dict(method="stratified", key="store", group="band", target="margin",
                features=["a", "b", "c"], diagnostics=True)

    def write(ctx, revised=False):
        ref, other = query_refs(ctx)
        if revised:
            assert "candidate count" in tool_texts(ctx)[-1] and ref in tool_texts(ctx)[-1]
        return tool_step(draft("Across {{count}} channels, the association is {{corr}}.", ref,
                               number_refs=[
                                   cell(ref, label="corr", row=0, period="a", column="reach_gap_r"),
                                   cell(ref if revised else other, label="count", row=0,
                                        period="a", column="reach_gap_n")]))

    def submit(ctx):
        assert "candidate count" not in tool_texts(ctx)[-1]
        return result_step("Reported the scope.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    steps = [tool_step(("data.connect", {"path": str(path), "name": "stores"})),
             tool_step(("data.workflow_plan", {"goal": goal})),
             tool_step(("data.query", {"sql": "SELECT * FROM stores ORDER BY store", "science": spec})),
             tool_step(("data.query", {"sql": "SELECT 'a' AS period, count(*) AS reach_gap_n FROM stores"})),
             write, lambda ctx: write(ctx, True), submit]
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal=goal,
                                          required=["analysis"], model_calls=10)
    assert task.status == "succeeded" and verdict.status == "passed"


def test_scope_uses_only_bound_receipts_and_keeps_limits_when_disclosed():
    evidence = AnalysisEvidence(SimpleNamespace(scope_id="a", actor_id="b"), None, None, [])
    spec = dict(method="stratified", key="member", target="renewal", group="band",
                window=dict(start="2026-03-01", end="2026-04-01", observed="tracking",
                            active_on="activity", candidate="course"))
    ref = "art_" + "a" * 32
    other = "art_" + "b" * 32
    record = SimpleNamespace(sql="/* [goal 2] */ SELECT * FROM roster", science={"spec": spec})
    evidence._tables[ref] = SimpleNamespace(record=record)
    evidence._tables[other] = SimpleNamespace(record=record)
    receipt = SimpleNamespace(data={"comparison_limits": ["chronology", "support", "untrusted text"]})
    receipts = {ref: (None, receipt), other: (None, receipt)}
    evidence.use_columns(ref, ["adjusted_gap"])
    before = evidence.comparison_scopes(receipts)
    assert set(before) == {ref}
    assert before[ref]["goals"] == [2] and before[ref]["subject"] == "member"
    assert before[ref]["window"] == ["2026-03-01", "2026-04-01"]
    assert before[ref]["missing_context"] == ["chronology", "support"]
    evidence.use_columns(ref, ["eligible_conflicts", "overlap_n", "eligible"])
    after = evidence.comparison_scopes(receipts)[ref]
    assert not after["missing_context"] and after["limits"] == ["chronology", "support"]
    assert "untrusted" not in str(after)
