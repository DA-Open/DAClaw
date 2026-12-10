"""Gateway regression tests for current read authorization and immutable receipts."""

import json

import pytest
import pytest_asyncio

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    ActionConflict,
    ActionStatus,
    Actor,
    AgentRole,
    ErrorCode,
    ExecutionContext,
    RunLane,
    TaskOrigin,
    TaskRequest,
    TaskStatus,
    ToolCall,
    ToolStatus,
    TriggerType,
)
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.tools.policy import UserGrant

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos  # noqa: F401
from .test_dialogue import clients, send
from .test_p2_acceptance import d2_flow
from .test_w4_http_ops import response_json

pytestmark = pytest.mark.asyncio
NEIGHBOR = Actor(scope_id=ACTOR.scope_id, actor_id="other-actor")
MARKER = "synthetic-source-before-revocation"
SOURCE = MARKER + " 中文尾部" * 1200


@pytest_asyncio.fixture
async def read_system(repos, tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts"),
        ScriptedModelAdapter([result_step("Dialogue-only synthetic result")]),
        repos=repos,
        clock=Clock(),
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(root)]}}}},
    )
    async with system.lifespan():
        yield system, root


async def _claim(system, key, actor=ACTOR, *, capability="document_draft@1"):
    task = await system.tasks.create(
        TaskRequest(request_key=key, goal="Read synthetic evidence", capability_ref=capability),
        actor,
        TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref="main@1", run_lane=RunLane.FOREGROUND,
                   trigger_type=TriggerType.USER),
    )
    lease = await system.tasks.claim("b1c-reader", [RunLane.FOREGROUND])
    assert lease is not None and lease.task_id == task.id
    return task, ExecutionContext(lease=lease, actor=actor, agent_role=task.agent_role, run_lane=task.run_lane)


def _call(tool, key, **args):
    return ToolCall(tool=tool, logical_key=key, args=args)


def _revoke_main(system):
    system.policy.users[ACTOR.scope_id][str(AgentRole.MAIN)] = UserGrant(paths=(), ref="synthetic-revocation")


def _check_refusal(outcome, status, error):
    assert outcome.status == status
    assert outcome.error is not None and outcome.error.code == error
    assert MARKER not in outcome.summary
    assert not outcome.artifact_refs and outcome.receipt_ref is None


async def _successful_action(system, task, call):
    action = await system.repos.actions.get(task.id, call.logical_key)
    assert action.status == ActionStatus.SUCCEEDED
    assert action.result_ref is not None and action.args_ref is not None
    return action


async def test_current_grant_controls_cached_file_and_artifact_pages(read_system, monkeypatch):
    system, root = read_system
    source = root / "source.txt"
    source.write_text(SOURCE, encoding="utf-8")
    task, execution = await _claim(system, "cached")
    file_call = _call("files.read", "read-file", path=str(source))
    first_file = await system.gateway.invoke(execution, file_call)
    assert first_file.status == ToolStatus.SUCCEEDED and MARKER in first_file.summary
    artifact_id, = first_file.artifact_refs
    artifact_call = _call("artifacts.read", "read-artifact", artifact_id=artifact_id)
    first_page = await system.gateway.invoke(execution, artifact_call)
    assert first_page.status == ToolStatus.SUCCEEDED and MARKER in first_page.summary
    artifact = await system.repos.artifacts.get(task.scope_id, artifact_id)
    assert await system.delivery.artifact_permitted(artifact)

    calls = (file_call, artifact_call)
    originals = [await _successful_action(system, task, call) for call in calls]
    receipts = [await system.artifacts.read(action.result_ref, ACTOR) for action in originals]
    before = (await system.tasks.get(task.scope_id, task.id)).usage
    assert before.tool_calls == 2

    async def unexpected_execute(call):
        pytest.fail(f"cached read invoked connector: {call.tool}")

    with monkeypatch.context() as patch:
        for name in ("files.read", "artifacts.read"):
            patch.setattr(system.gateway._connectors[name], "execute", unexpected_execute)
        assert await system.gateway.invoke(execution, file_call) == first_file
        assert await system.gateway.invoke(execution, artifact_call) == first_page
        _revoke_main(system)
        assert not await system.delivery.artifact_permitted(artifact)
        _check_refusal(await system.gateway.invoke(execution, file_call), ToolStatus.DENIED, ErrorCode.FORBIDDEN)
        _check_refusal(await system.gateway.invoke(execution, artifact_call), ToolStatus.FAILED, ErrorCode.NOT_FOUND)

    assert (await system.tasks.get(task.scope_id, task.id)).usage == before
    assert not await system.repos.usage.open_reservations(task.id)
    for call, original, receipt in zip(calls, originals, receipts, strict=True):
        assert await system.repos.actions.get(task.id, call.logical_key) == original
        assert await system.artifacts.read(original.result_ref, ACTOR) == receipt
    for call, status, code in (
        (file_call, ToolStatus.DENIED, ErrorCode.FORBIDDEN),
        (artifact_call, ToolStatus.FAILED, ErrorCode.NOT_FOUND),
    ):
        fresh = call.model_copy(update={"logical_key": call.logical_key + "-fresh"})
        _check_refusal(await system.gateway.invoke(execution, fresh), status, code)


