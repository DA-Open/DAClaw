"""A restored checkpoint never re-exposes ordinary read receipts after revocation."""

import json
from unittest.mock import AsyncMock

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.context.resume import CheckpointReadGuard, CheckpointUnreadable
from harness.contracts import Action, ActionStatus, AgentRole, Checkpoint, StaleLease, TaskStatus, ToolCall
from harness.runtime import messages as msg
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.policy import UserGrant

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import make_task, repos
from .test_worker import DRAFT, submit, written_id

pytestmark = pytest.mark.asyncio
_MARKER = "synthetic read evidence"
_TTL = 60


def _read_saved_artifact(context):
    receipt = context.messages[-1]["content"]
    ref = next(line.removeprefix("artifacts: ") for line in receipt.splitlines() if line.startswith("artifacts: "))
    return tool_step(("artifacts.read", {"artifact_id": ref}))


@pytest.mark.parametrize("artifact_page", [False, True], ids=["file", "artifact-page"])
@pytest.mark.parametrize("revoked", [False, True], ids=["granted", "revoked"])
async def test_worker_rechecks_read_history_before_restoring_pending_write(tmp_path, repos, monkeypatch,
                                                                          artifact_page, revoked):
    root = tmp_path / "source"
    root.mkdir()
    source = root / "brief.txt"
    source.write_text(_MARKER + ("数据" * 3100 if artifact_page else ""), encoding="utf-8")
    pending_write = tool_step(("artifacts.write", {"name": "draft", "content": DRAFT}), text=_MARKER)
    pending_write.message["reasoning"] = f"Earlier evidence was {_MARKER}"
    script = [tool_step(("files.read", {"path": str(source)}))]
    if artifact_page:
        script.append(_read_saved_artifact)
    model = ScriptedModelAdapter(script + [pending_write, lambda ctx: result_step("done", {"draft": written_id(ctx)})])
    clock = Clock()
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", lease_ttl_sec=_TTL),
        model,
        repos=repos,
        clock=clock,
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(root)]}}}},
    )
    captured = None
    save = repos.tasks.checkpoint

    async def lose_lease_before_pending_write(lease, ref, now):
        nonlocal captured
        stored = await save(lease, ref, now)
        checkpoint = json.loads((await system.artifacts.read(ref, ACTOR)).content)
        if checkpoint["checkpoint"]["pending_calls"]:
            pending = checkpoint["checkpoint"]["pending_calls"][0]
            if pending["tool"] == "artifacts.write":
                captured = checkpoint
                raise StaleLease("test interruption after persisting the next pending tool")
        return stored

    async with system.lifespan():
        task = await submit(system)
        with monkeypatch.context() as interruption:
            interruption.setattr(repos.tasks, "checkpoint", lose_lease_before_pending_write)
            first = await system.worker(worker_id="first").run_once()
        assert first.lease_lost and captured
        assert _MARKER in captured["messages"][-1]["reasoning"]
        assert _MARKER in captured["messages"][-2]["content"]
        expected_tools = ["files.read", "artifacts.read"] if artifact_page else ["files.read"]
        originals = await repos.actions.list_for_task(task.id)
        assert sorted(action.tool for action in originals) == sorted(expected_tools)
        assert all(action.status is ActionStatus.SUCCEEDED for action in originals)
        spent = (await repos.tasks.get(task.scope_id, task.id)).usage
        model_calls = len(model.calls)
        if revoked:
            system.policy.users[ACTOR.scope_id][AgentRole.MAIN] = UserGrant(paths=())
        clock.advance(_TTL + 1)
        assert await repos.tasks.reclaim_expired(clock(), 3) == 1

        report = await system.worker(worker_id="resumed").run_once()
        assert report.committed
        if revoked:
            assert report.status is TaskStatus.FAILED
            assert "checkpoint read source is no longer accessible" in report.error
            assert _MARKER not in report.error
            assert len(model.calls) == model_calls
            assert await repos.actions.list_for_task(task.id) == originals
            assert (await repos.tasks.get(task.scope_id, task.id)).usage == spent
        else:
            assert report.status is TaskStatus.SUCCEEDED, report
            assert len(model.calls) == model_calls + 1
            assert _MARKER in str(model.calls[-1].messages)
            actions = await repos.actions.list_for_task(task.id)
            write, = [action for action in actions if action.tool == "artifacts.write"]
            assert write.status is ActionStatus.SUCCEEDED
            assert [action for action in actions if action.id != write.id] == originals
            assert (await system.artifacts.read(report.result_ref, ACTOR)).content.decode() == DRAFT


