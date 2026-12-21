"""End-to-end receipt feedback with scripted choices. No reference answer is supplied to a model."""
import re

import pytest

from harness.runtime.models import result_step, tool_step

from .test_analysis_delivery import cell, draft
from .test_analysis_evidence_updates import plans
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact

pytestmark = pytest.mark.asyncio


async def test_failed_draft_then_cross_source_check_and_correct_scope(tmp_path):
    source = tmp_path / "events.csv"
    source.write_text("id,event_at,active_at\na,2025-01-05,2025-01-04\na,2025-01-06,2025-01-04\n"
                      "b,2025-01-02,2025-01-04\n", encoding="utf8")
    goal = "Compare monthly course usage and recommend a pilot."
    condition = "try_cast(event_at as date)>try_cast(active_at as date)"
    sql = (f"select 'Jan' as period, sum(case when {condition} then 1 else 0 end) records, "
           f"count(distinct id) filter(where {condition}) people from logs")

    def mistake(ctx):
        ref = query_refs(ctx)[0]
        return tool_step(draft("February records {{n}}.", ref, number_refs=[
            cell(ref, label="n", column="n", row=0, period="Jan")]))

    def check(ctx):
        assert "period_mismatch" in tool_texts(ctx)[-1]
        return tool_step(("data.query", dict(sql=sql)))

    def write(ctx, include_people=False):
        ref = query_refs(ctx)[-1]
        if not include_people:
            feedback = tool_texts(ctx)[-1]
            assert "1=rows" in feedback and "2=distinct" in feedback
            assert "Comparison review:" in plans(ctx)[-1]
        else:
            assert "column indices [2]" in tool_texts(ctx)[-1]
        answer = "Check time definitions before rollout. Records {{records}}."
        refs = [cell(ref, label="records", column="records", row=0, period="Jan")]
        if include_people:
            answer += "\nDistinct participants {{people}}."
            refs.append(cell(ref, label="people", column="people", row=0, period="Jan"))
        return tool_step(draft(answer, ref, number_refs=refs))

    def submit(ctx):
        assert "column indices" not in tool_texts(ctx)[-1]
        assert sum("Comparison review:" in p for p in plans(ctx)) == 1
        return result_step("Scope corrected.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    steps = [tool_step(("data.connect", dict(path=str(source), name="logs"))),
             tool_step(("data.workflow_plan", dict(goal=goal))),
             tool_step(("data.query", dict(sql="select 'Jan' as period,count(*) as n from logs"))),
             mistake, check, write, lambda ctx: write(ctx, True), submit]
    task, verdict, _ = await run_analysis(tmp_path, source, steps, goal=goal, required=["analysis"], model_calls=14)
    assert task.status == "succeeded" and verdict.status == "passed"


async def test_same_value_different_queries_repaired_together_without_another_read(tmp_path):
    source = tmp_path / "ledger.csv"
    source.write_text("period,income,expense\n2025-01,74,74\n", encoding="utf8")

    def start(ctx):
        refs = query_refs(ctx)
        return tool_step(draft("Summary {{total}}.\nJanuary income 74.\nJanuary expense 74.", "\n".join(refs),
                               number_refs=[cell(refs[0], label="total", column="income", row=0, period="2025-01")]))

    def repair(ctx):
        error = tool_texts(ctx)[-1]
        assert "ambiguous_cell" in error and "number_refs" in error and "3:" in error
        action = re.search(r"repair.base=(act_[0-9a-f]{32})", error)[1]
        names = ["income", "expense"]
        patch = dict(base=action, edits=[{"old": k + " 74.", "new": k + " {{" + k + "}}."} for k in names])
        return tool_step(("artifacts.write", dict(name="analysis", content="", repair=patch, number_refs=[
            cell(ref, label=k, column=k, row=0, period="2025-01") for ref, k in zip(query_refs(ctx), names, strict=True)])))

    def finish(ctx):
        assert "wrote artifact" in tool_texts(ctx)[-1] and len(query_refs(ctx)) == 2
        return result_step("Corrected.", {"analysis": written_artifact(ctx)}, ["@outputs"])

    steps = [tool_step(("data.connect", dict(path=str(source), name="ledger"))),
             tool_step(("data.query", dict(sql="select period,income from ledger")),
                       ("data.query", dict(sql="select period,expense from ledger"))), start, repair, finish]
    task, verdict, _ = await run_analysis(tmp_path, source, steps, goal="Summarize the ledger.", required=["analysis"])
    assert task.status == "succeeded" and verdict.status == "passed"