async def test_tool_revocation_blocks_cached_read_with_path_still_granted(read_system):
    system, root = read_system
    source = root / "tool-revoked.txt"
    source.write_text(MARKER, encoding="utf-8")
    task, execution = await _claim(system, "tool-revoked")
    call = _call("files.read", "stable", path=str(source))
    assert (await system.gateway.invoke(execution, call)).status == ToolStatus.SUCCEEDED
    original = await _successful_action(system, task, call)
    before = (await system.tasks.get(task.scope_id, task.id)).usage

    system.policy.disabled_tools = frozenset({"files.read"})
    assert system.policy.check_path(source, scope_id=task.scope_id, role=task.agent_role).allowed
    outcome = await system.gateway.invoke(execution, call)
    _check_refusal(outcome, ToolStatus.DENIED, ErrorCode.FORBIDDEN)
    assert await system.repos.actions.get(task.id, call.logical_key) == original
    assert (await system.tasks.get(task.scope_id, task.id)).usage == before


async def test_revocation_during_read_settles_new_failure_without_rewriting_old_success(read_system, monkeypatch):
    system, root = read_system
    source = root / "changing.txt"
    source.write_text(SOURCE, encoding="utf-8")
    task, execution = await _claim(system, "in-flight")
    old_call = _call("files.read", "previous", path=str(source))
    assert (await system.gateway.invoke(execution, old_call)).status == ToolStatus.SUCCEEDED
    old_action = await _successful_action(system, task, old_call)
    old_receipt = await system.artifacts.read(old_action.result_ref, ACTOR)
    connector = system.gateway._connectors["files.read"]
    execute = connector.execute
    executed = []

    async def execute_then_revoke(authorized):
        outcome = await execute(authorized)
        assert outcome.status == ToolStatus.SUCCEEDED and MARKER in outcome.summary
        assert len(outcome.artifact_refs) == 1
        executed.extend(outcome.artifact_refs)
        _revoke_main(system)
        return outcome

    monkeypatch.setattr(connector, "execute", execute_then_revoke)
    before = (await system.tasks.get(task.scope_id, task.id)).usage
    new_call = old_call.model_copy(update={"logical_key": "in-flight"})
    outcome = await system.gateway.invoke(execution, new_call)
    _check_refusal(outcome, ToolStatus.FAILED, ErrorCode.FORBIDDEN)
    assert len(executed) == 1
    action = await system.repos.actions.get(task.id, new_call.logical_key)
    assert action.status == ActionStatus.FAILED and outcome.action_id == action.id
    assert action.result_ref is not None
    receipt = await system.artifacts.read(action.result_ref, ACTOR)
    record = json.loads(receipt.content)
    assert record["status"] == ToolStatus.FAILED
    assert MARKER not in json.dumps(record) and executed[0] not in json.dumps(record)
    assert not record.get("artifact_refs") and not record.get("receipt_ref")
    assert (await system.tasks.get(task.scope_id, task.id)).usage.tool_calls == before.tool_calls + 1
    assert not await system.repos.usage.open_reservations(task.id)
    assert await system.repos.actions.get(task.id, old_call.logical_key) == old_action
    assert await system.artifacts.read(old_action.result_ref, ACTOR) == old_receipt


@pytest.mark.parametrize("damage", ["missing", "changed"])
async def test_unreadable_cached_arguments_fail_closed_and_conflicts_remain_conflicts(read_system, monkeypatch, damage):
    system, root = read_system
    source = root / "first.txt"
    source.write_text(MARKER, encoding="utf-8")
    replacement = root / "second.txt"
    replacement.write_text("different input", encoding="utf-8")
    task, execution = await _claim(system, "damage")
    call = _call("files.read", "stable", path=str(source))
    assert (await system.gateway.invoke(execution, call)).status == ToolStatus.SUCCEEDED
    original = await _successful_action(system, task, call)
    args_artifact = await system.repos.artifacts.get(task.scope_id, original.args_ref)
    args_file = system.artifacts._file_of(args_artifact)
    if damage == "missing":
        args_file.unlink()
    else:
        args_file.write_text(json.dumps({"path": str(replacement)}), encoding="utf-8")

    async def unexpected_execute(authorized):
        pytest.fail(f"unusable cached arguments invoked connector: {authorized.tool}")

    monkeypatch.setattr(system.gateway._connectors["files.read"], "execute", unexpected_execute)
    before = (await system.tasks.get(task.scope_id, task.id)).usage
    refused = await system.gateway.invoke(execution, call)
    _check_refusal(refused, ToolStatus.FAILED, ErrorCode.TOOL_ERROR)
    with pytest.raises(ActionConflict):
        await system.gateway.invoke(execution, _call("files.read", "stable", path=str(replacement)))
    assert await system.repos.actions.get(task.id, call.logical_key) == original
    assert (await system.tasks.get(task.scope_id, task.id)).usage == before