async def test_receipt_coverage_uses_durable_identity_across_duplicate_or_trimmed_history():
    task = make_task()
    call = ToolCall(tool="files.read", logical_key="step-1.0", args={"path": "brief.txt"})
    action = Action(
        task_id=task.id, attempt_id="attempt-1", tool=call.tool, logical_key=call.logical_key,
        request_hash=call.request_hash(), read_only=True, status=ActionStatus.SUCCEEDED,
    )
    transcript = [
        message
        for native_id in ("first", "cached")
        for message in (
            msg.Message(role="assistant", tool_calls=[msg.ToolCallPart(id=native_id, name=call.tool, args=call.args)]),
            msg.Message.model_validate(msg.tool_result(native_id, call.tool, _MARKER)),
        )
    ]
    actions = AsyncMock()
    actions.list_for_task.return_value = [action]
    allow_action = AsyncMock(return_value=True)
    guard = CheckpointReadGuard(actions, frozenset({"files.read"}), allow_action, AsyncMock(return_value=True))
    checkpoint = Checkpoint(stage="tools_completed", step_id="step-1", completed_action_ids=[action.id])

    await guard.check(task, checkpoint, transcript)
    allow_action.assert_awaited_once_with(task, action)

    allow_action.return_value = False
    with pytest.raises(CheckpointUnreadable, match="no longer accessible"):
        await guard.check(task, checkpoint, [])  # the earlier transcript was trimmed
    allow_action.return_value = True
    legacy = [m.model_copy(update={"name": None}) if m.role == "tool" else m for m in transcript]
    await guard.check(task, checkpoint, legacy)
    with pytest.raises(CheckpointUnreadable, match="no durable action record"):
        await guard.check(task, checkpoint.model_copy(update={"completed_action_ids": []}), legacy)
    actions.list_for_task.return_value = []
    with pytest.raises(CheckpointUnreadable, match="action records are unavailable"):
        await guard.check(task, checkpoint, transcript)


async def test_pre_tool_checkpoint_rechecks_success_saved_before_checkpoint_advanced():
    task = make_task()
    call = ToolCall(tool="files.read", logical_key="step-1.0", args={"path": "brief.txt"})
    action = Action(
        task_id=task.id, attempt_id="attempt-1", tool=call.tool, logical_key=call.logical_key,
        request_hash=call.request_hash(), read_only=True, status=ActionStatus.SUCCEEDED,
    )
    actions = AsyncMock()
    actions.list_for_task.return_value = [action]
    allow_action = AsyncMock(return_value=False)
    guard = CheckpointReadGuard(actions, frozenset({"files.read"}), allow_action, AsyncMock(return_value=True))
    checkpoint = Checkpoint(stage="tools_pending", step_id="step-1", pending_calls=[call])

    with pytest.raises(CheckpointUnreadable, match="no longer accessible"):
        await guard.check(task, checkpoint, [])
    allow_action.assert_awaited_once_with(task, action)

    allow_action.reset_mock()
    conflicting = call.model_copy(update={"args": {"path": "different.txt"}})
    await guard.check(task, checkpoint.model_copy(update={"pending_calls": [conflicting]}), [])
    allow_action.assert_not_awaited()  # the existing Gateway conflict check remains authoritative
