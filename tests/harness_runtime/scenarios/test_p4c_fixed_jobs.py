"""Pair a device, sync a version, and verify its submitted frequency table through W7."""

import asyncio
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import ActionStatus, ErrorCode, TaskStatus, canonical_hash, utcnow
from harness.personal.transform_types import PREPARE_SOURCE, TRANSFORM_TOOL
from harness.runtime.models import ScriptedModelAdapter, result_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, response_json, send
from .test_h3b_devices import _bearer, _project
from .test_p2_table_sync import _auth, _bind, _owner_workspace, _prepare, _publish


pytestmark = pytest.mark.asyncio
ROUTE = "/device/v1/fixed-jobs"
RECIPE = "column_counts@1"
COLUMN = "仓库"
UNSELECTED = "unselected-fixture-cell"
CSV = (
    "\ufeff仓库,备注\r\n"
    f"007,{UNSELECTED}\r\n7,第二行\r\n7,第三行\r\n"
    "\"北区\r\n二层\",内嵌换行\r\n\" 两端空格 \",两端不删\r\n"
    "null,字面空值\r\nother,字面其他\r\n,空字段\r\n"
).encode()
COUNTS = {
    "total_rows": 8,
    "groups": [
        {"value": None, "count": 1},
        {"value": " 两端空格 ", "count": 1},
        {"value": "007", "count": 1},
        {"value": "7", "count": 2},
        {"value": "null", "count": 1},
        {"value": "other", "count": 1},
        {"value": "北区\r\n二层", "count": 1},
    ],
}
FORGED = COUNTS | {"groups": [
    group | {"count": count}
    for group, count in zip(COUNTS["groups"], (1, 1, 2, 1, 1, 1, 1), strict=True)
]}


def _system(path, repos, model, *, enabled=True, clock=utcnow):
    features = {"local_devices": True, "table_sync": True}
    if enabled:
        features["device_fixed_jobs"] = True
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions"),
        model,
        repos=repos,
        clock=clock,
        policy_spec={
            "users": {ACTOR.scope_id: {"main": {"paths": [str(path)]}}},
            "features": {ACTOR.scope_id: features},
        },
    )


async def _conversation(api, project):
    return (await response_json(api.post("/conversations", json={"project_id": project})))["id"]


async def _synced_csv(api):
    _, token, registration = await _prepare(api, filename="inventory.csv")
    binding = await _bind(api, token, registration)
    version = await response_json(_publish(api, token, binding, 1, binding["revision"], CSV))
    cid = await _conversation(api, binding["project_id"])
    assert version["sha256"] == sha256(CSV).hexdigest()
    target = {"conversation_id": cid, "sync_id": binding["id"]}
    payload = target | {
        "revision": version["revision"], "sha256": version["sha256"],
        "recipe": RECIPE, "column": COLUMN, "result": COUNTS,
    }
    return token, binding, target, payload


async def _job(api, token, operation, target, *, key=None):
    headers = _auth(token)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await api.post(f"{ROUTE}/{operation}", headers=headers, json=target)


async def _sources(api, binding):
    return (await response_json(api.get(f"/projects/{binding['project_id']}/sources")))["items"]


async def _assert_only_input(api, binding, revision):
    source, = await _sources(api, binding)
    assert source["id"] == binding["source_id"] and source["revision"] == revision and source["available"]


