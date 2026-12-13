"""Normal project turns with separately paged local sources."""

import asyncio
from base64 import b64encode
from hashlib import sha256

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import IdempotencyConflict, InvalidRequest, LimitsExceeded, NotFound, TaskStatus, VerificationStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.workspace_pages import PAGE_TOOL, PRIVATE_URI, _open

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_h3b1_workspace import _paired_conversation
from .test_workspace_pages import _auth, _last_page, _manifest, _snapshot


pytestmark = pytest.mark.asyncio
UPLOAD = "/device/v1/workspace-snapshots/many"
CHECK = UPLOAD + "/check"
QUESTION = "对照海棠批次在两个区域的销量。"
EAST = "东区/记录.md"
WEST = "西区/记录.md"


def _system(path, repos, model, *, enabled=True):
    flags = {"local_devices": True, "workspace_pages": True}
    if enabled:
        flags["workspace_multi_source"] = True
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts"), model, repos=repos, clock=Clock(),
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(path)], "tools": [PAGE_TOOL]}}},
                     "features": {ACTOR.scope_id: flags}},
    )


def _source(path, data):
    return {"relative_path": path, "file_sha256": sha256(data).hexdigest(),
            "content_base64": b64encode(data).decode()}


def _offer(cid, binding, sources, question=QUESTION):
    return {"conversation_id": cid, "binding_id": binding["id"], "expected_generation": binding["generation"],
            "question_sha256": sha256(question.encode()).hexdigest(), "sources": sources}


def _headers(device, key, user="first"):
    return _auth(device, user) | {"Idempotency-Key": key}


def _check_body(offer):
    return {field: offer[field] for field in ("conversation_id", "binding_id", "question_sha256")}


def _by_path(value):
    return {item["relative_path"]: item for item in value["sources"]}


async def _stage(api, device, key, offer):
    response = await api.post(UPLOAD, headers=_headers(device, key), json=offer)
    assert response.status_code == 201, response.text
    return response.json()


async def _accept(api, cid, key, draft, question=QUESTION):
    response = await send(api, cid, question, key, mode="text", workspace_snapshot_id=draft["snapshot_id"])
    assert response.status_code == 202, response.text
    return response.json()


