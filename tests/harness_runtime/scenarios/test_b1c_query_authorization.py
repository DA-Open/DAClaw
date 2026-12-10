"""Verify query lineage without replaying the query or reconnecting its inputs."""

from pathlib import Path

import pytest

from harness.agents.main import MAIN_PROFILE
from harness.app import build_system
from harness.config import HarnessConfig
from harness.context.resume import CheckpointUnreadable
from harness.contracts import (
    ActionConflict,
    ActionStatus,
    AgentRole,
    ErrorCode,
    EventType,
    ExecutionContext,
    RunLane,
    TaskOrigin,
    TaskOutcome,
    TaskRequest,
    TaskStatus,
    ToolCall,
    ToolStatus,
    TriggerType,
)
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.connectors import data

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos

pytestmark = pytest.mark.asyncio

QUERY = ToolCall(
    tool="data.query",
    logical_key="step-3.0",
    args={"sql": "SELECT SUM(units) AS units FROM first_sales"},
)


def _system(root, repos, clock, paths, *, model=None, disabled=(), versioned=False):
    grants = {"paths": [str(path) for path in paths]}
    roles = {"main": grants}
    if versioned:
        roles["proactive"] = grants
    return build_system(
        HarnessConfig(artifact_root=root / "artifacts", data_version_root=root / "versions" if versioned else None),
        model or ScriptedModelAdapter(),
        repos=repos,
        clock=clock,
        policy_spec={
            "users": {ACTOR.scope_id: roles},
            "disabled_tools": list(disabled),
        },
    )


def _source(root: Path, name: str) -> Path:
    folder = root / name
    folder.mkdir()
    source = folder / "sales.csv"
    source.write_text("units\n1\n2\n", encoding="utf-8")
    return source


def _connect(source, name, step):
    return ToolCall(
        tool="data.connect", logical_key=f"step-{step}.0", args={"path": str(source), "name": name},
    )


async def _begin(system):
    task = await system.tasks.create(
        TaskRequest(request_key="query-auth", goal="Count sales", capability_ref="data_analysis@1"),
        ACTOR,
        TaskOrigin(
            agent_role=AgentRole.MAIN,
            agent_profile_ref=MAIN_PROFILE.ref,
            run_lane=RunLane.FOREGROUND,
            trigger_type=TriggerType.USER,
        ),
    )
    lease = await system.tasks.claim("first", [RunLane.FOREGROUND])
    assert lease is not None and lease.task_id == task.id
    return task, ExecutionContext(lease=lease, actor=ACTOR, agent_role=AgentRole.MAIN, run_lane=RunLane.FOREGROUND)


