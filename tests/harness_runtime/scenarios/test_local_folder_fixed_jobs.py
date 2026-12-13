"""Exercise browser-bridge CSV routes with separate API and bridge listeners."""

from dataclasses import replace
from hashlib import sha256

import pytest

from harness.api.app import create_app
from harness.api.fixed_jobs import PREFIX as JOBS
from harness.api.table_sync import REGISTER, VERSIONS
from harness.contracts import TaskStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter
from scripts.harness.remote_folder_bridge import create_bridge

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, Wire, bound_socket
from .test_local_folder_bridge import _connect, _open, _selection
from .test_local_session_bridge import _json_ok
from .test_h3b_devices import _system as _disabled_system
from .test_p4c_fixed_jobs import _system
from .test_w4_http_ops import response_json
from .test_remote_local_folder_bridge import browser, build_files, credentials, listening


pytestmark = pytest.mark.asyncio
INITIAL = "仓库,备注\r\n007,甲\r\n7,乙\r\n".encode()
CHANGED = "仓库,备注\r\n007,甲\r\n7,甲\r\n7,乙\r\n,丙\r\n".encode()


async def _publish(api, project, raw, key, *, source=None, revision=None):
    headers = {"Idempotency-Key": key, "Content-Type": "application/octet-stream"}
    prefix = f"/foreground/projects/{project}"
    if source:
        path = prefix + f"/sources/{source}/versions"
        headers["Expected-Revision"] = str(revision)
        return await response_json(api.put(path, headers=headers, content=raw))
    return await response_json(api.post(prefix + "/uploads", params={"filename": "库存.csv"}, headers=headers, content=raw))


async def _approval(api, route, form, headers):
    prepared = await _json_ok(api.post(route + "/prepare", json=form, headers=headers))
    return form | {k: prepared[k] for k in ("sha256", "revision", "approval", "sequence")} | {"confirm": True}