async def test_synced_csv_fixed_job_publishes_one_exact_version_without_model(repos, tmp_path):
    import pyarrow.parquet as parquet

    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        assert (await response_json(api.get("/dialogue/skills")))["device_fixed_jobs"] == 1
        token, binding, target, payload = await _synced_csv(api)
        cid, pid = target["conversation_id"], binding["project_id"]
        ready = await response_json(_job(api, token, "check", target))
        assert {k: ready[k] for k in ("recipe", "revision", "sha256")} == {
            k: payload[k] for k in ("recipe", "revision", "sha256")
        }
        await _assert_only_input(api, binding, payload["revision"])

        # A second sender and lost response both reconcile the original task.
        submissions = await asyncio.gather(*[
            _job(api, token, "submit", payload, key="count-inventory") for _ in range(2)
        ])
        assert [item.status_code for item in submissions] == [202, 202], [item.text for item in submissions]
        accepted, repeated = (item.json() for item in submissions)
        assert accepted["task_id"] == repeated["task_id"]
        assert accepted["reply_id"] == repeated["reply_id"]
        queued = await response_json(_job(api, token, "status", target, key="count-inventory"))
        assert queued["task_id"] == accepted["task_id"] and queued["status"] == TaskStatus.QUEUED
        assert queued["verified"] is False and queued["published"] is False
        changed = await _job(api, token, "submit", payload | {"result": FORGED}, key="count-inventory")
        assert changed.status_code == 409, changed.text

        done = await system.worker().run_once()
        assert done.task_id == accepted["task_id"] and done.status is TaskStatus.SUCCEEDED, done.error
        assert await system.worker().run_once() is None
        final = await response_json(_job(api, token, "status", target, key="count-inventory"))
        assert final["task_id"] == done.task_id and final["status"] == TaskStatus.SUCCEEDED
        assert final["verified"] is True and final["published"] is True and final["available"] is True
        assert final["recipe"] == RECIPE and final["column"] == COLUMN and final["sha256"] == payload["sha256"]
        assert UNSELECTED not in str(final) and not model.calls

        task = await system.tasks.get(ACTOR.scope_id, done.task_id)
        action, = await repos.actions.list_for_task(done.task_id)
        assert action.tool == TRANSFORM_TOOL and action.status is ActionStatus.SUCCEEDED
        assert task.usage.model_calls == 0 and task.usage.tool_calls == 1
        source_rows = await _sources(api, binding)
        source, = [row for row in source_rows if row["id"] == binding["source_id"]]
        output, = [row for row in source_rows if row["id"] != source["id"]]
        assert output["available"] and source["revision"] == payload["revision"]
        assert final["source_id"] == source["id"] and final["output_source_id"] == output["id"]
        assert final["output_revision"] == output["revision"]
        assert final["total_rows"] == COUNTS["total_rows"] and final["group_count"] == len(COUNTS["groups"])
        lineage = await response_json(api.get(f"/projects/{pid}/sources/{output['id']}/lineage"))
        assert lineage["recipe"]["id"] == RECIPE
        version = await repos.subscriptions.event(ACTOR.scope_id, lineage["version_event"])
        assert version.task_id == task.id and lineage["revision"] == output["revision"]
        provenance = version.payload["lineage"]
        assert provenance["input_versions"][source["path"]]["revision"] == payload["revision"]
        assert provenance["recipe"] == RECIPE and provenance["column"] == COLUMN
        assert provenance["device_result_sha256"] == canonical_hash(COUNTS).removeprefix("sha256:")
        assert UNSELECTED not in str(lineage)
        manifest = json.loads((await system.artifacts.read(task.result_ref, ACTOR)).content)
        assert manifest["recipe"]["id"] == RECIPE and not {"pipeline", "files"}.intersection(manifest)
        assert manifest["result"]["sha256"] == provenance["device_result_sha256"]
        table = parquet.read_table(Path(version.payload["version_path"]))
        assert table.column_names == ["kind", "value", "count"]
        assert {(row["kind"], row["value"]): row["count"] for row in table.to_pylist()} == {
            ("empty" if group["value"] is None else "value", group["value"] or ""): group["count"]
            for group in COUNTS["groups"]
        }
        assert sum(table["count"].to_pylist()) == COUNTS["total_rows"]

        page = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply, = [row for row in page["items"] if row["id"] == final["reply_id"]]
        assert reply["status"] == "succeeded"
        preview = await response_json(api.post(f"/projects/{pid}/sources/{output['id']}/preview"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        preview_task = await system.tasks.get(ACTOR.scope_id, preview["task_id"])
        sample = await response_json(api.get(f"/artifacts/{preview_task.result_ref}"))
        assert sample["row_count"] == len(COUNTS["groups"]) and sample["source_id"] == output["id"]
        assert (await peer.post(f"/projects/{pid}/sources/{output['id']}/preview")).status_code == 404

        replayed = await response_json(_job(api, token, "submit", payload, key="count-inventory"))
        assert replayed["task_id"] == task.id and replayed["published"] is True
        assert await system.worker().run_once() is None
        assert await _sources(api, binding) == source_rows
        await response_json(api.delete(f"/projects/{pid}/sources/{output['id']}"))
        historical = await response_json(_job(api, token, "status", target, key="count-inventory"))
        assert historical["verified"] is True and historical["published"] is True and historical["available"] is False
        assert (historical["output_source_id"], historical["output_revision"]) == (output["id"], output["revision"])
        assert (await api.post(f"/projects/{pid}/sources/{output['id']}/preview")).status_code == 404


async def test_w7_rejects_self_consistent_but_incorrect_device_counts(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, _):
        token, binding, target, payload = await _synced_csv(api)
        accepted = await response_json(_job(api, token, "submit", payload | {"result": FORGED}, key="wrong-counts"))
        done = await system.worker().run_once()
        assert done.task_id == accepted["task_id"] and done.status is TaskStatus.FAILED
        task = await system.tasks.get(ACTOR.scope_id, done.task_id)
        assert task.error.code is ErrorCode.VERIFICATION_FAILED
        result = await response_json(_job(api, token, "status", target, key="wrong-counts"))
        assert result["verified"] is False and result["published"] is False
        action, = await repos.actions.list_for_task(done.task_id)
        assert action.tool == TRANSFORM_TOOL and action.status is ActionStatus.FAILED
        assert not await repos.events.list(ACTOR.scope_id, task_id=done.task_id, source=PREPARE_SOURCE)
        assert not model.calls
        await _assert_only_input(api, binding, payload["revision"])


async def test_fixed_job_rejects_bad_input_and_unrelated_devices_or_conversations(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, _):
        token, binding, target, payload = await _synced_csv(api)
        pid = binding["project_id"]
        owner = _auth(token)
        assert (await api.post(f"{ROUTE}/check", headers=_bearer(token), json=target)).status_code == 401
        assert (await api.post(f"{ROUTE}/check", headers=_auth(token, "same-scope"), json=target)).status_code == 404
        _, wrong_device, _ = await _owner_workspace(api, pid)
        assert (await _job(api, wrong_device, "check", target)).status_code == 404
        other = await _conversation(api, await _project(api, "Other project"))
        assert (await _job(api, token, "check", target | {"conversation_id": other})).status_code == 404

        for unexpected in ({"sql": "SELECT 1"}, {"path": "inventory.csv"}, {"recipe": "column_counts@2"},
                           {"result": COUNTS | {"total_rows": True}},
                           {"result": COUNTS | {"groups": COUNTS["groups"] * 16}}):
            rejected = await api.post(f"{ROUTE}/submit", headers=owner | {"Idempotency-Key": "invalid"},
                                      json=payload | unexpected)
            assert rejected.status_code == 400, rejected.text
        for drift in ({"revision": payload["revision"] + 1}, {"sha256": "0" * 64}):
            rejected = await _job(api, token, "submit", payload | drift, key="wrong-pin")
            assert rejected.status_code == 409, rejected.text
        oversized = await api.post(f"{ROUTE}/submit", headers=owner | {"Idempotency-Key": "too-large"},
                                   content=b" " * (80 * 1024))
        assert oversized.status_code == 400
        ordinary_task = await api.post("/tasks", headers={"Idempotency-Key": "no-device-job"}, json={
            "goal": "Choose an arbitrary file and count values.",
            "capability_ref": "device_column_counts@1",
        })
        assert ordinary_task.status_code in {400, 403, 404}, ordinary_task.text
        assert await system.worker().run_once() is None and not model.calls
        await _assert_only_input(api, binding, payload["revision"])


@pytest.mark.parametrize("mutation", ["sync_revoke", "workspace_revoke", "source_change", "archive", "cancel", "expire"])
async def test_fixed_job_cannot_publish_after_preparation_loses_its_grant(repos, tmp_path, monkeypatch, mutation):
    from harness import fixed_jobs

    model = ScriptedModelAdapter()
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, model, clock=clock)
    if mutation == "expire":
        monkeypatch.setattr(fixed_jobs, "JOB_TTL", timedelta(seconds=1))
    commit = repos.tasks.commit
    prepared, complete = asyncio.Event(), asyncio.Event()

    async def pause_commit(lease, outcome, now, **options):
        if outcome.status is TaskStatus.SUCCEEDED:
            assert options["transform"] is not None
            prepared.set()
            await complete.wait()
        return await commit(lease, outcome, clock(), **options)

    # Preflight, W7 preparation and the final async check have already passed.
    # Only the repository's publication gate can see these intervening changes.
    monkeypatch.setattr(repos.tasks, "commit", pause_commit)
    async with system.lifespan(), clients(system) as (api, _, _):
        token, binding, target, payload = await _synced_csv(api)
        accepted = await response_json(_job(api, token, "submit", payload, key="interrupted"))
        tid, cid, pid = accepted["task_id"], target["conversation_id"], binding["project_id"]
        worker = asyncio.create_task(system.worker().run_once())
        ready = asyncio.create_task(prepared.wait())
        try:
            await asyncio.wait({worker, ready}, timeout=35, return_when=asyncio.FIRST_COMPLETED)
            if not prepared.is_set() and worker.done():
                done = await worker
                pytest.fail(f"worker finished before the publication gate: {done.error}")
            assert prepared.is_set(), "worker did not reach the repository publication gate"
            receipt, = await repos.events.list(ACTOR.scope_id, task_id=tid, source=PREPARE_SOURCE)
            assert not await repos.subscriptions.current_versions(ACTOR.scope_id, [receipt.subject_ref])
            await _assert_only_input(api, binding, payload["revision"])
            if mutation == "sync_revoke":
                await response_json(api.delete(f"/projects/{pid}/table-syncs/{binding['id']}"))
            elif mutation == "workspace_revoke":
                await response_json(api.delete(f"/projects/{pid}/workspaces/{binding['workspace_binding_id']}"))
            elif mutation == "source_change":
                changed = await response_json(_publish(api, token, binding, 2, payload["revision"], CSV + b"321,added\r\n"))
                assert changed["revision"] > payload["revision"]
            elif mutation == "archive":
                archived = await response_json(api.patch(f"/conversations/{cid}", json={"archived": True}))
                assert archived["archived"] is True
            elif mutation == "cancel":
                await response_json(api.post(f"/tasks/{tid}/cancel"))
            else:
                clock.advance(2)
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)
            complete.set()
            await worker
        stored = await system.tasks.get(ACTOR.scope_id, tid)
        assert stored.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}
        revision = changed["revision"] if mutation == "source_change" else payload["revision"]
        await _assert_only_input(api, binding, revision)
        assert not await repos.subscriptions.current_versions(ACTOR.scope_id, [receipt.subject_ref])
        if mutation == "sync_revoke":
            physical = Path(receipt.payload["output"]["path"])
            assert physical.is_file()
            clock.advance(60)
            assert physical in (await system.transform.collect_prepared(grace_seconds=0))
            assert not physical.exists()
        assert not model.calls


