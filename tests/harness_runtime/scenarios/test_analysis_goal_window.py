"""Scripted planning decisions, real query receipts, write diagnostics and submission checks."""

import pytest

from harness.contracts import Limits, RunLane, TaskStatus
from harness.runtime import context_sizes
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet, rendered_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "gap", "ignore", "complete", "missing", "last_slot", "invalid", "unsupported", "empty", "spare",
])
async def test_analysis_delivery_window(tmp_path, case):
    path = tmp_path / "stock.csv"
    path.write_text("period,opened,closed\nEast,11,7\nWest,12,9\n", encoding="utf-8")
    report = case in {"gap", "ignore", "complete", "missing"}
    goal = "1. How many opened in East?\n2. How many closed in West?"
    if case == "missing":
        goal = "1. How many opened in East?\n2. How many reopened in West?"
    sql = "SELECT period, opened, closed FROM stock ORDER BY period"
    if case == "empty":
        goal = "1. How many opened in South?\n2. How many closed in South?"
        sql = "SELECT period, opened, closed FROM stock WHERE period = 'South'"
    model_calls = 5 if report else 7
    tool_calls = 5 if report else 3 + int(case == "spare")
    limits = Limits(max_model_calls=model_calls, max_tool_calls=tool_calls, max_total_tokens=60_000)
    actions = []

    def write(ctx, complete):
        ref = query_refs(ctx)[0]
        if case == "empty":
            return draft("1. No data for South.\n2. No data for South.", ref)
        refs = [outlet("opened", ref, "opened", 0, "East")]
        answer = "1. East opened {{opened}}."
        if case == "missing":
            answer += "\n2. No data on reopened cases."
        elif complete:
            answer += "\n2. West closed {{closed}}."
            refs.append(outlet("closed", ref, "closed", 1, "West"))
        return draft(answer, ref, number_refs=refs)

    def decide(ctx):
        # Follow the visible pending outputs. Without a named write choice,
        # try one optional repeat after the first nonempty result.
        plan = next((m["content"] for m in reversed(ctx.messages) if m.get("kind") == "analysis_plan"), "")
        refs = query_refs(ctx)
        if actions:
            prev = model.calls[-2].messages
            assert ctx.messages[:len(prev)] == prev
        if not actions:
            step = tool_step(("data.connect", {"name": "stock", "path": str(path)}))
        elif len(actions) == 1 and case in {"invalid", "unsupported"}:
            step = tool_step(("data.unknown", {}))
        elif case == "unsupported":
            assert ctx.tool_choice is None and not refs
            step = result_step("Complete.")
        elif not refs:
            if case == "invalid":
                assert "unknown tool" in tool_texts(ctx)[-1]
                assert ctx.remaining_budget.tool_calls == 2
            step = tool_step(("data.query", {"sql": sql}))
        elif report and len(actions) == 2:
            table = {"type": "table", "query_ref": refs[0]}
            render = ("reports.render", {"title": "Cases", "sections": [table]})
            step = tool_step(write(ctx, case == "complete"), render)
        elif report and len(actions) == 3 and case != "ignore" and "Pending analysis." in plan:
            assert any("[report_coverage]" in t for t in tool_texts(ctx))
            step = tool_step(write(ctx, True))
        elif (not report and actions[-1] == ["data.query"] and len(refs) == 1
              and case != "empty" and ctx.tool_choice is None):
            step = tool_step(("data.query", {"sql": sql}))
        elif not report and len(ctx.tool_specs) > 1 and not any("wrote artifact" in t for t in tool_texts(ctx)):
            if case == "empty":
                assert ctx.tool_choice is None
            step = tool_step(write(ctx, True))
        else:
            artifacts = {}
            if any("wrote artifact" in t for t in tool_texts(ctx)):
                artifacts["analysis"] = written_artifact(ctx)
            if report:
                artifacts["report"] = rendered_ref(ctx, "report")
            step = result_step("Stock summary.", artifacts, refs[:1])
        actions.append([call.tool for call in step.tool_calls] or ["submit"])
        print(case, len(actions), ctx.remaining_budget.tool_calls, ctx.tool_choice, actions[-1],
              context_sizes.measure(ctx.messages, ctx.tool_specs).total_chars, plan)
        return step

    model = ScriptedModelAdapter([decide], repeat_last=True)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "delivery-window"}, json={
            "goal": goal, "capability_ref": "data_analysis@4", "prefer_background": True,
            "input_refs": [f"file:{path}"], "limits": limits.model_dump(mode="json"),
            "acceptance": {
                "required_artifacts": ["analysis", "report"] if report else ["analysis"],
                "checks": [{"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"}],
            },
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        verdict, = await repos.verifications.list_for_task(task_id)
        failures = [c.detail for c in verdict.checks if c.status == "failed"]
        print(case, task.status, task.usage, failures)
        assert task.limits == limits and not task.usage.exceeded(limits)
        if case == "unsupported":
            assert task.status == TaskStatus.FAILED and any("missing artifacts" in f for f in failures)
            return
        if case == "ignore":
            assert task.status == TaskStatus.FAILED and any("[report_coverage]" in f for f in failures)
            return
        assert task.status == TaskStatus.SUCCEEDED and not failures, task.error
        assert len(actions) == (5 if case in {"gap", "spare", "invalid"} else 4)
        assert actions.count(["data.query"]) == (2 if case == "spare" else 1)
        content = (await api.get(f"/artifacts/{written_artifact(model.calls[-1])}")).raise_for_status().text
        assert query_refs(model.calls[-1])[0] in content
        if case != "empty":
            assert "1. East opened 11<!-- da-ref:" in content
        if case in {"empty", "missing"}:
            assert "2. No data" in content
        else:
            assert "2. West closed 9<!-- da-ref:" in content
