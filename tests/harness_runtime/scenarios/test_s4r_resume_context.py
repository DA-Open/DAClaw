"""Budget trimming on a checkpoint keeps the authorized task context."""

import json

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import ErrorCode, Limits, StaleLease, TaskStatus
from harness.dialogue_context import context_messages
from harness.runtime import context_sizes, messages as msg
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import _trim_resumed_history
from harness.workspace_pages import PAGE_TOOL

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_h3b1_workspace import _paired_conversation
from .test_workspace_pages import _last_page, _manifest, _snapshot


_NOTICE = "Earlier checkpoint history was shortened to fit the task budget."


def test_cut_retains_initial_and_supplemental_frames_and_at_most_one_notice():
    initial = [msg.system("Project policies"), msg.user("Compare the records."),
               msg.user("An authorized source", kind="unrecognized_context_kind"),
               *context_messages({}, [], [], [])]
    old = {"role": "assistant", "content": "old history " * 400}
    incomplete = msg.Message(role="assistant", tool_calls=[msg.ToolCallPart(id="lost", name="demo")]).to_dict()
    result = {"role": "assistant", "content": "Recent response"}
    extra = msg.user("Additional inputs provided on resume:\n- artifact:current")
    history = [*initial, msg.user(_NOTICE), old, extra, incomplete, result]
    limit = context_sizes.measure([*initial, extra, result, msg.user(_NOTICE, kind="checkpoint_trim_notice")]).est_tokens

    cut = _trim_resumed_history(history, [], limit)
    assert cut[:len(initial)] == initial
    assert cut[len(initial)] == extra and cut[-1] == result
    assert sum(message["content"] == _NOTICE for message in cut) == 1
    assert history[len(initial)] == msg.user(_NOTICE)

    near_only = context_sizes.measure([*initial, extra, result]).est_tokens
    assert _trim_resumed_history(cut, [], near_only) == [*initial, extra, result]
    reminder = msg.user("Budget reminder: enough for a reply.", kind="budget_reminder")
    assert _trim_resumed_history([*cut, reminder], [], near_only) == [*initial, extra, result]
    assert _trim_resumed_history(cut, [], limit) == cut
    assert _trim_resumed_history(cut, [], 1) == [*initial, extra]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "max_tokens"), [
    ("trim", 6600), ("cannot-fit", 5000), ("revoked", 6600), ("ample", 100000),
])
async def test_real_workspace_checkpoint_preserves_current_sources_and_tool_pairs(repos, tmp_path, monkeypatch,
                                                                                case, max_tokens):
    """The two model steps make real read actions before the Worker loses its lease."""
    path = "区域/同名记录.txt"
    old_marker = "EARLIER-PAGE"
    tail = "尾页当前数值 57"
    data = (old_marker.ljust(4096, "x") + tail).encode()

    def first(context):
        ref = _manifest(context)["snapshot_id"]
        assert old_marker not in str(context.messages)
        return tool_step((PAGE_TOOL, {"snapshot_id": ref, "byte_cursor": "start"}))

    def second(context):
        ref = _manifest(context)["snapshot_id"]
        content, first_page = _last_page(context)
        assert old_marker in content and tail not in content
        args = {"snapshot_id": ref, "byte_cursor": first_page["next_cursor"]}
        return tool_step((PAGE_TOOL, args), (PAGE_TOOL, args))

    model = ScriptedModelAdapter([first, second, result_step("核对结果 57")], max_output_tokens=256)
    clock = Clock()
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", default_limits=Limits(max_total_tokens=max_tokens)),
        model, repos=repos, clock=clock,
        policy_spec={"users": {ACTOR.scope_id: {"main": {"tools": [PAGE_TOOL]}}},
                     "features": {ACTOR.scope_id: {"local_devices": True, "workspace_pages": True}}},
    )
    save = repos.tasks.checkpoint
    saved = None

    async def interrupt_after_near_pair(lease, ref, now):
        nonlocal saved
        await save(lease, ref, now)
        shot = json.loads((await system.artifacts.read(ref, ACTOR)).content)
        if shot["checkpoint"]["stage"] == "tools_completed" and shot["checkpoint"]["step_id"].endswith(".step-2"):
            saved = shot
            raise StaleLease("test interruption after completing the second tool round")

    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, token, binding = await _paired_conversation(api)
        snapshot, accepted = await _snapshot(api, token, cid, binding, data, "s4r", path=path)
        task_id = accepted["task_id"]
        with monkeypatch.context() as interruption:
            interruption.setattr(repos.tasks, "checkpoint", interrupt_after_near_pair)
            first_attempt = await system.worker(worker_id="first").run_once()
        assert first_attempt.lease_lost and saved, first_attempt.error
        assert len(model.calls) == 2
        before = await system.tasks.get(ACTOR.scope_id, task_id)
        originals = await repos.actions.list_for_task(task_id)
        assert len(originals) == 3 and len(saved["checkpoint"]["completed_action_ids"]) == 3
        if case == "revoked":
            assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        clock.advance(61)
        assert await repos.tasks.reclaim_expired(clock(), 3) == 1

        resumed = await system.worker(worker_id="resumed").run_once()
        after = await system.tasks.get(ACTOR.scope_id, task_id)
        assert resumed.committed
        assert await repos.actions.list_for_task(task_id) == originals
        if case in ("cannot-fit", "revoked"):
            assert after.status is TaskStatus.FAILED and len(model.calls) == 2
            assert after.error.code is (ErrorCode.BUDGET_EXHAUSTED if case == "cannot-fit" else ErrorCode.INTERNAL)
            assert after.usage == before.usage and after.result_ref is None
            return

        assert after.status is TaskStatus.SUCCEEDED, resumed.error
        assert after.usage.model_calls == before.usage.model_calls + 1
        measured = model.calls[-1]
        assert _manifest(measured)["file_sha256"] == snapshot["file_sha256"]
        assert _manifest(measured)["relative_path"] == path
        assert measured.messages[:len(model.calls[0].messages)] == model.calls[0].messages
        near_frames = [message for message in measured.messages if message["role"] in ("assistant", "tool")]
        assert len(near_frames) >= 3, (before.usage, measured.remaining_budget)
        near_assistant, *near_replies = near_frames[-3:]
        assert near_assistant["role"] == "assistant"
        assert [call["id"] for call in near_assistant["tool_calls"]] == [m["tool_call_id"] for m in near_replies]
        assert all(tail in reply["content"] for reply in near_replies)
        if case == "trim":
            assert old_marker not in str(measured.messages)
            assert sum(message.get("content") == _NOTICE for message in measured.messages) == 1
        else:
            assert measured.messages == saved["messages"]
