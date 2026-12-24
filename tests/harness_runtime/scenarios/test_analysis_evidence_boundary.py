"""Controlled last-slot decisions on real Worker receipts, without provider calls."""

import pytest

from harness.contracts import Limits, RunLane, TaskStatus, canonical_json
from harness.runtime import context_sizes
from harness.runtime.budget import BudgetReminders, MIN_OUTPUT_TOKENS
from harness.runtime.models import ModelConfig, OpenAIResponsesAdapter, ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["model", "tool", "ample", "schema", "types", "empty", "token", "essential"])
async def test_first_result_or_probe_at_delivery_boundary(tmp_path, case):
    path = tmp_path / "bins.csv"
    path.write_text("aisle,items\nA,5\nB,8\n", encoding="utf-8")
    total = "SELECT 'all' AS period, sum(items) AS qty FROM bins"
    probes = {
        "schema": ["SELECT column_name FROM information_schema.columns WHERE table_name='bins'",
                   "SELECT name FROM pragma_table_info('bins')"],
        "types": ["SELECT typeof(items) FROM bins LIMIT 1", "SELECT typeof(aisle) FROM bins LIMIT 1"],
        "empty": ["SELECT items FROM bins LIMIT 0", "SELECT aisle FROM bins WHERE false"],
    }
    queries = probes.get(case, [total])
    if case == "essential":
        queries = ["SELECT aisle FROM bins ORDER BY aisle"]
    limits = Limits(max_model_calls={"model": 4, "schema": 5}.get(case, 8),
                    max_tool_calls={"tool": 3, "types": 4, "empty": 4}.get(case, 16),
                    max_total_tokens=26000 if case in {"token", "essential"} else 60000)
    adapter = OpenAIResponsesAdapter(ModelConfig(provider="openai", model="offline"), client=object())
    actions, choices, cited = [], [], []
    sizes = []

    def decide(ctx):
        turn = len(actions)
        request = adapter.build_request(ctx)
        choice = request.get("tool_choice", {}).get("name")
        choices.append(choice)
        sizes.append(len(canonical_json(request).encode()))
        refs = query_refs(ctx)
        note = ctx.messages[-1]["content"]
        hard = "Last turn with tools" in note
        estimated = "last affordable work-tool turn" in note
        if turn == 2 and case in {"token", "essential"}:
            assert estimated and ctx.remaining_budget.model_calls == 6
            wrap = BudgetReminders.text("wrap_up", ctx.remaining_budget, limits)
            submit, work = context_sizes.analysis_costs(
                ctx.messages[:-1], ctx.tool_specs[:-1], ctx.tool_specs[-1], MIN_OUTPUT_TOKENS,
                {"role": "user", "kind": "budget_reminder", "content": wrap})
            print(case, "remaining, submit, work", ctx.remaining_budget.total_tokens, submit, work)
            assert (ctx.remaining_budget.total_tokens - submit - 1536) // (work + 1536) == 1
        if not turn:
            reply = tool_step(("data.connect", {"name": "bins", "path": str(path)}))
        elif turn <= len(queries):
            reply = tool_step(("data.query", {"sql": queries[turn - 1]}))
        elif cited or len(ctx.tool_specs) == 1:
            outputs = {"analysis": written_artifact(ctx)} if cited else {}
            reply = result_step("Attached." if cited else "Insufficient evidence.", outputs, cited)
        elif case in probes:
            assert len(refs) == 2
            if case == "empty":
                assert all("0 rows; no rows returned." in t for t in tool_texts(ctx)[-2:])
            else:
                assert all("rows; showing" in t for t in tool_texts(ctx)[-2:])
            # With no supporting result the remaining tool is still needed for retrieval.
            reply = tool_step(("data.query", {"sql": total}))
        elif case == "essential" and len(refs) == 1:
            reply = tool_step(("data.query", {"sql": total}))
        elif case in {"model", "tool"} and not (hard or choice):
            reply = tool_step(("artifacts.read", {"artifact_id": refs[0]}))
        else:
            ref = refs[-1]
            assert "| 13 |" in tool_texts(ctx)[-1]
            cited.append(ref)
            reply = tool_step(draft("{{n}} items.", ref, number_refs=[outlet("n", ref, "qty", 0, "all")]))
        actions.append(reply.tool_calls[0].tool if reply.tool_calls else "submit")
        print(case, turn + 1, actions[-1], ctx.remaining_budget.total_tokens, choice,
              hard, estimated, len(ctx.tool_specs), sizes[-1])
        return reply

    model = ScriptedModelAdapter([decide], repeat_last=True, max_output_tokens=4096)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "bins"}, json={
            "goal": "How many items are in all bins?", "capability_ref": "data_analysis@4",
            "prefer_background": True, "input_refs": [f"file:{path}"], "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis"], "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        print(case, task.status, task.usage, sum(sizes), task.error)
        assert task.limits == limits and not task.usage.exceeded(limits)
        verdict, = await repos.verifications.list_for_task(task_id)
        if case in probes:
            assert task.status is TaskStatus.FAILED and verdict.status == "failed"
            assert not any(choices)
            return
        assert task.status is TaskStatus.SUCCEEDED and verdict.status == "passed"
        assert actions[-2:] == ["artifacts.write", "submit"]
        assert task.usage.model_calls == 4 + int(case == "essential")
        assert task.usage.tool_calls == task.usage.model_calls - 1
        assert [choice for choice in choices if choice] == (["artifacts_write"] if case == "tool" else [])
        body = (await api.get(f"/artifacts/{written_artifact(model.calls[-1])}")).raise_for_status().text
        assert "13<!-- da-ref:" in body and cited[0] in body
