"""Atomic foreground publication through the same project routes as the browser."""

import asyncio
import hashlib
from pathlib import Path

import pytest

from harness import dialogue_attachments, project_preview, project_versions
from harness.contracts import AgentRole, ErrorCode, TaskError, TaskOutcome, TaskStatus
from harness.personal.analysis_types import VERSION_SOURCE
from harness.runtime.models import ScriptedModelAdapter

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_h3a_foreground_tables import CSV, UPLOAD, analysis_steps
from .test_w5_da1_analysis import published_archive


pytestmark = pytest.mark.asyncio
CHANGED = b"seats\n90\n"


async def seed(api):
    project = (await response_json(api.post("/projects", json={"name": "Versions"})))["id"]
    attachment = await response_json(api.post(f"/foreground/projects/{project}/uploads", **UPLOAD))
    [source] = (await response_json(api.get(f"/projects/{project}/sources")))["items"]
    assert source["id"] == attachment["source_id"]
    resource = f"/projects/{project}/sources/{source['id']}"
    return project, attachment, source, resource


def put(api, resource, key, revision, content):
    return api.put("/foreground" + resource + "/versions", content=content,
                   headers={"Idempotency-Key": key, "Expected-Revision": str(revision)})


async def versions(repo, logical):
    return [event for event in await repo.events.list(ACTOR.scope_id, limit=200)
            if event.source == VERSION_SOURCE and event.subject_ref == logical]


async def receipts(repo, source_id):
    async with repo.dialogue.transaction() as tx:
        return await tx.rows("version_receipts", {"source_id": source_id})