@pytest.mark.parametrize("repos", [pytest.param("postgres", marks=pytest.mark.integration)], indirect=True)
async def test_fixed_job_postgres_rechecks_deadline_after_publication_locks(repos, tmp_path, monkeypatch):
    from harness import fixed_jobs
    from harness.storage import dialogue_sessions, postgres

    clock = Clock(utcnow())
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model, clock=clock)
    monkeypatch.setattr(fixed_jobs, "JOB_TTL", timedelta(seconds=10))
    checked = []
    elapsed = 0
    original_guard = dialogue_sessions.pg_publishable
    real_monotonic = postgres.monotonic

    async def guard_with_lock_delay(conn, task, now, **kwargs):
        nonlocal elapsed
        # The real checks pass with their original timestamp. Simulate time
        # elapsed waiting on the remaining business rows, after the scope lock.
        admitted = await original_guard(conn, task, now, **kwargs)
        assert admitted
        checked.append(task.id)
        elapsed = 11
        return admitted

    monkeypatch.setattr(dialogue_sessions, "pg_publishable", guard_with_lock_delay)
    monkeypatch.setattr(postgres, "monotonic", lambda: real_monotonic() + elapsed)
    async with system.lifespan(), clients(system) as (api, _, _):
        token, binding, target, payload = await _synced_csv(api)
        accepted = await response_json(_job(api, token, "submit", payload, key="late-lock"))
        done = await system.worker().run_once()
        assert checked == [accepted["task_id"]]
        assert done.task_id == accepted["task_id"] and done.status is TaskStatus.FAILED
        status = await response_json(_job(api, token, "status", target, key="late-lock"))
        assert status["published"] is False and status["output_source_id"] is None
        receipt, = await repos.events.list(ACTOR.scope_id, task_id=done.task_id, source=PREPARE_SOURCE)
        assert not await repos.subscriptions.current_versions(ACTOR.scope_id, [receipt.subject_ref])
        await _assert_only_input(api, binding, payload["revision"])


async def test_fixed_job_default_off_preserves_the_same_project_and_worker(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("普通会话继续可用。")])
    system = _system(tmp_path, repos, model, enabled=False)
    async with system.lifespan(), clients(system) as (api, _, _):
        flags = await response_json(api.get("/dialogue/skills"))
        assert flags["table_sync"] == 1 and "device_fixed_jobs" not in flags
        token, binding, target, payload = await _synced_csv(api)
        assert (await _job(api, token, "check", target)).status_code in {401, 404}
        assert (await _job(api, token, "submit", payload, key="disabled")).status_code in {401, 404}
        cid = target["conversation_id"]
        ordinary = await response_json(send(api, cid, "普通短消息", "ordinary"))
        done = await system.worker().run_once()
        assert done.task_id == ordinary["task_id"] and done.status is TaskStatus.SUCCEEDED
        rows = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        assert any(item["text"] == "普通会话继续可用。" for item in rows)
        await _assert_only_input(api, binding, payload["revision"])
