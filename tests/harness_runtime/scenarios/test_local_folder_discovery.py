"""A signed-in project user finds local sources without submitting their contents."""

import asyncio
from threading import Event

import pytest

from harness.contracts import utcnow
from harness.device_workspace import MAX_ENTRIES, MAX_FILES
from harness.runtime.models import ScriptedModelAdapter
from scripts.harness import local_folder_discovery
from ..fakes import Clock
from ..unit.test_repositories import repos  # noqa: F401
from .test_h3b_devices import _system
from .test_local_folder_bridge import _connect
from .test_local_folder_tree import _assert_redacted, _create_folder, _directory_redirect, _socket_server, _tree_path
from .test_local_session_bridge import SESSION, _json_ok


pytestmark = pytest.mark.asyncio


def _write(root, path, text):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    return file


async def test_months_headers_local_matching_and_explicit_exclusions(repos, tmp_path):
    folder = tmp_path / "合成研究"
    sibling = tmp_path / "另一个项目"
    _write(folder, "2026-01/订单.csv", '"订单编号","退款,金额",api_key\nJAN-SENTINEL\n' * 300)
    _write(folder, "2026-02/订单.csv", "订单编号,退款金额\nFEB-SENTINEL\n")
    _write(folder, "归档/2026-02/订单.csv", "订单编号,退款金额\nBACKUP-SENTINEL\n")
    _write(folder, "2026-03/排班.csv", "工号,班次\nMARCH-UNRELATED-SENTINEL\n")
    _write(folder, "2025-11/订单.csv", "订单编号,退款金额\nOTHER-MONTH-SENTINEL\n")
    _write(folder, "财务流程.md", "内部标记 PRIVATE-ROW-SENTINEL\n对账口径采用实际退款入账日。\n")
    _write(folder, ".hidden/2026-02/订单.csv", "HIDDEN-SENTINEL\n")
    _write(folder, "密钥/PRIVATE-NAME.txt", "SECRET-SENTINEL\n")
    _write(sibling, "2026-01/其他订单.csv", "订单编号\nOTHER-PROJECT-SENTINEL\n")

    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, Clock(utcnow()), model=model)
    async with system.lifespan(), _socket_server(system, tmp_path, folder, sibling) as (owner, peer, _):
        await _connect(owner)
        assert (await _json_ok(owner.get("/dialogue/skills")))["local_folder_discovery"] == 1
        assert "local_folder_discovery" not in await _json_ok(peer.get("/dialogue/skills"))
        main = await _create_folder(owner, "discovery-main")
        other = await _create_folder(owner, "discovery-other")
        endpoint = _tree_path(main) + "/discovery"
        values = {"question": "比较2026年一月与二月的订单、退款，并确认对账口径",
                  "months": ["2026-01", "2026-02", "2026-03"]}
        response = await owner.post(endpoint, json=values)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store", response.text
        _assert_redacted(response, str(folder), str(sibling), "-SENTINEL", ".hidden", "PRIVATE-NAME", "api_key", "实际退款入账日")
        result = response.json()
        assert result["requested_months"] == ["2026-01", "2026-02", "2026-03"]
        assert result["missing_months"] == ["2026-03"] and result["coverage"]["other_months"] == 1
        items = {item["path"]: item for item in result["candidates"]}
        assert set(items) == {"2026-01/订单.csv", "2026-02/订单.csv", "归档/2026-02/订单.csv", "财务流程.md"}
        jan = items["2026-01/订单.csv"]
        assert jan["months"] == ["2026-01"] and not jan["archived"]
        assert jan["headers"] == ["订单编号", "退款,金额", "（已隐藏）"]
        assert "header" in jan["reasons"] and "month" in jan["reasons"]
        assert items["归档/2026-02/订单.csv"]["archived"]
        assert items["财务流程.md"]["matching_lines"] == [2]

        corrected = await _json_ok(owner.post(endpoint, json=values | {"months": ["2026-02"], "exclude": ["归档"]}))
        assert [item["path"] for item in corrected["candidates"] if item["format"] == "csv"] == ["2026-02/订单.csv"]
        assert {"code": "excluded", "count": 1, "paths": ["归档"]} in corrected["coverage"]["omissions"]
        inferred = await _json_ok(owner.post(endpoint, json={"question": "找二月的订单"}))
        assert inferred["requested_months"] == ["02"]
        assert "2026-02/订单.csv" in {item["path"] for item in inferred["candidates"]}
        assert "2026-01/订单.csv" not in {item["path"] for item in inferred["candidates"]}
        other_results = await _json_ok(owner.post(_tree_path(other) + "/discovery", json=values))
        assert {item["path"] for item in other_results["candidates"]} == {"2026-01/其他订单.csv"}
        assert (await peer.post(endpoint, json=values)).status_code == 404
        assert (await owner.post(endpoint, json=values, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 404
        assert (await owner.post(endpoint, json=values | {"exclude": ["../other"]})).status_code == 400
        assert (await _json_ok(owner.get("/conversations")))["items"] == []
        assert not model.calls


async def test_bounded_search_still_allows_explicit_file_without_traversal(repos, tmp_path):
    folder = tmp_path / "Big folder"
    deep = "a/b/c/d/e/target.csv"
    file = _write(folder, deep, "exact_column,amount\nTARGET-DATA\n")
    for i in range(MAX_ENTRIES + 15):
        _write(folder, f"table-{i:04d}.csv", "header,amount\nDATA\n")
    _write(folder, "target.md", "RAW-ON-DEMAND Only if I explicitly open it.\n")
    outside = tmp_path / "external"
    _write(outside, "target.csv", "external-only\n")
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan(), _socket_server(system, tmp_path, folder) as (owner, _, __):
        await _connect(owner)
        route = _tree_path(await _create_folder(owner, "discovery-budget"))
        endpoint = route + "/discovery"
        search = await _json_ok(owner.post(endpoint, json={"question": "查 amount"}))
        assert search["coverage"]["examined_entries"] == MAX_ENTRIES
        assert search["coverage"]["sampled_files"] <= MAX_FILES
        assert len(search["candidates"]) <= 20
        assert "entry_limit" in {row["code"] for row in search["coverage"]["omissions"]}
        assert deep not in {item["path"] for item in search["candidates"]}
        selected = await _json_ok(owner.get(endpoint + "/inspect", params={"path": deep}))
        assert selected["headers"] == ["exact_column", "amount"]
        assert "TARGET-DATA" not in str(selected)
        file.write_text("changed_name,amount\nNO-ROW-EXPOSURE\n", encoding="utf-8")
        updated = await _json_ok(owner.get(endpoint + "/inspect", params={"path": deep}))
        assert updated["headers"] == ["changed_name", "amount"] and updated["local_version"] != selected["local_version"]
        body = await _json_ok(owner.get(route + "/preview", params={"path": "target.md"}))
        assert body["text"].startswith("RAW-ON-DEMAND")

        with _directory_redirect(folder / "linked", outside):
            unsafe = await owner.get(endpoint + "/inspect", params={"path": "linked/target.csv"})
            assert unsafe.status_code == 404, unsafe.text
            _assert_redacted(unsafe, str(outside), "external-only")
        malformed = _write(folder, "malformed.csv", '"unfinished\nPRIVATE-ROW-IS-NOT-A-HEADER\n')
        result = await _json_ok(owner.get(endpoint + "/inspect", params={"path": malformed.name}))
        assert not result["headers"] and "PRIVATE-ROW" not in str(result)
        assert result["omissions"][0]["code"] == "header_unavailable"


async def test_discovery_discards_late_results_after_revocation(repos, tmp_path, monkeypatch):
    folder = tmp_path / "Revocable"
    _write(folder, "unpublished.csv", "category,value\nrow,1")
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, Clock(utcnow()), model=model)
    blocked, release = Event(), Event()
    actual = local_folder_discovery.discover

    def after_read(*args, **kwargs):
        result = actual(*args, **kwargs)
        blocked.set()
        assert release.wait(8), "did not release the local read"
        return result

    monkeypatch.setattr(local_folder_discovery, "discover", after_read)
    async with system.lifespan(), _socket_server(system, tmp_path, folder) as (owner, _, __):
        await _connect(owner)
        project = await _create_folder(owner, "discovery-revocation")
        endpoint = _tree_path(project) + "/discovery"
        pid, bid = project["project"]["id"], project["binding"]["id"]
        posted = {"question": "Find category"}
        pending = asyncio.create_task(owner.post(endpoint, json=posted))
        try:
            assert await asyncio.to_thread(blocked.wait, 8)
            parallel = await owner.post(endpoint, json=posted)
            assert parallel.status_code == 409
            assert (await _json_ok(owner.delete(f"/projects/{pid}/workspaces/{bid}")))["status"] == "revoked"
        finally:
            release.set()
            response = await pending
        assert response.status_code == 409, response.text
        assert "candidates" not in response.json()
        _assert_redacted(response, str(folder), "unpublished.csv")
        assert (await owner.get(endpoint + "/inspect", params={"path": "unpublished.csv"})).status_code in {404, 409}
        await _json_ok(owner.delete(SESSION))
        assert (await owner.post(endpoint, json=posted)).status_code in {404, 409}
        assert not model.calls