async def test_local_csv_foreground_sync_and_worker_reuse(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    system.config = replace(system.config, remote_local_folders=True)
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    selected = folder / "库存.csv"
    selected.write_bytes(INITIAL)
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            wire = Wire(create_app(system, auth))
            async with listening(wire, server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                bridge = create_bridge(upstream, ACTOR, tmp_path / "paired", origin, web, chooser=Chooser(folder), clock=utcnow)
                async with listening(bridge, bridge_socket), browser(origin, tokens[0]) as api, browser(origin, tokens[1]) as peer:
                    flags = await _json_ok(api.get("/dialogue/skills"))
                    assert flags["table_sync"] == 1 and flags["device_fixed_jobs"] == 1
                    await _connect(api)
                    opened = await _json_ok(_open(api, await _selection(api), "open-project"))
                    project = opened["project"]["id"]
                    cid = (await response_json(api.post("/conversations", json={"project_id": project, "title": "库位统计"})))["id"]
                    upload = await _publish(api, project, INITIAL, "first-source")
                    source = upload["source_id"]
                    route = f"/projects/{project}/local-folder/table-operations"
                    file = {"path": selected.name}
                    common = file | {"source_id": source}
                    observed = await _json_ok(api.post(route + "/file", json=file))
                    assert observed["columns"] == ["仓库", "备注"]
                    assert observed["sha256"] == sha256(INITIAL).hexdigest()
                    assert not any(path.startswith(route) for _, path in wire.calls)
                    assert (await peer.post(route + "/file", json=file)).status_code == 404
                    assert (await api.post(route + "/file", json={"path": "../库存.csv"})).status_code == 400

                    bind_key = {"Idempotency-Key": "bind-table"}
                    approval = await _approval(api, route, common | {"operation": "bind"}, bind_key)
                    assert (await api.post(route + "/bind", json=approval | {"confirm": False}, headers=bind_key)).status_code in {400, 422}
                    assert (await api.post(route + "/bind", json=approval | {"sha256": "0" * 64}, headers=bind_key)).status_code == 409
                    wire.drop_once.add(("POST", REGISTER))
                    assert (await api.post(route + "/bind", json=approval, headers=bind_key)).status_code == 503
                    selected.write_bytes(CHANGED)
                    binding = await _json_ok(api.post(route + "/bind", json=approval, headers=bind_key))
                    assert binding["status"] == "active"
                    listing = f"/projects/{project}/table-syncs"
                    assert len((await _json_ok(api.get(listing)))["items"]) == 1

                    selected.write_bytes(CHANGED)
                    sync_key = {"Idempotency-Key": "publish-table"}
                    approval = await _approval(api, route, common | {"operation": "sync"}, sync_key)
                    selected.write_bytes(INITIAL)
                    assert (await api.post(route + "/sync", json=approval, headers=sync_key)).status_code == 409
                    selected.write_bytes(CHANGED)
                    wire.drop_once.add(("PUT", VERSIONS))
                    assert (await api.post(route + "/sync", json=approval, headers=sync_key)).status_code == 503
                    selected.write_bytes(INITIAL)
                    receipt = await _json_ok(api.post(route + "/sync", json=approval, headers=sync_key))
                    assert receipt["revision"] == upload["revision"] + 1 and receipt["replayed"]
                    assert receipt["sha256"] == sha256(CHANGED).hexdigest()
                    assert (await _json_ok(api.post(route + "/sync", json=approval, headers=sync_key)))["revision"] == receipt["revision"]
                    job = common | {"operation": "job", "conversation_id": cid, "column": "仓库"}
                    headers = {"Idempotency-Key": "original-counts"}
                    assert (await api.post(route + "/prepare", json=job, headers=headers)).status_code == 409

                    selected.write_bytes(CHANGED)
                    proposal = await _approval(api, route, job, headers)
                    assert (await api.post(route + "/submit", json=proposal,
                                           headers={"Idempotency-Key": "changed-key"})).status_code == 409
                    wire.drop_once.add(("POST", JOBS + "/submit"))
                    assert (await api.post(route + "/submit", json=proposal, headers=headers)).status_code == 503
                    selected.write_bytes(INITIAL)
                    replay = await response_json(api.post(route + "/submit", json=proposal, headers=headers))
                    assert replay["verified"] is False and replay["published"] is False
                    done = await system.worker().run_once()
                    assert done.task_id == replay["task_id"] and done.status is TaskStatus.SUCCEEDED, done.error
                    assert await system.worker().run_once() is None and model.calls == []
                    final = await _json_ok(api.post(route + "/status", json=proposal, headers=headers))
                    assert final["task_id"] == replay["task_id"] and final["reply_id"] == replay["reply_id"]
                    assert final["verified"] and final["published"] and final["available"]
                    assert final["total_rows"] == 4 and final["group_count"] == 3
                    page = await _json_ok(api.get(f"/conversations/{cid}/messages"))
                    assert any(item["id"] == final["reply_id"] and item["status"] == "succeeded" for item in page["items"])

                    stale_key = {"Idempotency-Key": "publisher-race"}
                    stale = await _approval(api, route, common | {"operation": "sync"}, stale_key)
                    competing = "仓库,备注\n南区,外部上传\n".encode()
                    overwritten = await _publish(api, project, competing, "other-version", source=source,
                                                 revision=receipt["revision"])
                    assert overwritten["revision"] > receipt["revision"]
                    assert (await api.post(route + "/sync", json=stale, headers=stale_key)).status_code == 409
                    await _json_ok(api.delete(listing + "/" + binding["sync_id"]))
                    assert (await api.post(route + "/status", json=proposal, headers=headers)).status_code == 404
                    assert (await api.post(route + "/sync", json=stale, headers=stale_key)).status_code == 404
                    assert not any(path.startswith(route) for _, path in wire.calls)


async def test_table_tools_stay_off_without_scope_capability(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = _disabled_system(tmp_path, repos, utcnow, model=model)
    system.config = replace(system.config, remote_local_folders=True)
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            async with listening(create_app(system, auth), server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                bridge = create_bridge(upstream, ACTOR, tmp_path / "paired", origin, web, chooser=Chooser(folder), clock=utcnow)
                async with listening(bridge, bridge_socket), browser(origin, tokens[0]) as api:
                    flags = await _json_ok(api.get("/dialogue/skills"))
                    assert {"device_fixed_jobs", "table_sync"}.isdisjoint(flags)
                    await _connect(api)
                    project = (await _json_ok(_open(api, await _selection(api), "old-project")))["project"]["id"]
                    assert (await _json_ok(api.get(f"/projects/{project}/local-folder")))["status"] == "available"
                    assert (await api.post(f"/projects/{project}/local-folder/table-operations/file",
                                           json={"path": "库存.csv"})).status_code == 404

