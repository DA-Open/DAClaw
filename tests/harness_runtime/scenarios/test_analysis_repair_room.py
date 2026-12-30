
import pytest

from harness.contracts import ErrorCode, Limits, RunLane, TaskStatus, Usage
from harness.runtime import context_sizes
from harness.runtime.budget import MIN_OUTPUT_TOKENS, analysis_work_cap
from harness.runtime.models import ModelError, ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet


def test_work_cap_never_drops_when_more_room_becomes_available():
    minimum = MIN_OUTPUT_TOKENS
    assert analysis_work_cap(-1) == minimum
    previous = minimum
    for slack in range(10_001):
        cap = analysis_work_cap(slack)
        assert previous <= cap <= max(minimum, slack // 2)
        previous = cap
    assert 2 * previous + 1536 == 10_000


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["repair", "ample", "essential", "insufficient", "twice"])
async def test_room_to_correct_a_rejected_draft(tmp_path, case):
    source = tmp_path / "intake.csv"
    source.write_text("shift,units\nDay,7\nNight,13\nDay,5\n", encoding="utf-8")
    tokens = {"ample": 96_000, "insufficient": 19_000}.get(case, 40_000)
    limits = Limits(max_model_calls=24, max_tool_calls=22, max_total_tokens=tokens, timeout_sec=180)
    bills = [(3800, 300), (4520, 440), (5200, 450), (5910, 550), (6586, 676)]
    reject_count = {"repair": 1, "ample": 1, "twice": 2}.get(case, 0)
    actions = []
    evidence = []
    aggregate = "SELECT 'all' AS period, sum(units) AS total, count(*) AS n FROM intake"

    def decide(ctx):
        turn = len(actions)
        assert ctx.tool_choice is None
        if turn:
            prev = model.calls[turn - 1].messages
            assert ctx.messages[:len(prev)] == prev
            if len(ctx.tool_specs) > 1:
                assert ctx.tool_specs == model.calls[0].tool_specs
        notes = " ".join(m["content"] for m in ctx.messages if m.get("kind") in {"analysis_plan", "budget_reminder"})
        stop = "Stop optional work" in notes or "last affordable work-tool turn" in notes
        if turn == 0:
            action = "connect"
            step = tool_step(("data.connect", {"path": str(source), "name": "intake"}))
        elif turn == 1:
            action = "preview"
            step = tool_step(("data.query", {"sql": "SELECT * FROM intake LIMIT 2"}))
        elif turn == 2:
            action = "aggregate"
            step = tool_step(("data.query", {"sql": aggregate}))
        elif turn == 3 and (case == "essential" or not stop):
            action = "check"
            step = tool_step(("data.query", {"sql": "SELECT shift, count(*) AS n FROM intake GROUP BY shift"}))
        elif "write" in actions:
            action = "submit"
            step = result_step("Totals attached.", {"analysis": written_artifact(ctx)}, evidence)
        else:
            ref = query_refs(ctx)[1]
            refs = [outlet(key, ref, key, 0, "all") for key in ("total", "n")]
            answer = "{{total}} units across {{n}} records."
            receipts = [ref]
            if case == "essential":
                assert "Day" in tool_texts(ctx)[-1] and "Night" in tool_texts(ctx)[-1]
                answer += " Checked Day and Night."
                receipts.append(query_refs(ctx)[2])
            tool, args = draft(answer, "\n".join(receipts), number_refs=refs)
            if "rejected" in actions:
                assert "[analysis_write_name]" in tool_texts(ctx)[-1]
            if actions.count("rejected") < reject_count:
                action = "rejected"
                args["name"] = "analysis.md"
            else:
                action = "write"
                evidence.extend(receipts)
            step = tool_step((tool, args))
        actions.append(action)
        size = context_sizes.measure(ctx.messages, ctx.tool_specs)
        cost, generated = bills[turn] if turn < len(bills) else (size.est_tokens, 360)
        print(case, turn + 1, action, ctx.remaining_budget.total_tokens, size.total_chars, size.est_tokens,
              cost, generated, model.max_tokens_seen[-1], stop)
        cap = model.max_tokens_seen[-1]
        if generated > cap:
            raise ModelError("incomplete response", retryable=True, usage=Usage(input_tokens=cost, output_tokens=cap))
        return step.model_copy(update={"usage": Usage(input_tokens=cost, output_tokens=generated)})

    model = ScriptedModelAdapter([decide], repeat_last=True, max_output_tokens=4096)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "repair-room"}, json={
            "goal": "Sum intake units; count the records." + (" Check each shift." if case == "essential" else ""),
            "capability_ref": "data_analysis@4", "prefer_background": True,
            "input_refs": [f"file:{source}"], "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis"], "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
                {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        print(case, task.status, task.usage, task.error)
        assert task.limits == limits and not task.usage.exceeded(limits)
        assert actions.count("rejected") == reject_count
        if case == "insufficient":
            assert task.status == TaskStatus.FAILED and task.error.code == ErrorCode.BUDGET_EXHAUSTED
            assert "submit" not in actions and "write" not in actions
            return
        assert task.status == TaskStatus.SUCCEEDED, task.error
        if case in {"repair", "essential", "twice"}:
            assert model.calls[5].remaining_budget.total_tokens == 11_568
            assert model.calls[5].remaining_budget.model_calls == 19
        assert ("check" in actions) == (case in {"ample", "essential"})
        assert actions[-2:] == ["write", "submit"]
        verdict, = await repos.verifications.list_for_task(task_id)
        assert verdict.status == "passed"
        artifact = (await api.get(f"/artifacts/{written_artifact(model.calls[-1])}")).raise_for_status()
        assert all(ref in artifact.text for ref in evidence)
        assert "25<!-- da-ref:" in artifact.text and "3<!-- da-ref:" in artifact.text
