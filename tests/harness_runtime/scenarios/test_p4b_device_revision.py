from hashlib import sha256

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus
from harness.device_revision import REVISION_INSTRUCTION
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.workspace_pages import PAGE_TOOL

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from ..unit.test_device_revision import patch
from .test_dialogue import clients
from .test_h3b1_workspace import _paired_conversation
from .test_p4a_device_export import _approved, _auth, _post
from .test_workspace_pages import _last_page, _manifest, _snapshot


pytestmark = pytest.mark.asyncio
QUESTION = REVISION_INSTRUCTION + "请把交接箱数改成 12。"
ORIGINAL = "交接 9 箱\r\n下一班复核\r\n".encode()
REVISED = "交接 12 箱\r\n下一班复核\r\n".encode()
DESTINATION = sha256(b"revision-copy").hexdigest()


def _system(path, repos, *, enabled=True):
    def page(context):
        return tool_step((PAGE_TOOL, {"snapshot_id": _manifest(context)["snapshot_id"], "byte_cursor": "start"}))

    def suggest(context):
        receipt, _ = _last_page(context)
        assert "交接 9 箱" in receipt
        return result_step(patch(["-交接 9 箱", "+交接 12 箱"]))

    return build_system(
        HarnessConfig(artifact_root=path / "artifacts"), ScriptedModelAdapter([page, suggest]), repos=repos, clock=Clock(),
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(path)], "tools": [PAGE_TOOL]}}},
                     "features": {ACTOR.scope_id: {"local_devices": True, "workspace_pages": True,
                                                 "device_export": True, "device_revision": enabled}}},
    )


async def _prepare(api, device, cid, binding, accepted, *, key="revision", **changes):
    body = {"conversation_id": cid, "message_id": accepted["reply_id"], "binding_id": binding["id"],
            "base_sha256": sha256(ORIGINAL).hexdigest(), "destination_digest": DESTINATION}
    return await api.post("/device/v1/exports/prepare-revision", headers=_auth(device) | {"Idempotency-Key": key},
                          json=body | changes)


async def test_original_verified_project_revision_has_one_distinct_write_receipt(repos, tmp_path):
    system = _system(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, colleague, _):
        assert (await api.get("/dialogue/skills")).json()["device_revision"] == 1
        _, cid, device, binding = await _paired_conversation(api)
        _, accepted = await _snapshot(api, device, cid, binding, ORIGINAL, "suggestion", question=QUESTION)
        finished = await system.worker().run_once()
        assert finished.task_id == accepted["task_id"] and finished.status is TaskStatus.SUCCEEDED
        assert (await _prepare(api, device, cid, binding, accepted, base_sha256=DESTINATION)).status_code == 409
        prepared = await _prepare(api, device, cid, binding, accepted)
        assert prepared.status_code == 201, prepared.text
        selected = prepared.json()
        assert selected["operation"] == "save_revision" and selected["original_changed"] is False
        assert selected["artifact_id"] == finished.result_ref and selected["task_id"] == finished.task_id
        assert selected["sha256"] == sha256(REVISED).hexdigest() and "+交接 12 箱" in selected["proposal"]
        assert (await _prepare(api, device, cid, binding, accepted)).json()["export_id"] == selected["export_id"]
        assert (await _prepare(api, device, cid, binding, accepted, destination_digest="0" * 64)).status_code == 409
        status_path = f"/conversations/{cid}/device-exports/{selected['export_id']}"
        assert "proposal" not in (await api.get(status_path)).json()
        assert (await colleague.get(status_path)).status_code == 404
        choices = f"/conversations/{cid}/messages/{accepted['reply_id']}/device-export-sources"
        assert (await api.get(choices)).status_code == 404
        assert (await _post(api, device, "content", selected)).status_code == 409
        await _approved(api, device, selected)
        download = await _post(api, device, "content", selected)
        assert download.content == REVISED and download.headers["X-Content-Hash"] == "sha256:" + selected["sha256"]
        permission = (await _post(api, device, "begin-write", selected)).json()["permit"]
        receipt = await _post(api, device, "receipt", selected, permit=permission, outcome="written",
                              sha256=selected["sha256"])
        assert receipt.status_code == 200 and receipt.json()["receipt"]["outcome"] == "written"
        action = await api.get(status_path)
        assert action.json()["original_changed"] is False and action.json()["receipt"] == receipt.json()["receipt"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_ordinary_snapshot_reply_or_closed_capability_cannot_approve_a_revision(repos, tmp_path, enabled):
    system = _system(tmp_path, repos, enabled=enabled)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        question = "交接记录写了什么？" if enabled else QUESTION
        _, accepted = await _snapshot(api, device, cid, binding, ORIGINAL, "old", question=question)
        finished = await system.worker().run_once()
        assert finished.task_id == accepted["task_id"] and finished.status is TaskStatus.SUCCEEDED
        assert (await _prepare(api, device, cid, binding, accepted)).status_code == 404
        features = (await api.get("/dialogue/skills")).json()
        assert ("device_revision" in features) is enabled and features["device_export"] == 1
