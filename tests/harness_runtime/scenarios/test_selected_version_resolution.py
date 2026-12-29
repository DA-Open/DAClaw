"""Dialogue queries must use the selected registration, even if its original changes."""
import json
from datetime import timedelta
from pathlib import Path

import pytest

from harness.contracts import AgentRole, ErrorCode, TaskStatus
from harness.personal import dataset_versions
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.tools.gateway import _ReadBlocked
from harness.tools.policy import UserGrant

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, response_json, send, setup, upload
from .test_w5_da1_analysis import annotated, outlet, query_refs, query_rows
from .test_w6_s4b_memory import result, write


@pytest.mark.asyncio
async def test_selected_directory_query_uses_exact_current_pair(tmp_path, repos, monkeypatch):
    path = tmp_path / "loads.csv"
    original = b"units\n7\n"
    path.write_bytes(original)

    def answer(ctx):
        ref, = query_refs(ctx)
        (period, value), = query_rows(ctx, ref)
        assert value == "7"
        return write(f"Units {annotated(value, outlet('units', ref, 'total', 0, period))}.")

    steps = [
        tool_step(("data.connect", {"path": str(path)})),
        tool_step(("data.query", {"sql": "SELECT 'current' AS period, SUM(units) AS total FROM loads"})),
        answer, lambda ctx: result(ctx, "recompute"),
    ]
    model = ScriptedModelAdapter(steps * 2)
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        pid = (await response_json(api.post("/projects", json={"name": "loads"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        await upload(api, path, "first", original)
        source = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(path)}))
        request = await response_json(send(api, cid, "Total units", "sum", mode="analysis", source_ids=[source["id"]]))
        path.write_bytes(b"units\n999\n")
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED

        task = await system.tasks.get(ACTOR.scope_id, request["task_id"])
        resolve = system.dialogue.transform.versions.resolve_task_read
        file, event = task.input_refs
        frozen = Path(file.removeprefix("file:"))
        assert await resolve(task, path) == await resolve(task, frozen) == frozen
        assert await resolve(task.model_copy(update={"request_key": "ordinary"}), path) == path
        for refs in ([f"file:{path}", event], [file, event, file, event]):
            with pytest.raises(PermissionError):
                await resolve(task.model_copy(update={"input_refs": refs}), path)

        grants = system.policy.users[ACTOR.scope_id]
        previous = grants[AgentRole.MAIN]
        for only in (path, frozen):
            grants[AgentRole.MAIN] = UserGrant(paths=(str(only),))
            with pytest.raises(PermissionError):
                await resolve(task, path)
        grants[AgentRole.MAIN] = previous

        # Identical bytes can reuse the physical path but never the old event.
        await upload(api, path, "second", original)
        with pytest.raises(PermissionError):
            await resolve(task, path)
        again = await response_json(send(api, cid, "Total units again", "sum-again",
                                         mode="analysis", source_ids=[source["id"]]))
        current = await system.tasks.get(ACTOR.scope_id, again["task_id"])
        assert current.input_refs[0] == file and current.input_refs[1] != event
        assert await resolve(current, path) == await resolve(current, frozen) == frozen
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED

        digest = dataset_versions.file_digest

        def replace_after_read(target):
            value = digest(target)
            replacement = target.with_suffix(".tmp")
            replacement.write_bytes(b"units\n8\n")
            target.chmod(0o600)
            replacement.replace(target)
            return value

        # Hashing runs in a worker thread. The name must still identify the file that was read.
        monkeypatch.setattr(dataset_versions, "file_digest", replace_after_read)
        with pytest.raises(PermissionError):
            await resolve(current, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["files.read", "data.profile", "data.connect"])
async def test_an_unmodified_second_source_cannot_mask_stale_preview_bytes(tmp_path, repos, tool):
    first, second = tmp_path / "orders.csv", tmp_path / "prices.csv"
    first.write_bytes(b"sku\napple\napple\nberry\n")
    second.write_bytes(b"sku,price\napple,7\nberry,8\n")
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        pid = (await response_json(api.post("/projects", json={"name": "sales"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        ids = []
        for path in (first, second):
            await upload(api, path, path.name, path.read_bytes())
            row = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(path)}))
            ids.append(row["id"])
        turn = await response_json(send(api, cid, "Check the leading SKU price", "sale", mode="analysis", source_ids=ids))
        task = await system.tasks.get(ACTOR.scope_id, turn["task_id"])
        frozen = Path(task.input_refs[0].removeprefix("file:"))
        frozen.chmod(0o600)
        frozen.write_bytes(b"sku\napple\nberry\nberry\n")
        model._script.append(tool_step((tool, {"path": str(first if tool == "files.read" else frozen)})))
        report = await system.worker().run_once()
        assert report.status is TaskStatus.FAILED
        action, = [a for a in await repos.actions.list_for_task(task.id) if a.tool == tool]
        receipt = json.loads((await system.artifacts.read(action.result_ref, ACTOR)).content)
        assert receipt["error"]["code"] == "forbidden"
        assert not receipt.get("artifact_refs") and not receipt.get("data")


@pytest.mark.asyncio
async def test_scheduler_processing_does_not_replace_a_selected_version(tmp_path, repos, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    path = tmp_path / "current.csv"
    path.write_bytes(b"units\n7\n")
    async with system.lifespan(), clients(system) as (api, _, __):
        pid = (await response_json(api.post("/projects", json={"name": "loads"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        await upload(api, path, "first", path.read_bytes())
        source = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(path)}))
        turn = await response_json(send(api, cid, "Count", "count", mode="analysis", source_ids=[source["id"]]))
        task = await system.tasks.get(ACTOR.scope_id, turn["task_id"])
        file, ref = task.input_refs
        versions = system.dialogue.transform.versions
        store = versions.subscriptions
        event = await store.event(task.scope_id, ref.removeprefix("dataset-version:"))
        processed = (event.processed_at or event.received_at) + timedelta(seconds=10)
        registration = store.version_registration

        async def during_read(scope, value):
            await store.mark_processed(scope, event.id, processed)
            return await registration(scope, value)

        monkeypatch.setattr(store, "version_registration", during_read)
        assert await versions.resolve_task_read(task, path) == Path(file.removeprefix("file:"))
        assert (await store.event(task.scope_id, event.id)).processed_at == processed


@pytest.mark.asyncio
async def test_resolving_a_selected_file_cannot_silently_change_its_slot(tmp_path, repos, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    first, second = tmp_path / "first.csv", tmp_path / "second.csv"
    async with system.lifespan(), clients(system) as (api, _, __):
        pid = (await response_json(api.post("/projects", json={"name": "loads"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        ids = []
        for index, source in enumerate((first, second)):
            source.write_text(f"units\n{index}\n")
            await upload(api, source, source.name, source.read_bytes())
            row = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(source)}))
            ids.append(row["id"])
        turn = await response_json(send(api, cid, "Compare units", "compare", mode="analysis", source_ids=ids))
        task = await system.tasks.get(ACTOR.scope_id, turn["task_id"])
        expected = [ref.removeprefix("file:") for ref in task.input_refs[::2]]
        access = system.gateway._read_access
        args, _ = await access(task, "data.connect", {"path": str(first)})
        assert args["path"] == expected[0]
        recorded = dict(args)
        # Simulate redirection on Windows as well, without requiring link privileges.
        resolve = Path.resolve
        monkeypatch.chdir(tmp_path)
        args, _ = await access(task, "data.connect", {"path": first.name})
        assert args["path"] == expected[0]
        monkeypatch.setattr(Path, "resolve", lambda p, *a, **kw: second if p.absolute() == first else resolve(p, *a, **kw))
        for tool in ("data.connect", "data.profile", "files.read"):
            with pytest.raises(_ReadBlocked) as exc:
                await access(task, tool, {"path": str(first)})
            assert exc.value.outcome.error.code == ErrorCode.FORBIDDEN
        args, _ = await access(task, "data.connect", {"path": str(second)})
        assert args["path"] == expected[1]
        with monkeypatch.context() as standalone:
            standalone.setattr(system.gateway, "dialogue", None)
            standalone.setattr(Path, "resolve", lambda p, *a, **kw:
                               Path(expected[0]) if p == first else resolve(p, *a, **kw))
            with pytest.raises(_ReadBlocked):
                await access(task, "data.connect", recorded, recorded=True, verify_connection=True)
        with pytest.raises(_ReadBlocked):
            await access(task, "data.connect", {"path": first.name})
