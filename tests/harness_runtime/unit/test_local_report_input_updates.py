"""Same display name never substitutes for a published source or device identity."""
from dataclasses import replace
from types import SimpleNamespace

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
