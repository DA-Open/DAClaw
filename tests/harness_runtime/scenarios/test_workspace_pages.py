"""Original project message, private text pagination and revocation."""

import asyncio
from base64 import b64encode
from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import InvalidRequest, LimitsExceeded, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.workspace_pages import PAGE_TOOL, PRIVATE_URI

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_h3b1_workspace import _paired_conversation
from .test_h3b_devices import _bearer


pytestmark = pytest.mark.asyncio
UPLOAD = "/device/v1/workspace-snapshots"
CHECK = UPLOAD + "/check"
QUESTION = "交接记录第三页中的编号是什么？"


def _system(path, repos, clock, model, *, enabled=True):
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts"), model, repos=repos, clock=clock,
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(path)], "tools": [PAGE_TOOL]}}},
                     "features": {ACTOR.scope_id: {"local_devices": True, "workspace_pages": enabled}}},
    )


def _auth(device, actor="first"):
    return _bearer(device) | {"X-Dara-User-Authorization": "Bearer " + actor}


def _payload(cid, binding, data, question=QUESTION, path="月报/交接.txt"):
    return {"conversation_id": cid, "binding_id": binding["id"], "expected_generation": binding["generation"],
            "question_sha256": sha256(question.encode()).hexdigest(), "relative_path": path,
            "file_sha256": sha256(data).hexdigest(), "content_base64": b64encode(data).decode()}


async def _snapshot(api, device, cid, binding, data, key, question=QUESTION, path="月报/交接.txt"):
    payload = _payload(cid, binding, data, question, path)
    offered = await api.post(UPLOAD, headers=_auth(device) | {"Idempotency-Key": key}, json=payload)
    assert offered.status_code == 201, offered.text
    staged = offered.json()
    message = await send(api, cid, question, key, workspace_snapshot_id=staged["snapshot_id"])
    assert message.status_code == 202, message.text
    return staged, message.json()


def _manifest(context):
    found, = [msg["content"] for msg in context.messages if msg.get("kind") == "workspace_snapshot"]
    return json.loads(found.split("\n", 1)[1])


def _last_page(context):
    content = [message["content"] for message in context.messages if message["role"] == "tool"][-1]
    # Action status precedes the JSON page header.
    summary = next(line for line in content.splitlines() if line.startswith("{"))
    return content, json.loads(summary)