def _forbid_execution(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("query replay authorization invoked a connector or SQL")

    monkeypatch.setattr(data.DataConnector, "execute", forbidden)
    monkeypatch.setattr(data.DataConnector, "restore", forbidden)
    monkeypatch.setattr(data, "query_readonly", forbidden)


@pytest.mark.parametrize(
    ("revocation", "status", "second_step"),
    [
        ("path", ToolStatus.FAILED, 2),
        ("data.connect", ToolStatus.FAILED, 2),
        ("data.query", ToolStatus.DENIED, 2),
        # A Gateway caller's keys can be numbered differently from execution.
        ("path", ToolStatus.FAILED, 4),
    ],
)
async def test_cached_query_checks_all_original_catalog_sources(
    tmp_path, repos, monkeypatch, revocation, status, second_step,
):
    clock = Clock()
    first, second = (_source(tmp_path, name) for name in ("first", "second"))
    initial = _system(tmp_path, repos, clock, [first.parent, second.parent])
    async with initial.lifespan():
        task, execution = await _begin(initial)
        connected = []
        for source, step in ((first, 1), (second, second_step)):
            call = _connect(source, f"{source.parent.name}_sales", step)
            outcome = await initial.gateway.invoke(execution, call)
            assert outcome.status is ToolStatus.SUCCEEDED
            connected.append(outcome.action_id)
        original = await initial.gateway.invoke(execution, QUERY)
        assert original.status is ToolStatus.SUCCEEDED and len(original.artifact_refs) == 2
        events = await repos.events.list(task.scope_id, task_id=task.id)
        assert [event.payload["action_id"] for event in events if event.type is EventType.TOOL_ACTION] == [
            *connected, original.action_id,
        ]
        assert await initial.gateway.invoke(execution, QUERY) == original
        row = await repos.actions.get(task.id, QUERY.logical_key)
        usage = (await repos.tasks.get(task.scope_id, task.id)).usage
        await initial.tasks.commit(execution.lease, TaskOutcome(status=TaskStatus.QUEUED))

    # The second source was registered in the catalog even though the query
    # selected only first_sales. Any of these changes invalidates the reuse.
    _forbid_execution(monkeypatch)
    paths = [first.parent] if revocation == "path" else [first.parent, second.parent]
    disabled = () if revocation == "path" else (revocation,)
    restarted = _system(tmp_path, repos, clock, paths, disabled=disabled)
    async with restarted.lifespan():
        lease = await restarted.tasks.claim("second", [RunLane.FOREGROUND])
        cached = await restarted.gateway.invoke(execution.model_copy(update={"lease": lease}), QUERY)
        assert cached.status is status
        assert cached.error.code is ErrorCode.FORBIDDEN
        assert not cached.summary and not cached.artifact_refs and cached.receipt_ref is None
    assert (await repos.actions.get(task.id, QUERY.logical_key)) == row
    assert row.status is ActionStatus.SUCCEEDED and row.result_ref
    assert (await repos.tasks.get(task.scope_id, task.id)).usage == usage
    events = await repos.events.list(task.scope_id, task_id=task.id)
    assert [event.payload["action_id"] for event in events if event.type is EventType.TOOL_ACTION] == [
        *connected, original.action_id,
    ]


async def test_later_connection_does_not_become_an_input_to_earlier_cached_query(tmp_path, repos, monkeypatch):
    clock = Clock()
    first, second = (_source(tmp_path, name) for name in ("first", "second"))
    initial = _system(tmp_path, repos, clock, [first.parent, second.parent])
    async with initial.lifespan():
        task, execution = await _begin(initial)
        assert (await initial.gateway.invoke(execution, _connect(first, "first_sales", 1))).status is ToolStatus.SUCCEEDED
        original = await initial.gateway.invoke(execution, QUERY)
        assert original.status is ToolStatus.SUCCEEDED
        assert (await initial.gateway.invoke(execution, _connect(second, "second_sales", 4))).status is ToolStatus.SUCCEEDED
        usage = (await repos.tasks.get(task.scope_id, task.id)).usage
        await initial.tasks.commit(execution.lease, TaskOutcome(status=TaskStatus.QUEUED))

    # The ordinary CSV disappearing is not a permissions change. The only
    # revoked path here was connected *after* the immutable query ran.
    first.unlink()
    _forbid_execution(monkeypatch)
    restarted = _system(tmp_path, repos, clock, [first.parent])
    async with restarted.lifespan():
        lease = await restarted.tasks.claim("second", [RunLane.FOREGROUND])
        cached = await restarted.gateway.invoke(execution.model_copy(update={"lease": lease}), QUERY)
        assert cached == original
    assert (await repos.tasks.get(task.scope_id, task.id)).usage == usage


async def test_cached_query_checks_registered_versions_logical_source_grant(tmp_path, repos, monkeypatch):
    clock = Clock()
    source = _source(tmp_path, "first")
    version_root = tmp_path / "versions"
    initial = _system(tmp_path, repos, clock, [source.parent, version_root], versioned=True)

    async def version_contents(units):
        yield f"units\n{units}\n".encode()

    async with initial.lifespan():
        versions = initial.proactive.versions
        version = await versions.upload(ACTOR.scope_id, str(source), "first", version_contents(5))
        physical = Path(version.payload["version_path"])
        assert physical.is_file() and physical.is_relative_to(version_root)
        task, execution = await _begin(initial)
        assert (await initial.gateway.invoke(execution, _connect(physical, "first_sales", 1))).status is ToolStatus.SUCCEEDED
        original = await initial.gateway.invoke(execution, QUERY)
        assert original.status is ToolStatus.SUCCEEDED
        row = await repos.actions.get(task.id, QUERY.logical_key)
        usage = (await repos.tasks.get(task.scope_id, task.id)).usage

        newer = await versions.upload(ACTOR.scope_id, str(source), "second", version_contents(13))
        assert newer.payload["version_path"] != str(physical)
        _forbid_execution(monkeypatch)
        assert (await initial.gateway.invoke(execution, QUERY)) == original
        await initial.tasks.commit(execution.lease, TaskOutcome(status=TaskStatus.QUEUED))

    # Permission to read the immutable copy still includes its logical source.
    restarted = _system(tmp_path, repos, clock, [version_root], versioned=True)
    async with restarted.lifespan():
        lease = await restarted.tasks.claim("second", [RunLane.FOREGROUND])
        cached = await restarted.gateway.invoke(execution.model_copy(update={"lease": lease}), QUERY)
        assert cached.status is ToolStatus.FAILED
        assert cached.error.code is ErrorCode.FORBIDDEN
        assert not cached.artifact_refs and not cached.summary
    assert await repos.actions.get(task.id, QUERY.logical_key) == row
    assert (await repos.tasks.get(task.scope_id, task.id)).usage == usage


@pytest.mark.parametrize("source_record", ["args_ref", "result_ref"])
async def test_unreadable_connection_record_denies_cached_query_without_masking_conflict(
    tmp_path, repos, monkeypatch, source_record,
):
    clock = Clock()
    source = _source(tmp_path, "first")
    system = _system(tmp_path, repos, clock, [source.parent])
    async with system.lifespan():
        task, execution = await _begin(system)
        call = _connect(source, "first_sales", 1)
        assert (await system.gateway.invoke(execution, call)).status is ToolStatus.SUCCEEDED
        original = await system.gateway.invoke(execution, QUERY)
        assert original.status is ToolStatus.SUCCEEDED
        original_row = await repos.actions.get(task.id, QUERY.logical_key)
        usage = (await repos.tasks.get(task.scope_id, task.id)).usage
        connection = await repos.actions.get(task.id, call.logical_key)
        metadata = await repos.artifacts.get(task.scope_id, getattr(connection, source_record))
        stored = system.artifacts._file_of(metadata)
        assert stored.is_relative_to(tmp_path / "artifacts")
        stored.write_bytes(b"corrupt test artifact")
        _forbid_execution(monkeypatch)

        cached = await system.gateway.invoke(execution, QUERY)
        assert cached.status is ToolStatus.FAILED and cached.action_id == original.action_id
        assert cached.error.code is ErrorCode.TOOL_ERROR
        assert not cached.summary and not cached.artifact_refs and cached.receipt_ref is None
        conflicting = QUERY.model_copy(update={"args": {"sql": "SELECT 0"}})
        with pytest.raises(ActionConflict):
            await system.gateway.invoke(execution, conflicting)
        assert (await repos.actions.get(task.id, QUERY.logical_key)) == original_row
        assert (await repos.tasks.get(task.scope_id, task.id)).usage == usage


async def test_new_query_without_connect_keeps_its_connector_error(tmp_path, repos):
    clock = Clock()
    system = _system(tmp_path, repos, clock, [tmp_path])
    async with system.lifespan():
        task, execution = await _begin(system)
        outcome = await system.gateway.invoke(execution, QUERY)
        assert outcome.status is ToolStatus.FAILED
        assert outcome.error.code is ErrorCode.INVALID_REQUEST
        assert "connect a table with data.connect" in outcome.error.message
        row, = await repos.actions.list_for_task(task.id)
        assert row.status is ActionStatus.FAILED
        assert (await repos.tasks.get(task.scope_id, task.id)).usage.tool_calls == 1


@pytest.mark.parametrize("revocation", ["source", "data.query"])
async def test_query_checkpoint_blocks_revocation_before_replaying_or_calling_model(
    tmp_path, repos, monkeypatch, revocation,
):
    clock = Clock()
    source = _source(tmp_path, "first")
    model = ScriptedModelAdapter([
        tool_step(("data.connect", {"path": str(source), "name": "first_sales"})),
        tool_step(("data.query", QUERY.args)),
        result_step("Synthetic completed query."),
    ])
    initial = _system(tmp_path, repos, clock, [source.parent], model=model)
    async with initial.lifespan():
        task, execution = await _begin(initial)
        current = await repos.tasks.get(task.scope_id, task.id)
        context = await initial.builder.build(current, MAIN_PROFILE, execution.lease)
        await initial.runner.run(context, MAIN_PROFILE, execution)
        rows = await repos.actions.list_for_task(task.id)
        assert len(rows) == 2 and all(row.status is ActionStatus.SUCCEEDED for row in rows)
        current = await repos.tasks.get(task.scope_id, task.id)
        assert current.checkpoint_ref
        await initial.tasks.commit(execution.lease, TaskOutcome(status=TaskStatus.QUEUED))

    _forbid_execution(monkeypatch)
    resumed_model = ScriptedModelAdapter()
    restarted = _system(tmp_path, repos, clock, [source.parent], model=resumed_model)
    async with restarted.lifespan():
        lease = await restarted.tasks.claim("second", [RunLane.FOREGROUND])
        current = await repos.tasks.get(task.scope_id, task.id)
        # The normal authorized checkpoint still contains the original query receipt.
        clean = await restarted.builder.build(current, MAIN_PROFILE, lease)
        assert clean.checkpoint and any(
            m.get("name") == "data.query" and "query_ref:" in m["content"] for m in clean.messages
        )
        await restarted.tasks.commit(lease, TaskOutcome(status=TaskStatus.QUEUED))

    paths = [tmp_path / "unrelated"] if revocation == "source" else [source.parent]
    disabled = ("data.query",) if revocation == "data.query" else ()
    revoked = _system(tmp_path, repos, clock, paths, model=resumed_model, disabled=disabled)
    async with revoked.lifespan():
        lease = await revoked.tasks.claim("third", [RunLane.FOREGROUND])
        current = await repos.tasks.get(task.scope_id, task.id)
        with pytest.raises(CheckpointUnreadable):
            await revoked.builder.build(current, MAIN_PROFILE, lease)
    assert not resumed_model.calls
    assert await repos.actions.list_for_task(task.id) == rows


async def test_new_attempt_can_restore_connection_from_legacy_result_without_table_map(tmp_path, repos, monkeypatch):
    clock = Clock()
    source = _source(tmp_path, "first")
    system = _system(tmp_path, repos, clock, [source.parent])
    async with system.lifespan():
        task, execution = await _begin(system)
        connector = system.gateway._connectors["data.connect"]
        execute = connector.execute

        async def legacy_execute(authorized):
            result = await execute(authorized)
            assert result.status is ToolStatus.SUCCEEDED and result.data["tables"]
            legacy_data = {key: value for key, value in result.data.items() if key != "tables"}
            return result.model_copy(update={"data": legacy_data})

        monkeypatch.setattr(connector, "execute", legacy_execute)
        assert (await system.gateway.invoke(execution, _connect(source, "first_sales", 1))).status is ToolStatus.SUCCEEDED
        await system.tasks.commit(execution.lease, TaskOutcome(status=TaskStatus.QUEUED))

    restarted = _system(tmp_path, repos, clock, [source.parent])
    async with restarted.lifespan():
        lease = await restarted.tasks.claim("second", [RunLane.FOREGROUND])
        assert lease is not None and lease.task_id == task.id
        execution = execution.model_copy(update={"lease": lease})
        result = await restarted.gateway.invoke(execution, QUERY)
        assert result.status is ToolStatus.SUCCEEDED
        assert "| 3 |" in result.summary
        assert await restarted.gateway.invoke(execution, QUERY) == result
