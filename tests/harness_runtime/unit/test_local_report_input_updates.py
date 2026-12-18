"""Same display name never substitutes for a published source or device identity."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from harness.device_workspace import _Budget, _tree, root_identity
from scripts.harness.local_device_session import HostState
from scripts.harness.local_folder_tree import Grant, LocalRoot
from scripts.harness.local_report_input_updates import compare_local_sources, record_local_source


def test_local_report_input_comparison_requires_the_original_mapping_and_grant(tmp_path):
    root = tmp_path / "workspace"
    for month, amount in (("January", "10"), ("February", "20")):
        folder = root / month
        folder.mkdir(parents=True)
        (folder / "orders.csv").write_bytes(f"order,amount\n1,{amount}\n".encode())
    local = LocalRoot(root, root_identity(root))
    grant = Grant("folder", "project", "binding", 1, "device", 1, "credential", "selected-directory", "orders")
    device = SimpleNamespace(owner="owner", host_state=HostState(tmp_path / "state"))
    separate_device = SimpleNamespace(owner="owner", host_state=HostState(tmp_path / "other-state"))
    sources = [{"source_id": "source_january", "revision": 1}, {"source_id": "source_february", "revision": 1}]

    with _tree(root) as reader:
        for source, month in zip(sources, ("January", "February"), strict=True):
            path = month + "/orders.csv"
            raw, version = reader.read((month, "orders.csv"), _Budget(), with_version=True)
            assert raw
            record_local_source(device, grant, path, version, source["source_id"], source["revision"])
    (root / "January" / "orders.csv").write_bytes(b"order,amount\n1,30\n")

    assert compare_local_sources(device, grant, local, sources) == {"source_january": "changed", "source_february": "same"}
    unknown = {"source_january": "unchecked", "source_february": "unchecked"}
    assert compare_local_sources(separate_device, grant, local, sources) == unknown
    assert compare_local_sources(device, replace(grant, binding_generation=2), local, sources) == unknown
    assert compare_local_sources(device, replace(grant, device_generation=2), local, sources) == unknown
    assert compare_local_sources(device, grant, local, [sources[0] | {"revision": 2}, sources[1]]) == {
        "source_january": "unchecked", "source_february": "same",
    }


@pytest.mark.asyncio
async def test_approved_publication_registers_local_mapping_only_when_report_checks_are_enabled(tmp_path):
    import httpx
    from fastapi import FastAPI
    from scripts.harness.local_folder_order_refunds import install_order_refunds_bridge

    root = tmp_path / "project"
    root.mkdir()
    (root / "orders.csv").write_bytes(b"order,amount\n1,10\n")
    local = LocalRoot(root, root_identity(root))
    grant = Grant("folder", "project", "binding", 1, "device", 1, "credential", "selected-directory", "orders")
    device = SimpleNamespace(owner="owner", host_state=HostState(tmp_path / "state"))

    class Tree:
        session = device

        async def _start(self, project_id):
            assert project_id == grant.project_id
            return grant, 1, local

        async def _finish(self, project_id, checked, epoch, root):
            assert (project_id, checked, epoch, root) == (grant.project_id, grant, 1, local)

    class PublishedSource:
        report_updates = False

        async def user_api(self, method, path):
            assert (method, path) == ("GET", "/dialogue/skills")
            return {"order_refund_reconciliation": 1, "project_report_updates": int(self.report_updates)}

        async def foreground_upload(self, project_id, name, content, key):
            assert project_id == grant.project_id and name == "orders.csv" and content.startswith(b"order,amount")
            return {"source_id": "source_orders", "revision": 1}

    with _tree(root) as reader:
        _, version = reader.read(("orders.csv",), _Budget(), with_version=True)
    request = {"path": "orders.csv", "version": version, "confirm": True}
    sources = [{"source_id": "source_orders", "revision": 1}]
    service = PublishedSource()
    app = FastAPI()
    install_order_refunds_bridge(app, tree=Tree(), authority=service, available=lambda request: True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/projects/project/local-folder/order-refunds/table"
        disabled = await client.post(path, json=request, headers={"Idempotency-Key": "publish-with-c3-off"})
        assert disabled.status_code == 200 and not device.host_state.path.exists()
        assert compare_local_sources(device, grant, local, sources) == {"source_orders": "unchecked"}
        service.report_updates = True
        enabled = await client.post(path, json=request, headers={"Idempotency-Key": "publish-with-c3-on"})
        assert enabled.json() == disabled.json()
        assert compare_local_sources(device, grant, local, sources) == {"source_orders": "same"}
