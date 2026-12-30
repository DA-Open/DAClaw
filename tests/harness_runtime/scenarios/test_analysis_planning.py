"""Controlled model decisions, real Worker, DuckDB, task budget, checkpoint and verifier."""

import json

import pytest

from harness.contracts import RunLane, StaleLease, TaskStatus
from harness.runtime.models import ModelError, ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR, Clock
from .test_analysis_output_contracts import analysis_artifact, run_analysis
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system

pytestmark = pytest.mark.asyncio


def _plan(ctx):
    return next(m["content"] for m in reversed(ctx.messages) if m.get("kind") == "analysis_plan")


def _submit(ctx):
    return result_step("Results attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx))


@pytest.mark.parametrize("pause", ["after_first_query", "before_write"])
async def test_unfinished_goal_survives_worker_loss_without_repeating_query(tmp_path, monkeypatch, pause):
    source = tmp_path / "records.csv"
    source.write_text("item,score\nA,8\nB,2\n", encoding="utf-8")

    def query(ctx):
        assert "prepared fields" in _plan(ctx)
        return tool_step(("data.query", {"sql": "SELECT item FROM records WHERE score > 5"}), text="[goals 1]")

    def finish_query(ctx):
        assert bool(ctx.checkpoint) == (pause == "after_first_query")
        assert len(query_refs(ctx)) == 1
        assert "Review unlinked [2]" in _plan(ctx)
        return tool_step(("data.query", {"sql": "SELECT item FROM records WHERE score <= 5"}), text="[goals 2]")

    def write(ctx):
        assert "Query-linked [1, 2]" in _plan(ctx)
        assert "reserve submission" in _plan(ctx)
        assert ctx.tool_choice == "artifacts.write"
        refs = "\n".join(query_refs(ctx))
        # Only one tool slot remains. The duplicate cannot supply new evidence
        # for a write that already cites both successful queries.
        return tool_step(("data.query", {"sql": "SELECT item FROM records WHERE score > 5"}), ("artifacts.write", {
            "name": "analysis", "media_type": "text/markdown",
            "content": f"## Question\nGroup by threshold.\n## Answer\nAbove: A. Remaining: B.\n## Evidence\n{refs}",
        }))

    clock = Clock()
    repos = InMemoryRepositories()
    model = ScriptedModelAdapter([
        tool_step(("data.connect", {"path": str(source), "name": "records"})), query, finish_query, write, _submit,
    ], max_output_tokens=32000)
    system = make_system(tmp_path, repos, model, clock=clock)
    save = repos.tasks.checkpoint

    async def interrupt(lease, ref, now):
        saved = await save(lease, ref, now)
        body = json.loads((await system.artifacts.read(ref, ACTOR)).content)
        stage = body["checkpoint"]["stage"]
        last = body["messages"][-1]
        if pause == "after_first_query" and stage == "tools_completed" and last["name"] == "data.query":
            raise StaleLease("interrupt after the first result")
        if pause == "before_write" and stage == "tools_pending" and last.get("is_error"):
            assert last["tool_call_id"] == body["messages"][-2]["tool_calls"][0]["id"]
            pending, = body["checkpoint"]["pending_calls"]
            assert pending["tool"] == "artifacts.write"
            raise StaleLease("interrupt after skipped query and before reserved write")
        return saved

    async with system.lifespan(), api_client(system) as api:
        response = await api.post("/tasks", headers={"Idempotency-Key": "plan-resume"}, json={
            "goal": "1. Find items scoring above five.\n2. List the remaining items.",
            "capability_ref": "data_analysis@4", "prefer_background": True,
            "limits": {"max_model_calls": 5, "max_tool_calls": 4, "max_total_tokens": 60000},
            "input_refs": [f"file:{source}"],
            "acceptance": {"required_artifacts": ["analysis"], "checks": [
                {"id": "query_evidence"}, {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
                {"id": "chart_provenance"}, {"id": "report_numbers"},
            ]},
        })
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        with monkeypatch.context() as patch:
            patch.setattr(repos.tasks, "checkpoint", interrupt)
            first = await system.worker(lanes=[RunLane.BACKGROUND], worker_id="first").run_once()
        assert first.lease_lost and len(model.calls) == (2 if pause == "after_first_query" else 4)
        clock.advance(system.config.lease_ttl_sec + 1)
        assert await system.scheduler.tick() == 1
        second = await system.worker(lanes=[RunLane.BACKGROUND], worker_id="second").run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        assert second.committed and task.status is TaskStatus.SUCCEEDED, task.error
        assert task.usage.model_calls == 5 and task.usage.tool_calls == 4
        assert 256 <= model.max_tokens_seen[0] < 30000
        assert len(await repos.verifications.list_for_task(task_id)) == 1
        messages = model.calls[-1].messages
        batch, = [m for m in messages if len(m.get("tool_calls", [])) == 2]
        replies = messages[messages.index(batch) + 1:][:2]
        assert [m["tool_call_id"] for m in replies] == [c["id"] for c in batch["tool_calls"]]
        assert replies[0]["is_error"] and "Duplicate query skipped" in replies[0]["content"]
        assert not replies[1].get("is_error")
        assert not any(m.get("kind") == "analysis_preflight" for m in model.calls[-1].messages)
        assert [tool.name for tool in model.calls[-1].tool_specs] == ["submit_result"]
        assert model.calls[-1].tool_choice is None


@pytest.mark.parametrize("complex_task", [True, False])
async def test_early_submit_recovers_once_and_simple_path_stays_unchanged(tmp_path, complex_task):
    source = tmp_path / "records.csv"
    source.write_text("item,score\nA,8\n", encoding="utf-8")

    def initial(ctx):
        assert any(m.get("kind") == "analysis_plan" for m in ctx.messages) == complex_task
        return tool_step(("data.connect", {"path": str(source), "name": "records"}))

    def early(ctx):
        if complex_task:
            assert "Pending analysis" in _plan(ctx)
        return result_step("Ready.")

    def fix(ctx):
        assert sum(m.get("kind") == "analysis_preflight" for m in ctx.messages) == 1
        return tool_step(analysis_artifact(ctx))

    script = [initial, tool_step(("data.query", {"sql": "SELECT item, score FROM records"})),
              early, fix, _submit]
    goal = "List items; show scores" if complex_task else "Show the table."
    task, _, _ = await run_analysis(tmp_path, source, script, goal=goal, required=["analysis"], model_calls=5)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 5 and task.usage.tool_calls == 3


async def test_no_response_retry_keeps_one_plan_then_records_real_progress(tmp_path):
    source = tmp_path / "records.csv"
    source.write_text("item,score\nA,8\n", encoding="utf-8")

    def connect(ctx):
        assert sum(m.get("kind") == "analysis_plan" for m in ctx.messages) == 1
        return tool_step(("data.connect", {"path": str(source), "name": "records"}))

    def query(ctx):
        assert "prepared fields" in _plan(ctx)
        return tool_step(("data.query", {"sql": "SELECT item, score FROM records"}))

    script = [ModelError("service unavailable", retryable=True, status_code=503, responded=True),
              connect, query, lambda ctx: tool_step(analysis_artifact(ctx)), _submit]
    task, _, _ = await run_analysis(tmp_path, source, script, goal="Show items; include scores.",
                                    required=["analysis"], model_calls=6)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 4 and task.usage.tool_calls == 3


async def test_partial_batch_replans_only_failed_goal(tmp_path):
    source = tmp_path / "records.csv"
    source.write_text("item,score\nA,8\nB,2\n", encoding="utf-8")

    def repair(ctx):
        assert "Query-linked [1]. Review unlinked [2]" in _plan(ctx)
        assert "Review failed calls" in _plan(ctx) and "missing_column" not in _plan(ctx)
        return tool_step(("data.query", {"sql": "SELECT item FROM records ORDER BY score LIMIT 1"}),
                         text="[goals 2]")

    def write(ctx):
        assert "Query-linked [1, 2]" in _plan(ctx) and len(query_refs(ctx)) == 2
        refs = "\n".join(query_refs(ctx))
        return tool_step(("artifacts.write", {
            "name": "analysis", "media_type": "text/markdown",
            "content": f"## Question\nRank by score.\n## Answer\nHighest A. Lowest B.\n## Evidence\n{refs}",
        }))

    script = [tool_step(("data.connect", {"path": str(source), "name": "records"})),
              tool_step(("data.query", {"sql": "SELECT item FROM records ORDER BY score DESC LIMIT 1"}),
                        ("data.query", {"sql": "SELECT missing_column FROM records"}), text="[goals 1;2]"),
              repair, write, _submit]
    task, _, _ = await run_analysis(tmp_path, source, script, goal="Which item scored highest? Which lowest?",
                                    required=["analysis"], model_calls=5)
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 5 and task.usage.tool_calls == 5