async def test_99_duplicates_replay_and_restore_original_message_snapshot(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    system.policy.users[ACTOR.scope_id].pop(AgentRole.PROACTIVE)
    async with system.lifespan(), clients(system) as (api, peer, _):
        skills = await response_json(api.get("/dialogue/skills"))
        assert skills["foreground_tables"] == {"uploads": 1, "versions": 1}
        project, attachment, source, resource = await seed(api)
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        model._script.extend(analysis_steps(source["path"]))
        turn = await response_json(send(api, cid, "核对首版工位合计", "first-analysis",
                                       mode="analysis", attachment_ids=[attachment["id"]]))
        result = await system.worker().run_once()
        assert result.status is TaskStatus.SUCCEEDED, result.error
        [initial] = await versions(repos, source["path"])
        revision = initial.seq
        assert (await api.put("/foreground" + resource + "/versions", content=CSV,
                              headers={"Idempotency-Key": "missing"})).status_code == 400
        assert (await put(peer, resource, "same-0", revision, CSV)).status_code == 404
        expected = {"source_id": source["id"], "outcome": "no_change", "revision": revision,
                    "event_id": initial.id, "sha256": hashlib.sha256(CSV).hexdigest(), "replayed": False}
        initial_files = set(Path(source["path"]).parent.iterdir())
        with monkeypatch.context() as no_staging:
            def unexpected_write(*args):
                pytest.fail("an unchanged upload reached file staging")

            no_staging.setattr(project_versions, "_stage", unexpected_write)
            for index in range(99):
                assert await response_json(put(api, resource, f"same-{index}", revision, CSV)) == expected
        assert set(Path(source["path"]).parent.iterdir()) == initial_files
        assert len(await receipts(repos, source["id"])) == 99
        assert [event.id for event in await versions(repos, source["path"])] == [initial.id]
        assert not await repos.subscriptions.list_for_scope(ACTOR.scope_id)

        changed = await response_json(put(api, resource, "new", revision, CHANGED))
        model._script.extend(analysis_steps(source["path"], expected=90))
        new_turn = await response_json(send(api, cid, "核对新版工位合计", "updated-analysis",
                                           mode="analysis", source_ids=[source["id"]]))
        new_result = await system.worker().run_once()
        assert new_result.task_id == new_turn["task_id"] and new_result.status is TaskStatus.SUCCEEDED, new_result.error
        restored = await response_json(put(api, resource, "restore", changed["revision"], CSV))
        assert changed["outcome"] == restored["outcome"] == "created"
        assert revision < changed["revision"] < restored["revision"]
        assert restored["sha256"] == expected["sha256"]
        assert [event.id for event in await versions(repos, source["path"])] == [
            initial.id, changed["event_id"], restored["event_id"],
        ]
        assert await response_json(put(api, resource, "same-0", revision, CSV)) == expected | {"replayed": True}
        assert (await put(api, resource, "same-0", restored["revision"], CSV)).status_code == 409
        known_files = set(Path(source["path"]).parent.iterdir())
        never_published = b"seats\n915\n"
        assert (await put(api, resource, "same-0", revision, never_published)).status_code == 409
        assert (await put(api, resource, "stale", revision, never_published)).status_code == 409
        assert set(Path(source["path"]).parent.iterdir()) == known_files

        timeline = f"/conversations/{cid}/messages"
        preview_path = f"{timeline}/{turn['message_id']}/inputs/{source['id']}/preview"
        preview = await response_json(api.post(preview_path))
        assert preview["version_event"] == initial.id

        async def parser_unavailable(*_):
            return TaskOutcome(status=TaskStatus.FAILED,
                               error=TaskError(code=ErrorCode.TOOL_ERROR, message="synthetic parser outage"))

        with monkeypatch.context() as outage:
            outage.setattr(project_preview, "execute_preview", parser_unavailable)
            failed = await system.worker().run_once()
        assert failed.task_id == preview["task_id"] and failed.status is TaskStatus.FAILED
        assert (await response_json(api.post(preview_path)))["task_id"] == preview["task_id"]

        retry_headers = {"Idempotency-Key": "historical-preview-retry"}
        restarted = await response_json(api.post(preview_path, headers=retry_headers))
        assert restarted["task_id"] != preview["task_id"]
        assert restarted["revision"] == revision and restarted["version_event"] == initial.id
        assert (await api.post(preview_path, headers=retry_headers)).json() == restarted
        assert (await peer.post(preview_path, headers=retry_headers)).status_code == 404
        sampled = await system.worker().run_once()
        assert sampled.task_id == restarted["task_id"] and sampled.status is TaskStatus.SUCCEEDED, sampled.error
        assert (await response_json(api.post(preview_path, headers=retry_headers)))["task_id"] == restarted["task_id"]
        assert (await response_json(api.get("/artifacts/" + sampled.result_ref)))["rows"] == [["28"], ["39"]]
        assert (await api.post(f"{timeline}/{turn['message_id']}/retry",
                               headers={"Idempotency-Key": "retry-stale"})).status_code == 409
        assert (await api.get("/artifacts/" + result.result_ref)).status_code == 200
        await response_json(api.delete(resource))
        assert (await api.get("/artifacts/" + result.result_ref)).status_code == 404
        assert (await put(api, resource, "same-0", revision, CSV)).status_code == 404


async def test_concurrent_writers_use_two_pg_connections_and_one_decision(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, __):
        _, _, source, resource = await seed(api)
        async with repos.dialogue.transaction() as tx:
            transaction_type = type(tx)
            postgres = hasattr(tx, "conn")
        arrivals = asyncio.Barrier(2) if postgres else None
        observed_pairs = []
        if postgres:
            from sqlalchemy import text

            lock_scope = transaction_type.lock_scope

            async def simultaneous_first_lock(tx, scope):
                pid = await tx.conn.scalar(text("SELECT pg_backend_pid()"))
                observed_pairs.append(pid)
                await asyncio.wait_for(arrivals.wait(), timeout=10)
                await lock_scope(tx, scope)

            monkeypatch.setattr(transaction_type, "lock_scope", simultaneous_first_lock)

        first = await asyncio.gather(*(put(api, resource, "common", source["revision"], CHANGED) for _ in range(2)))
        assert [response.status_code for response in first] == [202, 202]
        assert {reply.json()["replayed"] for reply in first} == {False, True}
        assert len({reply.json()["event_id"] for reply in first}) == 1
        next_rev = first[0].json()["revision"]
        rival = await asyncio.gather(
            put(api, resource, "different-a", next_rev, CSV),
            put(api, resource, "different-b", next_rev, b"seats\n71\n"),
        )
        assert sorted(reply.status_code for reply in rival) == [202, 409]
        if postgres:
            assert len(observed_pairs) == 8
            assert all(len(set(observed_pairs[index:index + 2])) == 2 for index in range(0, 8, 2))
        assert len(await receipts(repos, source["id"])) == 2
        recorded = await versions(repos, source["path"])
        assert len(recorded) == 3
        assert set(Path(source["path"]).parent.iterdir()) == {Path(e.payload["version_path"]) for e in recorded}


async def test_unbind_during_staging_and_rebind_keep_receipts_on_original_source(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    system.policy.users[ACTOR.scope_id].pop(AgentRole.PROACTIVE)
    async with system.lifespan(), clients(system) as (api, _, __):
        project, _, source, resource = await seed(api)
        revision = source["revision"]
        assert (await put(api, resource, "old", revision, CSV)).json()["outcome"] == "no_change"
        before_commit = asyncio.Event()
        resume = asyncio.Event()
        real_to_thread = project_versions.to_thread

        async def wait_after_stage(function, *args):
            result = await real_to_thread(function, *args)
            before_commit.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
            return result

        with monkeypatch.context() as pause:
            pause.setattr(project_versions, "to_thread", wait_after_stage)
            in_flight = asyncio.create_task(put(api, resource, "racing", revision, CHANGED))
            try:
                await asyncio.wait_for(before_commit.wait(), timeout=10)
                await response_json(api.delete(resource))
            finally:
                resume.set()
            assert (await in_flight).status_code == 404
        assert [event.seq for event in await versions(repos, source["path"])] == [revision]
        assert len(list(Path(source["path"]).parent.iterdir())) == 1
        assert (await put(api, resource, "old", revision, CSV)).status_code == 404
        binding = await response_json(api.post(f"/projects/{project}/sources", json={"path": source["path"]}))
        assert binding["id"] != source["id"] and binding["available"]
        assert (await put(api, resource, "old", revision, CSV)).status_code == 404
        rebound = await response_json(put(api, f"/projects/{project}/sources/{binding['id']}", "old", revision, CHANGED))
        assert rebound["source_id"] == binding["id"] and rebound["outcome"] == "created" and not rebound["replayed"]
        assert len(await receipts(repos, source["id"])) == len(await receipts(repos, binding["id"])) == 1


async def test_failed_receipt_insert_rolls_back_event_and_operation_key(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, __):
        _, _, source, resource = await seed(api)
        async with repos.dialogue.transaction() as tx:
            transaction_type = type(tx)
        original = transaction_type.insert

        async def fail_after_write(tx, name, values):
            result = await original(tx, name, values)
            if name == "version_receipts":
                raise RuntimeError("interrupted before atomic publication commit")
            return result

        with monkeypatch.context() as fail:
            fail.setattr(transaction_type, "insert", fail_after_write)
            assert (await put(api, resource, "interrupted", source["revision"], CHANGED)).status_code == 500
        assert not await receipts(repos, source["id"])
        [initial] = await versions(repos, source["path"])
        assert initial.seq == source["revision"]
        assert set(Path(source["path"]).parent.iterdir()) == {Path(initial.payload["version_path"])}
        restored = await response_json(put(api, resource, "interrupted", initial.seq, CHANGED))
        assert restored["outcome"] == "created" and not restored["replayed"]
        _, known = await versions(repos, source["path"])
        stable_blob = Path(known.payload["version_path"])
        assert stable_blob.read_bytes() == CHANGED
        reset = await response_json(put(api, resource, "restore-a", restored["revision"], CSV))
        with monkeypatch.context() as fail:
            fail.setattr(transaction_type, "insert", fail_after_write)
            assert (await put(api, resource, "restore-b-fails", reset["revision"], CHANGED)).status_code == 500
        assert stable_blob.read_bytes() == CHANGED
        recorded = await versions(repos, source["path"])
        assert len(recorded) == 3
        assert set(Path(source["path"]).parent.iterdir()) == {Path(e.payload["version_path"]) for e in recorded}


async def test_old_writer_stages_same_digest_while_foreground_publication_rolls_back(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, __):
        _, _, source, resource = await seed(api)
        wrote_legacy = asyncio.Event()
        continue_legacy = asyncio.Event()
        original = dialogue_attachments.to_thread

        async def pause_legacy(function, *args):
            value = await original(function, *args)
            if function is dialogue_attachments._write:
                wrote_legacy.set()
                await asyncio.wait_for(continue_legacy.wait(), timeout=10)
            return value

        def fail_after_link(_):
            raise OSError("interrupted after linking the foreground namespace")

        with monkeypatch.context() as pause:
            pause.setattr(dialogue_attachments, "to_thread", pause_legacy)
            legacy = asyncio.create_task(api.put(resource + "/versions", content=CHANGED,
                                                 headers={"Idempotency-Key": "legacy-in-flight"}))
            try:
                await asyncio.wait_for(wrote_legacy.wait(), timeout=10)
                with monkeypatch.context() as fail:
                    fail.setattr(project_versions, "_sync_directory", fail_after_link)
                    assert (await put(api, resource, "foreground-retry", source["revision"], CHANGED)).status_code == 500
                assert not await receipts(repos, source["id"])
                [initial] = await versions(repos, source["path"])
                folder = Path(source["path"]).parent
                staged_links = set(folder.iterdir()) - {Path(initial.payload["version_path"])}
                assert len(staged_links) == 2 and all(path.read_bytes() == CHANGED for path in staged_links)
                assert all(not path.name.startswith(".foreground-upload-") for path in folder.iterdir())

                synced = []
                sync_directory = project_versions._sync_directory

                def record_sync(directory):
                    sync_directory(directory)
                    synced.append(directory)

                with monkeypatch.context() as capture:
                    capture.setattr(project_versions, "_sync_directory", record_sync)
                    recovered = await response_json(put(api, resource, "foreground-retry", initial.seq, CHANGED))
                assert recovered["outcome"] == "created" and not recovered["replayed"]
                assert synced == [folder]
            finally:
                continue_legacy.set()
            old_reply = await response_json(legacy)
        [receipt] = await receipts(repos, source["id"])
        assert receipt["event_id"] == recovered["event_id"]
        initial, foreground, published = await versions(repos, source["path"])
        assert foreground.id == recovered["event_id"] and published.id == old_reply["event_id"]
        assert {Path(each.payload["version_path"]) for each in (foreground, published)} == staged_links
        assert all(path.read_bytes() == CHANGED for path in staged_links)
        assert set(folder.iterdir()) == staged_links | {Path(initial.payload["version_path"])}


async def test_dispatch_recovers_once_after_response_loss_and_revocation_blocks_replay(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, __):
        project, _, source, resource = await seed(api)
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        model._script.extend(analysis_steps(source["path"]))
        turned = await response_json(send(api, cid, "确认工位合计", "watch-source", mode="analysis", source_ids=[source["id"]]))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        baseline, _ = await published_archive(api, turned["task_id"])
        await system.scheduler.tick()
        sub = await response_json(api.post("/subscriptions", json={
            "goal": "Check seats", "subject_ref": source["path"], "resources": [source["path"]],
            "capability_ref": "analysis_watch@1", "baseline_ref": baseline,
            "event_filter": {"kind": "source_changed"}, "watch": {"query_index": 0, "column": "seats", "min_relative_change": 0.1},
        }))
        await system.scheduler.tick()
        prior = await repos.subscriptions.decisions(ACTOR.scope_id, sub["id"])
        revision = source["revision"]
        unchanged = await response_json(put(api, resource, "no-change", revision, CSV))
        assert unchanged["outcome"] == "no_change"
        assert await repos.subscriptions.decisions(ACTOR.scope_id, sub["id"]) == prior

        async def lose_response(_):
            raise RuntimeError("interrupted after commit before admission")

        with monkeypatch.context() as crash:
            crash.setattr(system.proactive, "on_event", lose_response)
            assert (await put(api, resource, "published", revision, CHANGED)).status_code == 500
            [record] = [item for item in await receipts(repos, source["id"]) if item["outcome"] == "created"]
            replay = await response_json(put(api, resource, "published", revision, CHANGED))
            assert replay["replayed"] and replay["event_id"] == record["event_id"]
            assert await repos.subscriptions.decisions(ACTOR.scope_id, sub["id"]) == prior
        assert any(e.id == replay["event_id"] for e in await repos.subscriptions.pending_events())

        # Rebuild services from the same persistent store as a restarted scheduler.
        restarted = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
        await restarted.scheduler.tick()
        await restarted.scheduler.tick()
        decisions = await repos.subscriptions.decisions(ACTOR.scope_id, sub["id"])
        [admitted] = [item for item in decisions if item.event_id == replay["event_id"]]
        assert admitted.decision == "admit" and admitted.task_id, admitted.reason
        assert len(await versions(repos, source["path"])) == 2

        system.policy.users[ACTOR.scope_id].pop(AgentRole.MAIN)
        assert (await put(api, resource, "published", revision, CHANGED)).status_code == 404
