import pytest

from harness.config import BudgetReminderConfig
from harness.contracts import ErrorCode, Limits, RemainingBudget, RunLane, TaskStatus, Usage
from harness.runtime import context_sizes
from harness.runtime.budget import BudgetReminders, ReminderState
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet


def test_estimated_cutoff_does_not_consume_the_fixed_last_turn_notice():
    limits = Limits(max_model_calls=8)
    reminders = BudgetReminders(BudgetReminderConfig())
    state = ReminderState()
    notices = []
    for used in (4, 5, 6, 7):
        remaining = RemainingBudget.compute(limits, Usage(model_calls=used), 0)
        notice = reminders.check(remaining, limits, state, analysis_delivery_due=True, token_last_tool_turn=True)
        if notice:
            notices.append(notice)
    assert [n.tier for n in notices] == ["analysis_delivery", "last_tool_turn", "wrap_up"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens", [40_000, 96_000, 32_000, 18_000])
async def test_growing_sql_history_leaves_a_write_and_submit(tmp_path, tokens):
    source = tmp_path / "loads.csv"
    source.write_text("device,units\n" + "".join(f"meter-{i:03},{i}\n" for i in range(1, 33)), encoding="utf-8")
    limits = Limits(max_model_calls=24, max_tool_calls=22, max_total_tokens=tokens, timeout_sec=180)
    inputs = [3643, 4390, 4975, 5620, 7581, 8558]
    outputs = [152, 195, 235, 317, 317, 357]
    actions = []
    evidence = []

    def decide(ctx):
        i = len(actions)
        history = tool_texts(ctx)
        reminder = any("last affordable work-tool turn" in m["content"]
                       for m in ctx.messages if m.get("kind") == "budget_reminder")
        if len(ctx.tool_specs) == 1 and "write" not in actions:
            action = "empty"
            step = result_step("No report.")
        elif i == 0:
            action = "connect"
            step = tool_step(("data.connect", {"path": str(source), "name": "loads"}))
        elif i == 1:
            action = "preview"
            step = tool_step(("data.query", {"sql": "SELECT * FROM loads LIMIT 20"}))
        elif i == 2:
            action = "error"
            step = tool_step(("data.query", {"sql": "SELECT sum(missing) FROM loads"}))
        elif i == 3:
            assert ctx.messages and any("status: failed" in t for t in history)
            assert ctx.tool_choice is None
            action = "aggregate"
            step = tool_step(("data.query", {"sql": "SELECT 'all' AS period, sum(units) AS total FROM loads"}))
        elif "write" in actions:
            action = "submit"
            step = result_step("Report attached.", {"analysis": written_artifact(ctx)}, evidence)
        elif i < 6 and not reminder:
            action = "explore"
            step = tool_step(("data.query", {"sql": f"SELECT device, units FROM loads ORDER BY units LIMIT {10+i}"}))
        else:
            action = "write"
            evidence.append(query_refs(ctx)[1])
            ref = outlet("load", evidence[0], "total", 0, "all")
            step = tool_step(draft("{{load}} units.", evidence[0], number_refs=[ref]))
        actions.append(action)
        estimated = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        charged = inputs[i] if i < len(inputs) and len(ctx.tool_specs) > 1 else estimated
        generated = outputs[i] if i < len(outputs) else 300
        print(tokens, i + 1, action, ctx.remaining_budget.total_tokens, estimated, charged, model.max_tokens_seen[-1],
              "last" if reminder else "-", "tools", len(ctx.tool_specs))
        assert generated <= model.max_tokens_seen[-1]
        return step.model_copy(update={"usage": Usage(input_tokens=charged, output_tokens=generated)})

    model = ScriptedModelAdapter([decide], repeat_last=True, max_output_tokens=4096)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "token-runway"}, json={
            "goal": "Check the meter readings; report the total units.", "capability_ref": "data_analysis@4",
            "prefer_background": True, "input_refs": [f"file:{source}"], "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis"], "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
                {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        print(task.status, task.usage, task.error)
        assert not task.usage.exceeded(limits) and task.limits == limits
        if tokens == 18_000:
            assert actions == ["connect", "preview", "error"]
            assert task.status == TaskStatus.FAILED and task.error.code == ErrorCode.BUDGET_EXHAUSTED
            return
        assert task.status == TaskStatus.SUCCEEDED, task.error
        assert actions.count("explore") == (2 if tokens == 96_000 else 0)
        assert actions[-2:] == ["write", "submit"]
        if tokens == 32_000:
            assert [t.name for t in model.calls[-1].tool_specs] == ["submit_result"]
            assert all(c.tool_choice is None for c in model.calls)
        if tokens == 40_000:
            assert task.usage.total_tokens == sum(inputs) + sum(outputs)
            assert model.max_tokens_seen[-1] == model.max_output_tokens
            plan = next(m["content"] for m in reversed(model.calls[4].messages) if m.get("kind") == "analysis_plan")
            assert "Stop optional work" in plan
            assert model.calls[4].tool_choice is None
        verdict, = await repos.verifications.list_for_task(task_id)
        assert all(check.status == "passed" for check in verdict.checks)
        report = (await api.get(f"/artifacts/{written_artifact(model.calls[-1])}")).raise_for_status()
        assert evidence[0] in report.text and "528" in report.text