@pytest.mark.parametrize("mismatch", ["actor", "scope", "role"])
async def test_execution_context_must_match_task_for_new_and_cached_reads(read_system, mismatch):
    system, root = read_system
    source = root / "identity.txt"
    source.write_text(MARKER, encoding="utf-8")
    task, execution = await _claim(system, "identity")
    call = _call("files.read", "stable", path=str(source))
    assert (await system.gateway.invoke(execution, call)).status == ToolStatus.SUCCEEDED
    changes = {
        "actor": {"actor": NEIGHBOR},
        "scope": {"actor": Actor(scope_id="other-scope", actor_id=ACTOR.actor_id)},
        "role": {"agent_role": AgentRole.PROACTIVE},
    }
    mismatched = execution.model_copy(update=changes[mismatch])
    before = (await system.tasks.get(task.scope_id, task.id)).usage
    original = await _successful_action(system, task, call)
    for logical_key in ("stable", "fresh"):
        outcome = await system.gateway.invoke(mismatched, call.model_copy(update={"logical_key": logical_key}))
        _check_refusal(outcome, ToolStatus.DENIED, ErrorCode.FORBIDDEN)
    assert await system.repos.actions.get(task.id, "fresh") is None
    assert await system.repos.actions.get(task.id, "stable") == original
    assert (await system.tasks.get(task.scope_id, task.id)).usage == before


@pytest.mark.parametrize("change", ["updated", "deleted"])
async def test_main_only_shared_artifact_keeps_snapshot_across_file_update_or_delete(read_system, change):
    system, root = read_system
    assert system.policy.user_grant(ACTOR.scope_id, AgentRole.PROACTIVE) is None
    source = root / "shared.txt"
    source.write_text(SOURCE, encoding="utf-8")
    _, owner_execution = await _claim(system, "shared-owner")
    file_call = _call("files.read", "read-file", path=str(source))
    first = await system.gateway.invoke(owner_execution, file_call)
    assert first.status == ToolStatus.SUCCEEDED
    ref, = first.artifact_refs
    if change == "updated":
        source.write_text("new contents", encoding="utf-8")
    else:
        source.unlink()

    assert await system.gateway.invoke(owner_execution, file_call) == first
    artifact = await system.repos.artifacts.get(ACTOR.scope_id, ref)
    assert await system.delivery.artifact_permitted(artifact)
    _, peer_execution = await _claim(system, "shared-peer", NEIGHBOR)
    page = await system.gateway.invoke(peer_execution, _call("artifacts.read", "shared-page", artifact_id=ref))
    assert page.status == ToolStatus.SUCCEEDED and MARKER in page.summary
    assert "new contents" not in page.summary


async def test_dialogue_result_is_private_even_within_the_same_scope(read_system):
    system, _ = read_system
    async with clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        request = await response_json(send(api, cid, "Synthetic private dialogue", "private"))
        report = await system.worker().run_once()
        assert report.task_id == request["task_id"] and report.status == TaskStatus.SUCCEEDED
        task = await system.tasks.get(ACTOR.scope_id, report.task_id)
        assert task.result_ref is not None
        assert (await peer.get(f"/artifacts/{task.result_ref}")).status_code == 404

    call = _call("artifacts.read", "private", artifact_id=task.result_ref)
    _, owner_execution = await _claim(system, "private-owner")
    owner_read = await system.gateway.invoke(owner_execution, call)
    assert owner_read.status == ToolStatus.SUCCEEDED and "Dialogue-only synthetic result" in owner_read.summary
    _, peer_execution = await _claim(system, "private-peer", NEIGHBOR)
    peer_read = await system.gateway.invoke(peer_execution, call)
    _check_refusal(peer_read, ToolStatus.DENIED, ErrorCode.FORBIDDEN)
    assert "Dialogue-only synthetic result" not in peer_read.summary