async def test_project_worker_gets_the_tail_only_through_private_pages(repos, tmp_path):
    marker = "TAIL-" + uuid4().hex
    data = ("a" * 4094 + "🌲" + "界" * 1490 + "\n" + marker).encode()
    observed = []

    def next_step(context):
        number = len(observed)
        observed.append(context)
        assert [item.name for item in context.tool_specs] == [PAGE_TOOL, "submit_result"]
        meta = _manifest(context)
        if number == 0:
            assert marker not in str(context.messages)
            return tool_step((PAGE_TOOL, {"snapshot_id": meta["snapshot_id"], "byte_cursor": "start"}))
        content, frame = _last_page(context)
        if number == 1:
            assert frame["end_byte"] == 4094 and marker not in content
        if marker in content:
            assert frame["eof"]
            return result_step("交接编号 " + marker)
        return tool_step((PAGE_TOOL, {"snapshot_id": meta["snapshot_id"], "byte_cursor": frame["next_cursor"]}))

    system = _system(tmp_path, repos, Clock(), ScriptedModelAdapter([next_step] * 4 + [result_step("Ordinary.")]))
    async with system.lifespan(), clients(system) as (api, peer, _):
        project, cid, device, binding = await _paired_conversation(api)
        draft, accepted = await _snapshot(api, device, cid, binding, data, "tail")
        task_id = accepted["task_id"]
        result = await system.worker().run_once()
        assert result.status is TaskStatus.SUCCEEDED, (
            result.error, [([tool.name for tool in item.tool_specs], [m.get("kind") for m in item.messages])
                           for item in observed],
        )
        assert len(observed) == 4
        actions = await repos.actions.list_for_task(task_id)
        assert [item.tool for item in actions] == [PAGE_TOOL] * 3
        for action in actions:
            metadata = await repos.artifacts.get(ACTOR.scope_id, action.result_ref)
            assert metadata.uri == PRIVATE_URI
            assert (await api.get(f"/artifacts/{action.result_ref}")).status_code == 404
        assert all(marker.encode() not in file.read_bytes() for file in (tmp_path / "artifacts").rglob("*") if file.is_file())
        assistant = (await page(api, cid))["items"][1]
        assert marker in assistant["text"]
        assert assistant["workspace_snapshot"]["file_sha256"] == draft["file_sha256"]
        assert len(assistant["workspace_snapshot"]["page_ranges"]) == 3
        assert (await peer.get(f"/tasks/{task_id}")).status_code == 404
        assert (await api.get(f"/artifacts/{result.result_ref}")).status_code == 200
        assert marker not in (await api.get(f"/conversations/{cid}/export")).text
        assert (await send(api, cid, "Quote the previous answer explicitly", "quote",
                           reply_to=accepted["reply_id"])).status_code == 404
        await api.delete(f"/projects/{project}/workspaces/{binding['id']}")
        assert (await api.get(f"/artifacts/{result.result_ref}")).status_code == 404
        assert (await api.get(f"/tasks/{task_id}/trace")).status_code == 404
        assert marker not in str((await page(api, cid))["items"])
        async with system.dialogue.store.transaction() as tx:
            revoked = await tx.get("workspace_snapshots", draft["snapshot_id"])
            assert revoked["seal_key"] is revoked["payload"] is None
            assert await tx.rows("workspace_sealed_artifacts", {"snapshot_id": draft["snapshot_id"]}) == []
        assert (await send(api, cid, "Continue normally", "plain")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        ordinary = system.runner._model.calls[-1]
        assert [item.name for item in ordinary.tool_specs] == ["submit_result"]
        assert marker not in str(ordinary.messages)


async def test_revocation_while_model_holds_a_page_cannot_publish_or_keep_plaintext(repos, tmp_path):
    marker = "REVOKE-" + uuid4().hex
    entered, release = asyncio.Event(), asyncio.Event()

    def first(context):
        return tool_step((PAGE_TOOL, {"snapshot_id": _manifest(context)["snapshot_id"], "byte_cursor": "start"}))

    class InFlight(ScriptedModelAdapter):
        async def next_step(self, context, *, max_output_tokens=None):
            if self.calls:
                assert marker in str(context.messages)
                entered.set()
                await release.wait()
            return await super().next_step(context, max_output_tokens=max_output_tokens)

    model = InFlight([first, result_step(marker)])
    system = _system(tmp_path, repos, Clock(), model)
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        draft, accepted = await _snapshot(api, device, cid, binding, marker.encode(), "inflight")
        in_flight = asyncio.create_task(system.worker().run_once())
        try:
            await asyncio.wait_for(entered.wait(), 8)
            assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        finally:
            release.set()
            result = await in_flight
        assert result.status is not TaskStatus.SUCCEEDED and result.result_ref is None
        assert marker not in str((await page(api, cid))["items"])
        assert marker not in str(await repos.events.list(ACTOR.scope_id, task_id=accepted["task_id"]))
        assert all(marker.encode() not in file.read_bytes() for file in (tmp_path / "artifacts").rglob("*") if file.is_file())
        async with system.dialogue.store.transaction() as tx:
            snapshot = await tx.get("workspace_snapshots", draft["snapshot_id"])
            assert snapshot["seal_key"] is snapshot["payload"] is None
            assert await tx.rows("workspace_sealed_artifacts", {"snapshot_id": draft["snapshot_id"]}) == []


async def test_page_cursor_hash_and_call_limits_are_bound_to_one_turn(repos, tmp_path):
    clock = Clock()
    system = _system(tmp_path, repos, clock, ScriptedModelAdapter([]))
    pages = system.dialogue.workspace_pages
    content = b"a" * 15000
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        a, old = await _snapshot(api, device, cid, binding, content, "one")
        b, new = await _snapshot(api, device, cid, binding, b"b" * 15000, "two", path="other.txt")
        first = await system.tasks.get(ACTOR.scope_id, old["task_id"])
        second = await system.tasks.get(ACTOR.scope_id, new["task_id"])
        async with pages.attempt(first):
            original = await pages.page(first, "stable", a["snapshot_id"], "start")
            assert await pages.page(first, "stable", a["snapshot_id"], "start") == original
            cursor = original[0]["next_cursor"]
            with pytest.raises(InvalidRequest, match="outside"):
                await pages.page(first, "forged", a["snapshot_id"], cursor.replace(":4096:", ":4097:"))
            for count in range(7):
                await pages.page(first, "distinct" + str(count), a["snapshot_id"], "start")
            with pytest.raises(LimitsExceeded, match="call limit"):
                await pages.page(first, "ninth", a["snapshot_id"], "start")
        async with pages.attempt(second):
            with pytest.raises(InvalidRequest, match="outside"):
                await pages.page(second, "wrong-file", b["snapshot_id"], cursor)
        clock.now += timedelta(hours=2)
        await system.dialogue.store.clear_expired_workspace_evidence(clock.now)
        async with system.dialogue.store.transaction() as tx:
            assert (await tx.get("workspace_snapshots", a["snapshot_id"]))["seal_key"] is None


async def test_snapshot_upload_identity_replay_and_closed_scope(repos, tmp_path):
    system = _system(tmp_path, repos, Clock(), ScriptedModelAdapter([]))
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        headers = _auth(device) | {"Idempotency-Key": "one"}
        payload = _payload(cid, binding, b"chosen")
        assert (await api.post(UPLOAD, headers=_bearer(device), json=payload)).status_code == 401
        assert (await api.post(UPLOAD, headers=_auth(device, "same-scope") | {"Idempotency-Key": "one"},
                               json=payload)).status_code == 404
        assert (await api.post(UPLOAD, headers=headers, json=payload | {"relative_path": "../secret.txt"})).status_code == 400
        assert (await api.post(UPLOAD, headers=headers, json=payload | {"relative_path": "凭据.txt"})).status_code == 400
        assert (await api.post(UPLOAD, headers=headers, json=_payload(cid, binding, b"\xff"))).status_code == 400
        result = await api.post(UPLOAD, headers=headers, json=payload)
        assert result.status_code == 201, result.text
        staged = result.json()
        assert (await api.post(UPLOAD, headers=headers, json=payload)).json() == staged
        assert (await api.post(UPLOAD, headers=headers, json=_payload(cid, binding, b"new"))).status_code == 409
        new_conversation = await api.post("/conversations", json={"project_id": project})
        other_cid = new_conversation.json()["id"]
        assert (await send(api, other_cid, QUESTION, "one", workspace_snapshot_id=staged["snapshot_id"])).status_code == 404
        assert (await send(api, cid, QUESTION, "one", workspace_snapshot_id=staged["snapshot_id"])).status_code == 202
        await api.delete(f"/projects/{project}/workspaces/{binding['id']}")
        assert (await api.post(CHECK, headers=headers, json={k: payload[k] for k in
                               ("conversation_id", "binding_id", "question_sha256")})).status_code == 404

    off = _system(tmp_path, repos, Clock(), ScriptedModelAdapter([result_step("Ordinary.")]), enabled=False)
    async with off.lifespan(), clients(off) as (api, _, _):
        assert "workspace_pages" not in (await api.get("/dialogue/skills")).json()
        assert (await send(api, cid, QUESTION, "ordinary", workspace_snapshot_id=staged["snapshot_id"])).status_code == 404