async def test_project_worker_interleaves_same_name_sources_and_keeps_reply_private(repos, tmp_path):
    east_number = "EAST-SALES-45"
    west_number = "WEST-SALES-57"
    east = ("e" * 4096 + "\n海棠批次销量 " + east_number).encode()
    west = ("w" * 4094 + "🌲" + "界" * 100 + "\n海棠批次销量 " + west_number).encode()
    observed = []
    continuation = {}
    schedule = (EAST, WEST, EAST, WEST)

    def next_step(context):
        step = len(observed)
        observed.append(context)
        assert [tool.name for tool in context.tool_specs] == [PAGE_TOOL, "submit_result"]
        sources = _by_path(_manifest(context))
        assert set(sources) == {EAST, WEST}
        if step == 0:
            assert east_number not in str(context.messages) and west_number not in str(context.messages)
        else:
            previous = schedule[step - 1]
            content, frame = _last_page(context)
            assert frame["relative_path"] == previous
            assert frame["file_sha256"] == sources[previous]["file_sha256"]
            if step <= 2:
                assert frame["start_byte"] == 0
                assert frame["end_byte"] == (4096 if previous == EAST else 4094)
                assert east_number not in content and west_number not in content
                continuation[previous] = frame["next_cursor"]
            else:
                assert frame["eof"]
                assert (east_number if previous == EAST else west_number) in content
        if step == len(schedule):
            return result_step(f"{EAST} {east_number}，{WEST} {west_number}")
        selected = schedule[step]
        return tool_step((PAGE_TOOL, {"snapshot_id": sources[selected]["snapshot_id"],
                                      "byte_cursor": continuation.get(selected, "start")}))

    model = ScriptedModelAdapter([next_step] * 5 + [result_step("ordinary")])
    system = _system(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, outsider):
        project, cid, device, binding = await _paired_conversation(api)
        offer = _offer(cid, binding, [_source(EAST, east), _source(WEST, west)])
        draft = await _stage(api, device, "many", offer)
        sources = _by_path(draft)
        assert len({draft["snapshot_id"], sources[EAST]["snapshot_id"], sources[WEST]["snapshot_id"]}) == 3
        assert east_number not in str(draft) and west_number not in str(draft)
        replay = await api.post(CHECK, headers=_headers(device, "many"), json=_check_body(offer))
        assert replay.status_code == 200, replay.text
        assert replay.json()["snapshot_id"] == draft["snapshot_id"]
        assert _by_path(replay.json()) == sources
        accepted = await _accept(api, cid, "many", draft)
        retried = await _accept(api, cid, "many", draft)
        assert (accepted["task_id"], accepted["reply_id"]) == (retried["task_id"], retried["reply_id"])

        result = await system.worker().run_once()
        assert result.status is TaskStatus.SUCCEEDED, result.error
        verdict, = await repos.verifications.list_for_task(result.task_id)
        assert verdict.status is VerificationStatus.PASSED and verdict.result_ref == result.result_ref
        assert len(observed) == len(schedule) + 1
        assert await system.worker().run_once() is None
        assistant = (await page(api, cid))["items"][1]
        assert east_number in assistant["text"] and west_number in assistant["text"]
        shown = _by_path(assistant["workspace_snapshot"])
        assert shown[EAST]["page_ranges"] == [[0, 4096], [4096, len(east)]]
        assert shown[WEST]["page_ranges"] == [[0, 4094], [4094, len(west)]]
        assert shown[EAST]["file_sha256"] == sha256(east).hexdigest()
        assert shown[WEST]["file_sha256"] == sha256(west).hexdigest()
        for denied in (peer, outsider):
            assert (await denied.get(f"/tasks/{result.task_id}")).status_code == 404
            assert (await denied.get(f"/conversations/{cid}/messages")).status_code == 404
            assert (await denied.get(f"/artifacts/{result.result_ref}")).status_code == 404
        actions = await repos.actions.list_for_task(result.task_id)
        assert [item.tool for item in actions] == [PAGE_TOOL] * 4
        for action in actions:
            metadata = await repos.artifacts.get(ACTOR.scope_id, action.result_ref)
            assert metadata.uri == PRIVATE_URI
            assert (await api.get(f"/artifacts/{action.result_ref}")).status_code == 404
        assert (await api.get(f"/artifacts/{result.result_ref}")).status_code == 200
        async with system.dialogue.store.transaction() as tx:
            snapshot = await tx.get("workspace_snapshots", draft["snapshot_id"])
            sealed_reply = await tx.get("workspace_sealed_artifacts", result.result_ref)
            # The previous reader used the bare record IDs as associated data.
            with pytest.raises(NotFound):
                _open(snapshot["seal_key"], snapshot["payload"], snapshot["id"])
            with pytest.raises(NotFound):
                _open(snapshot["seal_key"], sealed_reply["payload"], result.result_ref)
        task = await system.tasks.get(ACTOR.scope_id, result.task_id)
        with pytest.raises(NotFound):
            await system.dialogue.workspace_pages.revision_base(task, draft["snapshot_id"], binding["id"])
        exported = (await api.get(f"/conversations/{cid}/export")).text
        assert east_number not in exported and west_number not in exported

        assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        assert (await api.get(f"/artifacts/{result.result_ref}")).status_code == 404
        assert (await api.get(f"/tasks/{result.task_id}/trace")).status_code == 404
        assert (await api.post(CHECK, headers=_headers(device, "many"), json=_check_body(offer))).status_code == 404
        history = str(await page(api, cid))
        assert all(value not in history for value in (east_number, west_number, EAST, WEST))
        async with system.dialogue.store.transaction() as tx:
            revoked = await tx.get("workspace_snapshots", draft["snapshot_id"])
            assert revoked["seal_key"] is revoked["payload"] is None
            assert await tx.rows("workspace_sealed_artifacts", {"snapshot_id": draft["snapshot_id"]}) == []
        assert (await send(api, cid, "Continue normally", "plain")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert [tool.name for tool in model.calls[-1].tool_specs] == ["submit_result"]
        assert east_number not in str(model.calls[-1].messages) and west_number not in str(model.calls[-1].messages)


async def test_multi_source_idempotency_authorization_and_cursor_boundaries(repos, tmp_path):
    system = _system(tmp_path, repos, ScriptedModelAdapter([]))
    pages = system.dialogue.workspace_pages
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        sources = [_source(EAST, b"e" * 4200), _source(WEST, b"w" * 4200)]
        offer = _offer(cid, binding, sources)
        key = "staged"
        headers = _headers(device, key)
        response = await api.post(UPLOAD, headers=_headers(device, key, "same-scope"), json=offer)
        assert response.status_code == 404
        draft = await _stage(api, device, key, offer)
        assert await _stage(api, device, key, offer) == draft
        assert await _stage(api, device, key, offer | {"sources": sources[::-1]}) == draft
        assert (await api.post("/device/v1/workspace-snapshots/check", headers=headers,
                               json=_check_body(offer))).status_code == 409
        altered = offer | {"sources": [sources[0], _source(WEST, b"outside version")]}
        assert (await api.post(UPLOAD, headers=headers, json=altered)).status_code == 409
        assert (await api.post(CHECK, headers=headers,
                               json=_check_body(offer) | {"question_sha256": "0" * 64})).status_code == 409
        other_cid = (await api.post("/conversations", json={"project_id": project})).json()["id"]
        crossed = await send(api, other_cid, QUESTION, key, mode="text", workspace_snapshot_id=draft["snapshot_id"])
        assert crossed.status_code == 404
        opened = await _accept(api, cid, key, draft)
        other = await _stage(api, device, "other", offer)
        second = await _accept(api, cid, "other", other)
        first_task = await system.tasks.get(ACTOR.scope_id, opened["task_id"])
        second_task = await system.tasks.get(ACTOR.scope_id, second["task_id"])

        refs = _by_path(draft)
        a, b = refs[EAST]["snapshot_id"], refs[WEST]["snapshot_id"]
        async with pages.attempt(first_task):
            result = await pages.page(first_task, "stable", a, "start")
            assert await pages.page(first_task, "stable", a, "start") == result
            with pytest.raises(IdempotencyConflict):
                await pages.page(first_task, "stable", b, "start")
            with pytest.raises(InvalidRequest):
                await pages.page(first_task, "wrong-source", b, result[0]["next_cursor"])
            for index in range(7):
                await pages.page(first_task, f"read-{index}", b if index < 4 else a, "start")
            with pytest.raises(LimitsExceeded):
                await pages.page(first_task, "ninth", b, "start")
        async with pages.attempt(second_task):
            with pytest.raises(NotFound):
                await pages.page(second_task, "other-task-source", a, "start")
            with pytest.raises(InvalidRequest):
                await pages.page(second_task, "other-task-cursor", _by_path(other)[EAST]["snapshot_id"],
                                 result[0]["next_cursor"])


async def test_revocation_while_model_holds_one_source_blocks_multi_source_publication(repos, tmp_path):
    private = "PRIVATE-EAST-SALES-45"
    entered, release = asyncio.Event(), asyncio.Event()

    def first(context):
        ref = _by_path(_manifest(context))[EAST]["snapshot_id"]
        return tool_step((PAGE_TOOL, {"snapshot_id": ref, "byte_cursor": "start"}))

    class InFlight(ScriptedModelAdapter):
        async def next_step(self, context, *, max_output_tokens=None):
            if self.calls:
                assert private in str(context.messages)
                entered.set()
                await release.wait()
            return await super().next_step(context, max_output_tokens=max_output_tokens)

    system = _system(tmp_path, repos, InFlight([first, result_step(private)]))
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        offer = _offer(cid, binding, [_source(EAST, private.encode()), _source(WEST, b"other source")])
        draft = await _stage(api, device, "many-inflight", offer)
        accepted = await _accept(api, cid, "many-inflight", draft)
        in_flight = asyncio.create_task(system.worker().run_once())
        try:
            await asyncio.wait_for(entered.wait(), 15)
            assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        finally:
            release.set()
            result = await asyncio.wait_for(in_flight, 15)
        assert result.status is not TaskStatus.SUCCEEDED and result.result_ref is None
        assert private not in str(await page(api, cid))
        assert private not in str(await repos.events.list(ACTOR.scope_id, task_id=accepted["task_id"]))
        assert all(private.encode() not in file.read_bytes()
                   for file in (tmp_path / "artifacts").rglob("*") if file.is_file())
        async with system.dialogue.store.transaction() as tx:
            revoked = await tx.get("workspace_snapshots", draft["snapshot_id"])
            assert revoked["seal_key"] is revoked["payload"] is None
            assert await tx.rows("workspace_sealed_artifacts", {"snapshot_id": draft["snapshot_id"]}) == []


async def test_multi_source_validation_preserves_the_old_single_source_path(repos, tmp_path):
    system = _system(tmp_path, repos, ScriptedModelAdapter([]))
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        split_8192 = b"a" * 4094 + "🌲".encode() + b"b" * 4094
        max_file = b"x" * (24 * 1024)
        assert len(split_8192) == 8192
        invalid = {
            "credential-name": [_source("凭据.txt", b"x"), _source(WEST, b"public")],
            "absolute": [_source("C:/private.txt", b"x"), _source(WEST, b"public")],
            "same-source": [_source(EAST, b"old"), _source(EAST, b"new")],
            "binary-text": [_source(EAST, b"x\0y")],
            "max-files": [_source(f"f{i}.txt", b"x") for i in range(5)],
            "max-file-bytes": [_source(EAST, max_file + b"x"), _source(WEST, b"x")],
            "max-total-bytes": [_source(EAST, max_file), _source(WEST, b"x" * 8193)],
            "real-utf8-page-count": [_source(EAST, max_file), _source(WEST, split_8192)],
        }
        for key, files in invalid.items():
            response = await api.post(UPLOAD, headers=_headers(device, key), json=_offer(cid, binding, files))
            assert response.status_code in {400, 413}, (key, response.status_code, response.text)
        allowed = _offer(cid, binding, [_source(EAST, max_file), _source(WEST, b"x" * 8192)])
        staged = await _stage(api, device, "valid", allowed)
        assert [item["total_bytes"] for item in staged["sources"]] == [24576, 8192]
        legacy, _ = await _snapshot(api, device, cid, binding, b"single", "single", question=QUESTION)
        assert "sources" not in legacy and legacy["relative_path"] == "月报/交接.txt"

    off = _system(tmp_path, repos, ScriptedModelAdapter([result_step("ordinary")]), enabled=False)
    async with off.lifespan(), clients(off) as (api, _, _):
        skills = (await api.get("/dialogue/skills")).json()
        assert "workspace_multi_source" not in skills and skills["workspace_pages"] == 1
        assert (await api.post(UPLOAD, headers=_headers(device, "another"), json=allowed)).status_code == 404
        message = await send(api, cid, QUESTION, "valid", mode="text", workspace_snapshot_id=staged["snapshot_id"])
        assert message.status_code == 404
        assert (await send(api, cid, QUESTION, "ordinary")).status_code == 202