async def test_subscription_result_is_private_even_within_the_same_scope(tmp_path, repos):
    case, item = await d2_flow(tmp_path, repos)
    system = case.system
    async with system.lifespan():
        delivery = await repos.delivery.get(ACTOR.scope_id, item["id"])
        produced = await system.tasks.get(ACTOR.scope_id, delivery.task_id)
        assert produced.subscription_id == case.sub.id and produced.result_ref is not None
        call = _call("artifacts.read", "subscription", artifact_id=produced.result_ref)
        _, owner_execution = await _claim(system, "subscription-owner", capability="data_analysis@2")
        owner_read = await system.gateway.invoke(owner_execution, call)
        assert owner_read.status == ToolStatus.SUCCEEDED
        assert "232944.31" in owner_read.summary
        _, peer_execution = await _claim(system, "subscription-peer", NEIGHBOR, capability="data_analysis@2")
        peer_read = await system.gateway.invoke(peer_execution, call)
        _check_refusal(peer_read, ToolStatus.DENIED, ErrorCode.FORBIDDEN)
        assert "232944.31" not in peer_read.summary


@pytest.mark.parametrize("damage", ["missing_ref", "invalid_content"])
async def test_artifact_cannot_reuse_receipt_when_its_source_record_is_unavailable(read_system, monkeypatch, damage):
    system, root = read_system
    source = root / "producer.txt"
    source.write_text(SOURCE, encoding="utf-8")
    producer, execution = await _claim(system, "producer")
    file_call = _call("files.read", "produce", path=str(source))
    created = await system.gateway.invoke(execution, file_call)
    assert created.status == ToolStatus.SUCCEEDED
    artifact_id, = created.artifact_refs
    source_action = await _successful_action(system, producer, file_call)
    reader, reader_execution = await _claim(system, "independent-reader", NEIGHBOR)
    page = _call("artifacts.read", "page", artifact_id=artifact_id)
    first = await system.gateway.invoke(reader_execution, page)
    assert first.status == ToolStatus.SUCCEEDED and MARKER in first.summary
    reader_action = await _successful_action(system, reader, page)
    record = await system.artifacts.read(reader_action.result_ref, NEIGHBOR)
    before = (await system.tasks.get(reader.scope_id, reader.id)).usage
    if damage == "missing_ref":
        list_for_task = system.repos.actions.list_for_task

        async def missing_source_args(task_id):
            return [
                action.model_copy(update={"args_ref": None}) if action.id == source_action.id else action
                for action in await list_for_task(task_id)
            ]

        monkeypatch.setattr(system.repos.actions, "list_for_task", missing_source_args)
    else:
        metadata = await system.repos.artifacts.get(producer.scope_id, source_action.args_ref)
        system.artifacts._file_of(metadata).write_bytes(b'{"path":234}')

    # Once source proof is lost, a valid reader receipt cannot supply it.
    blocked = await system.gateway.invoke(reader_execution, page)
    _check_refusal(blocked, ToolStatus.FAILED, ErrorCode.NOT_FOUND)
    assert blocked.action_id == reader_action.id
    assert (await system.tasks.get(reader.scope_id, reader.id)).usage == before

    _revoke_main(system)
    fresh = page.model_copy(update={"logical_key": "new-page"})
    _check_refusal(await system.gateway.invoke(reader_execution, fresh), ToolStatus.FAILED, ErrorCode.NOT_FOUND)
    _check_refusal(await system.gateway.invoke(reader_execution, page), ToolStatus.FAILED, ErrorCode.NOT_FOUND)
    assert await system.repos.actions.get(reader.id, "page") == reader_action
    assert await system.artifacts.read(reader_action.result_ref, NEIGHBOR) == record


@pytest.mark.parametrize("tool", ["data.connect", "data.profile"])
async def test_cached_data_source_tool_rechecks_grant(read_system, monkeypatch, tool):
    system, root = read_system
    source = root / "dataset.csv"
    source.write_text("amount\n27\n54\n", encoding="utf-8")
    task, execution = await _claim(system, "data-source-grant", capability="data_card@1")
    call = _call(tool, "source", path=str(source))
    first = await system.gateway.invoke(execution, call)
    assert first.status == ToolStatus.SUCCEEDED and "amount" in first.summary
    original = await _successful_action(system, task, call)
    before = (await system.tasks.get(task.scope_id, task.id)).usage

    async def unexpected_execute(authorized):
        pytest.fail(f"read replay executed {authorized.tool}")

    monkeypatch.setattr(system.gateway._connectors[tool], "execute", unexpected_execute)
    assert await system.gateway.invoke(execution, call) == first
    _revoke_main(system)
    _check_refusal(await system.gateway.invoke(execution, call), ToolStatus.DENIED, ErrorCode.FORBIDDEN)
    fresh = call.model_copy(update={"logical_key": "fresh-source"})
    _check_refusal(await system.gateway.invoke(execution, fresh), ToolStatus.DENIED, ErrorCode.FORBIDDEN)
    assert await system.repos.actions.get(task.id, call.logical_key) == original
    assert (await system.tasks.get(task.scope_id, task.id)).usage == before
