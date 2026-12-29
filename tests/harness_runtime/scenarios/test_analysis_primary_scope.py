"""Same four Worker requests, including the last two-output turn. No provider calls."""

import pytest

from harness.contracts import RunLane, TaskStatus, canonical_json
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet, rendered_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["contrast", "fixed", "partial", "simple"])
async def test_primary_population_and_supplementary_check(tmp_path, case):
    path = tmp_path / "dispatch.csv"
    rows = ["May,East,1,1", "May,West,0,1"]
    if case != "partial":
        rows += ["May,East,0,0", "May,West,1,0"] * 3 + ["April,East,1,1"]
    path.write_text("month,branch,on_time,audited\n" + "\n".join(rows) + "\n", encoding="utf-8")
    goal = ("1. Compare May on-time percentages across East and West for all shipments.\n"
            "2. Compare audited shipments as a separate check.")
    if case == "partial":
        goal += " Only audit records were supplied."
    if case == "simple":
        goal = "Compare May on-time percentages by branch for audited shipments."
    overall = "(100*avg(on_time))::INTEGER AS overall, " if case in {"contrast", "fixed"} else ""
    sql = (f"SELECT month AS period, branch, {overall}"
           "(100*avg(on_time) FILTER (WHERE audited=1))::INTEGER AS audit FROM dispatch "
           "WHERE month='May' GROUP BY month, branch ORDER BY branch")

    def produce(ctx):
        assert ctx.remaining_budget.model_calls == 2 and ctx.tool_choice is None
        ref, = query_refs(ctx)
        refs = []

        def pair(label, column):
            for i, branch in enumerate(("East", "West")):
                refs.append(outlet(label + branch, ref, column, i, "May"))
            return "Percent on time. East {{" + label + "East}}, West {{" + label + "West}}."

        # Only the contrast policy follows the prompt. The fixed control
        # chooses the same columns regardless of the planning message.
        plans = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_plan"]
        scoped = any("denominator" in plan and "population" in plan for plan in plans)
        if case == "simple":
            answer = "May audit. " + pair("sample", "audit")
        else:
            if case == "partial":
                answer = "1. No data for the full May population."
            else:
                column = "overall" if scoped or case == "fixed" else "audit"
                answer = "1. All May shipments. " + pair("main", column)
            answer += "\n2. May audit. " + pair("sample", "audit")
        table = {"type": "table", "query_ref": ref}
        return tool_step(draft(answer, ref, number_refs=refs),
                         ("reports.render", {"title": "Dispatch", "sections": [table]}))

    def submit(ctx):
        assert [s.name for s in ctx.tool_specs] == ["submit_result"]
        assert not [m["content"] for m in ctx.messages if m.get("is_error")]
        artifacts = {"analysis": written_artifact(ctx), "report": rendered_ref(ctx, "report")}
        return result_step("Dispatch summary.", artifacts, query_refs(ctx))

    model = ScriptedModelAdapter([
        tool_step(("data.connect", {"name": "dispatch", "path": str(path)})),
        tool_step(("data.query", {"sql": sql})), produce, submit,
    ])
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "primary-scope"}, json={
            "goal": goal, "capability_ref": "data_analysis@4", "prefer_background": True,
            "input_refs": [f"file:{path}"],
            "limits": {"max_model_calls": 4, "max_tool_calls": 4, "max_total_tokens": 40000},
            "acceptance": {
                "required_artifacts": ["analysis", "report"],
                "checks": [{"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"}],
            },
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        sizes = [len(canonical_json([c.messages, [s.model_dump(mode="json") for s in c.tool_specs]]).encode())
                 for c in model.calls]
        plans = [m["content"] for m in model.calls[-1].messages if m.get("kind") == "analysis_plan"]
        print(case, task.status, task.usage, "bytes", sizes, sum(sizes), plans)
        assert task.status == TaskStatus.SUCCEEDED and not task.usage.exceeded(task.limits), task.error
        assert task.usage.model_calls == task.usage.tool_calls == 4
        ref = written_artifact(model.calls[-1])
        body = (await api.get(f"/artifacts/{ref}")).raise_for_status().text
        assert query_refs(model.calls[-1])[0] in body
        assert "East 100<!--" in body and "West 0<!--" in body
        html = (await api.get(f"/artifacts/{rendered_ref(model.calls[-1], 'report')}")).raise_for_status().text
        assert "<th>audit</th>" in html
        print(case, "table", html.partition('<table class="data-table">')[2].partition("</table>")[0])
        if case in {"contrast", "fixed"}:
            primary = body.split("2. May audit")[0]
            assert "East 25<!--" in primary and "West 75<!--" in primary
            assert "<th>overall</th>" in html
        else:
            assert "<th>overall</th>" not in html
        if case == "partial":
            assert "No data for the full May population" in body
        notices = [p for p in plans if "denominator" in p]
        if case == "simple":
            assert not notices
        else:
            assert len(notices) == 1
            notice = notices[0]
            assert all(term in notice for term in ("population", "time window", "comparison groups", "gaps"))
