"""Monthly reports reuse one verified amount without relaxing period, unit or row checks."""
import json
import re

import pytest

from harness.contracts import RunLane, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import cell, draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("case", ["repeat", "table", "mixed"])
async def test_monthly_report_replays_citations_from_the_selected_write(tmp_path, case):
    path = tmp_path / "ledger.csv"
    path.write_text("period,sku,net,unit\n2025-01,AC43,1753,USD\n2025-02,AC48,1753,CNY\n", encoding="utf8")
    summary = "January net {{net}} USD."
    detail = "SKU AC43: {{net}} USD."
    wrong_detail = "SKU AC48: {{net}} USD."
    steps = [tool_step(("data.connect", {"path": str(path), "name": "ledger"})),
             tool_step(("data.query", {"sql": "SELECT period,sku,net,unit FROM ledger ORDER BY period"}))]

    def write(ctx):
        ref, = query_refs(ctx)
        if case == "table":
            body = (summary + "\n" + detail).replace("{{net}}", "{{months.0.net}}")
            return tool_step(draft(body + "\n{{months}}", ref, tables=[{"label": "months", "query_ref": ref}]))
        answer = summary + "\n" + detail
        if case == "mixed":
            answer += "\nFebruary {{net}} CNY.\nCost {{net}} CNY.\n" + wrong_detail + "\nAssumption 123."
        return tool_step(draft(answer, ref, number_refs=[cell(ref, label="net", column="net", row=0, period="2025-01")]))

    def repair(ctx):
        problem = tool_texts(ctx)[-1]
        assert "wrote artifact" not in problem and "1753" not in problem
        assert "period_mismatch" in problem and "unit_mismatch" in problem, problem
        assert "identifier" in problem and "ambiguous_cell" in problem, problem
        base = re.search(r"repair.base=(act_[0-9a-f]{32})", problem)[1]
        return tool_step(("artifacts.write", {"name": "analysis", "content": "", "repair": {
            "base": base, "edits": [{"old": "\nFebruary {{net}} CNY.\nCost {{net}} CNY.\n" + wrong_detail
                                     + "\nAssumption 123.", "new": ""}]}}))

    def submit(ctx):
        assert "wrote artifact" in tool_texts(ctx)[-1], tool_texts(ctx)[-1]
        return result_step("Monthly summary.", {"analysis": written_artifact(ctx)}, query_refs(ctx))

    steps.append(write)
    if case == "mixed":
        steps.append(repair)
    steps.append(submit)
    model = ScriptedModelAdapter(steps)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "finance"}, json={
            "goal": "Prepare a monthly financial report with a summary and details.",
            "capability_ref": "data_analysis@4", "prefer_background": True, "input_refs": [f"file:{path}"],
            "acceptance": {"required_artifacts": ["analysis"],
                           "checks": [{"id": "query_evidence"}, {"id": "chart_provenance"},
                                      {"id": "report_numbers"}]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        assert task.status == TaskStatus.SUCCEEDED, task.error
        verdict, = await repos.verifications.list_for_task(task_id)
        assert verdict.status == "passed", verdict
        final = model.calls[-1]
        query, = query_refs(final)
        assert len(model.calls) == (5 if case == "mixed" else 4)
        report = (await api.get(f"/artifacts/{written_artifact(final)}")).raise_for_status().text
        assert "Assumption" not in report and "{{" not in report
        citations = [json.loads(x) for x in re.findall(r"1753<!-- da-ref: (.*?) -->", report)]
        assert len(citations) == (4 if case == "table" else 2)
        first, second = citations[:2]
        assert first.pop("label") != second.pop("label")
        assert first == second == {"query_ref": query, "column": "net", "row": 0, "period": "2025-01"}
