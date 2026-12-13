"""Exercise the F1-bound, read-only local folder tree over real loopback HTTP."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import os
import subprocess
from threading import Event

import pytest

from harness.contracts import utcnow

from ..fakes import Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, bound_socket, serve
from .test_h3b_devices import _project, _system
from .test_local_folder_bridge import _connect, _open, _selection
from .test_local_session_bridge import PING, SESSION, _json_ok


pytestmark = pytest.mark.asyncio
RECENT = "/me/local-folder-projects/recent"


def _tree_path(project):
    return f"/projects/{project['project']['id']}/local-folder"


async def _create_folder(api, key):
    return await _json_ok(_open(api, await _selection(api), key))


async def _status(api, root, expected):
    result = await _json_ok(api.get(root))
    assert result["status"] == expected, result
    return result


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _assert_redacted(response, *private_values):
    # Parse JSON before checking so Windows separators cannot hide in escapes.
    values = tuple(_strings(response.json()))
    assert all(secret not in value for secret in private_values for value in values)


async def _denied(response, *private_values, statuses=(400, 403, 404, 409, 410, 413, 415, 422, 503)):
    result = await response
    assert result.status_code in statuses, result.text
    payload = result.json()
    assert "entries" not in payload and "text" not in payload
    _assert_redacted(result, *private_values)


@contextmanager
def _directory_redirect(location, target):
    if os.name == "nt":
        # A junction exercises Windows reparse handling without needing admin
        # access or the optional symlink development setting.
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(location), str(target)],
            capture_output=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        try:
            yield
        finally:
            location.rmdir()
    else:
        location.symlink_to(target, target_is_directory=True)
        try:
            yield
        finally:
            location.unlink()


async def test_local_tree_pages_one_directory_and_rejects_stale_or_foreign_cursors(repos, tmp_path):
    first = tmp_path / "Industrial notes"
    second = tmp_path / "Other notes"
    nested = first / "Projects" / "深层"
    nested.mkdir(parents=True)
    second.mkdir()
    (second / "other.txt").write_text("other-project-only", encoding="utf-8")
    (nested / "nested.txt").write_text("nested-contents-only", encoding="utf-8")
    (first / "summary.xlsx").write_bytes(b"sheet-contents-only")
    (first / "alpha.md").write_text("root-contents-only", encoding="utf-8")
    for index in reversed(range(112)):
        (first / f"record-{index:03d}.txt").write_text("one-layer-contents-only", encoding="utf-8")

    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan(), _socket_server(system, tmp_path, first, second) as (owner, peer, _):
        assert (await _json_ok(owner.get("/dialogue/skills")))["local_folder_tree"] == 1
        assert "local_folder_tree" not in await _json_ok(peer.get("/dialogue/skills"))
        await _connect(owner)
        main, sibling = await _create_folder(owner, "tree-first"), await _create_folder(owner, "tree-second")
        route, sibling_route = _tree_path(main), _tree_path(sibling)
        assert (await _status(owner, route, "available"))["alias"] == first.name
        assert (await peer.get(route)).status_code == 404
        assert (await peer.get(route + "/entries")).status_code == 404
        assert (await owner.get(route + "/entries", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 404

        first_response = await owner.get(route + "/entries")
        assert first_response.status_code == 200, first_response.text
        assert first_response.headers["Cache-Control"] == "no-store"
        _assert_redacted(first_response, str(first), str(second), "root-contents-only", "nested-contents-only",
                         "sheet-contents-only", "one-layer-contents-only", "other-project-only")
        first_page = first_response.json()
        assert first_page["path"] == "" and first_page["next_cursor"]
        assert len(first_page["entries"]) <= 100 and not first_page["limited"]
        repeated = await _json_ok(owner.get(route + "/entries"))
        assert repeated["entries"] == first_page["entries"]

        names, used_cursors = {}, set()
        page = first_page
        while True:
            assert len(page["entries"]) <= 100
            for entry in page["entries"]:
                assert entry["name"] not in names
                assert set(entry) == {"name", "kind", "previewable", "size_bytes"}
                names[entry["name"]] = entry
            cursor = page["next_cursor"]
            if cursor is None:
                break
            assert cursor not in used_cursors
            used_cursors.add(cursor)
            page = await _json_ok(owner.get(route + "/entries", params={"cursor": cursor}))

        expected = {"Projects", "summary.xlsx", "alpha.md", *(f"record-{i:03d}.txt" for i in range(112))}
        assert set(names) == expected
        assert names["Projects"]["kind"] == "directory" and names["Projects"]["size_bytes"] is None
        assert not names["Projects"]["previewable"]
        assert names["summary.xlsx"]["kind"] == "file" and not names["summary.xlsx"]["previewable"]
        assert names["alpha.md"]["kind"] == "file" and names["alpha.md"]["previewable"]
        child = await _json_ok(owner.get(route + "/entries", params={"path": "Projects"}))
        assert [entry["name"] for entry in child["entries"]] == ["深层"]
        child = await _json_ok(owner.get(route + "/entries", params={"path": "Projects/深层"}))
        assert child["path"] == "Projects/深层"
        assert [entry["name"] for entry in child["entries"]] == ["nested.txt"]

        params = {"cursor": first_page["next_cursor"]}
        await _denied(owner.get(sibling_route + "/entries", params=params), str(second), statuses=(409,))
        await _denied(owner.get(route + "/entries", params=params | {"path": "Projects"}), str(first), statuses=(409,))
        damaged = first_page["next_cursor"][:-2] + ("aa" if first_page["next_cursor"][-2:] != "aa" else "bb")
        await _denied(owner.get(route + "/entries", params={"cursor": damaged}), str(first), statuses=(409,))

        (first / "alpha.md").write_text("external-longer-edit", encoding="utf-8")
        await _denied(owner.get(route + "/entries", params=params), str(first), statuses=(409,))
        latest = await _json_ok(owner.get(route + "/entries"))
        refreshed = {"cursor": latest["next_cursor"]}
        (first / "new-file.csv").write_bytes(b"late")
        await _denied(owner.get(route + "/entries", params=refreshed), str(first), statuses=(409,))
        latest = await _json_ok(owner.get(route + "/entries"))
        await _json_ok(owner.delete(SESSION))
        await _connect(owner, explicit=True)
        await _denied(owner.get(route + "/entries", params={"cursor": latest["next_cursor"]}), str(first), statuses=(409,))
        assert (await _json_ok(owner.get(sibling_route + "/entries")))["entries"][0]["name"] == "other.txt"


@contextmanager
def _tmp_link(source, target):
    os.link(target, source)
    try:
        yield
    finally:
        source.unlink()


async def test_local_preview_revalidates_disk_bytes_and_filters_unsafe_entries(repos, tmp_path):
    root = tmp_path / "Reading folder"
    child, outside = root / "Field notes", tmp_path / "Outside files"
    child.mkdir(parents=True)
    outside.mkdir()
    external = outside / "restricted.txt"
    external.write_text("outside-fixture-marker", encoding="utf-8")
    actual, new = b"## Entry\nVisible <tag>\n", b"## Entry\nChanged <tag>\n"
    text_file = child / "Entry.md"
    text_file.write_bytes(actual)
    (child / "passwords.txt").write_bytes(b"filtered-name")
    (child / "invalid.txt").write_bytes(b"\xff\xfe\x80\x00")
    (child / "large.txt").write_bytes(b"x" * (64 * 1024 + 1))
    (child / "document.pdf").write_bytes(b"non-text-format")
    (child / "empty.md").touch()
    credential = "dara-device-" + "a" * 43
    (child / "plain.txt").write_text(credential, encoding="utf-8")
    filtered = root / "Filtered"
    filtered.mkdir()
    (filtered / "tokens.txt").write_text("hidden fixture", encoding="utf-8")

    system = _system(tmp_path, repos, Clock(utcnow()))
    with _directory_redirect(child / "Redirected", outside), _tmp_link(child / "hard.txt", external):
        async with system.lifespan(), _socket_server(system, tmp_path, root) as (owner, _, _):
            await _connect(owner)
            route = _tree_path(await _create_folder(owner, "read-root"))
            listing_response = await owner.get(route + "/entries", params={"path": child.name})
            assert listing_response.status_code == 200, listing_response.text
            listing = listing_response.json()
            listed = {entry["name"] for entry in listing["entries"]}
            assert {"Entry.md", "document.pdf", "large.txt"}.issubset(listed)
            assert not {"Redirected", "hard.txt", "passwords.txt"} & listed
            assert listing["skipped"] >= 3
            _assert_redacted(listing_response, str(root), str(outside), "outside-fixture-marker", "filtered-name", credential)

            result = await owner.get(route + "/preview", params={"path": "Field notes/Entry.md"})
            assert result.status_code == 200, result.text
            assert result.headers["Cache-Control"] == "no-store"
            initial = result.json()
            assert initial["path"] == "Field notes/Entry.md"
            assert initial["text"] == actual.decode()
            assert initial["sha256"] == sha256(actual).hexdigest()
            assert initial["size_bytes"] == len(actual)
            assert initial["version"]
            _assert_redacted(result, str(root), str(outside), credential)
            empty = await _json_ok(owner.get(route + "/preview", params={"path": "Field notes/empty.md"}))
            assert empty["text"] == "" and empty["size_bytes"] == 0

            previous = text_file.stat()
            assert len(actual) == len(new)
            text_file.write_bytes(new)
            os.utime(text_file, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            changed = await _json_ok(owner.get(route + "/preview", params={"path": "Field notes/Entry.md"}))
            assert changed["text"] == new.decode()
            assert changed["sha256"] == sha256(new).hexdigest()
            assert changed["sha256"] != initial["sha256"]
            assert changed["version"] != initial["version"]

            moved = root / "Moved.md"
            text_file.rename(moved)
            await _denied(owner.get(route + "/preview", params={"path": "Field notes/Entry.md"}), "Changed")
            renamed = await _json_ok(owner.get(route + "/preview", params={"path": "Moved.md"}))
            assert renamed["sha256"] == changed["sha256"]
            moved.unlink()
            await _denied(owner.get(route + "/preview", params={"path": "Moved.md"}), "Changed")
            now = await _json_ok(owner.get(route + "/entries"))
            assert "Moved.md" not in {entry["name"] for entry in now["entries"]}
            filtered_list = await _json_ok(owner.get(route + "/entries", params={"path": "Filtered"}))
            assert filtered_list["entries"] == [] and filtered_list["skipped"] > 0

            for bad in ("../Outside files/restricted.txt", str(external), "Field notes\\Entry.md",
                        "Field notes/Redirected/restricted.txt", "Field notes/hard.txt", "Field notes/passwords.txt",
                        "Field notes/invalid.txt", "Field notes/large.txt", "Field notes/document.pdf", "Field notes/plain.txt"):
                await _denied(owner.get(route + "/preview", params={"path": bad}),
                              str(outside), "outside-fixture-marker", "filtered-name", credential)
            await _denied(owner.get(route + "/entries", params={"path": "Field notes/Redirected"}),
                          str(outside), "outside-fixture-marker")


async def test_local_tree_availability_tracks_connection_root_and_authority(repos, tmp_path):
    root, expires = tmp_path / "Root identity", tmp_path / "Expires"
    root.mkdir()
    expires.mkdir()
    (root / "before.txt").write_text("original-fixture", encoding="utf-8")
    (expires / "expiry.txt").write_text("expiring-fixture", encoding="utf-8")
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, clock)
    async with system.lifespan(), _socket_server(system, tmp_path, root, expires) as (owner, _, wire):
        empty = await _project(owner, "Ordinary project")
        empty_route = f"/projects/{empty}/local-folder"
        assert await _status(owner, empty_route, "unbound") == {"status": "unbound", "alias": None}
        await _denied(owner.get(empty_route + "/entries"))
        await _connect(owner)
        first, second = await _create_folder(owner, "root-status"), await _create_folder(owner, "expiry-status")
        route, second_route = _tree_path(first), _tree_path(second)
        await _status(owner, route, "available")

        wire.reject.add(PING)
        assert (await _status(owner, route, "disconnected"))["alias"] == root.name
        await _denied(owner.get(route + "/preview", params={"path": "before.txt"}), "original-fixture")
        wire.reject.remove(PING)
        await _connect(owner, explicit=True)

        moved = root.with_name("Earlier root")
        root.rename(moved)
        await _status(owner, route, "root_unavailable")
        await _denied(owner.get(route + "/entries"), "original-fixture", str(root))
        root.mkdir()
        (root / "replacement.txt").write_text("replacement-fixture", encoding="utf-8")
        await _status(owner, route, "root_changed")
        await _denied(owner.get(route + "/entries"), "replacement-fixture", str(root))
        await _denied(owner.get(route + "/preview", params={"path": "replacement.txt"}), "replacement-fixture")
        (root / "replacement.txt").unlink()
        root.rmdir()
        moved.rename(root)
        await _status(owner, route, "available")

        pid, bid = first["project"]["id"], first["binding"]["id"]
        assert (await _json_ok(owner.delete(f"/projects/{pid}/workspaces/{bid}")))["status"] == "revoked"
        await _status(owner, route, "revoked")
        await _denied(owner.get(route + "/entries"), "original-fixture")
        clock.advance(timedelta(days=8).total_seconds())
        await _status(owner, second_route, "expired")
        await _denied(owner.get(second_route + "/preview", params={"path": "expiry.txt"}), "expiring-fixture")
        assert (await owner.get(f"/projects/{second['project']['id']}")).status_code == 200
        assert (await _json_ok(owner.get("/projects")))["items"]


async def test_local_tree_flag_and_reveal_preserve_f1_and_keep_recent_owner_bound(repos, tmp_path, monkeypatch):
    from scripts.harness import personal_device_bridge

    folder = tmp_path / "Recent folder"
    folder.mkdir()
    (folder / "note.txt").write_text("reveal-fixture", encoding="utf-8")
    install = personal_device_bridge.install
    install_tree = personal_device_bridge.install_folder_tree
    enabled = False
    shown = []
    trees = []

    def capture_tree(*args, **kwargs):
        tree = install_tree(*args, **kwargs)
        trees.append(tree)
        return tree

    def install_fixture(*args, **kwargs):
        return install(*args, **kwargs, folder_tree=enabled, reveal=shown.append)

    monkeypatch.setattr(personal_device_bridge, "install", install_fixture)
    monkeypatch.setattr(personal_device_bridge, "install_folder_tree", capture_tree)
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan():
        with bound_socket() as listener:
            port = listener.getsockname()[1]
            async with serve(system, listener, tmp_path, Chooser(folder)) as (owner, _, _):
                flags = await _json_ok(owner.get("/dialogue/skills"))
                assert flags["local_folder_projects"] == 1 and "local_folder_tree" not in flags
                await _connect(owner)
                project = await _create_folder(owner, "still-f1")
                route = _tree_path(project)
                assert (await owner.get(route)).status_code == 404
                assert (await owner.post(route + "/reveal", json={})).status_code == 404
                assert (await owner.get(RECENT)).status_code == 404
                assert shown == []

        enabled = True
        with bound_socket(port) as listener:
            async with serve(system, listener, tmp_path, Chooser(folder)) as (owner, peer, _):
                await _connect(owner)
                assert (await _json_ok(owner.get("/dialogue/skills")))["local_folder_tree"] == 1
                assert (await _status(owner, route, "available"))["can_reveal"] is True
                listing = await _json_ok(owner.get(route + "/entries"))
                assert [item["name"] for item in listing["entries"]] == ["note.txt"]
                response = await owner.get(RECENT)
                assert response.status_code == 200, response.text
                recent, = response.json()["items"]
                assert recent["id"] == project["project"]["id"] and recent["name"] == project["project"]["name"]
                assert recent["alias"] == folder.name and datetime.fromisoformat(recent["opened_at"]).tzinfo
                _assert_redacted(response, str(folder), "reveal-fixture", "dara-device-")
                assert (await peer.get(RECENT)).status_code == 404

                legacy = await _project(owner, "Existing manual project")
                added = await _json_ok(owner.post(f"/projects/{legacy}/local-device/directory", json={"alias": "Extra"}))
                pending = added["binding"]
                legacy_binding = f"/projects/{legacy}/workspaces/{pending['id']}/confirm"
                confirmed = await _json_ok(owner.post(legacy_binding, json={"expected_generation": pending["generation"]}))
                assert confirmed["status"] == "active"
                assert await _status(owner, f"/projects/{legacy}/local-folder", "unbound") == {
                    "status": "unbound", "alias": None,
                }
                await _denied(owner.get(f"/projects/{legacy}/local-folder/entries"), "reveal-fixture")

                assert (await owner.post(route + "/reveal", json={"path": str(tmp_path)})).status_code == 400
                assert (await peer.post(route + "/reveal", json={})).status_code == 404
                assert shown == []
                assert await _json_ok(owner.post(route + "/reveal", json={})) == {"opened": True}
                assert shown == [folder]
                trees[-1].opener = None
                assert (await _status(owner, route, "available"))["can_reveal"] is False
                assert (await owner.post(route + "/reveal", json={})).status_code == 409
                assert [item["name"] for item in (await _json_ok(owner.get(route + "/entries")))["entries"]] == ["note.txt"]
                trees[-1].opener = shown.append
                pid, bid = project["project"]["id"], project["binding"]["id"]
                assert (await owner.delete(f"/projects/{pid}/workspaces/{bid}")).status_code == 200
                await _denied(owner.post(route + "/reveal", json={}), str(folder))
                assert shown == [folder]
                assert (await owner.delete(f"/projects/{pid}")).status_code == 200
                assert (await _json_ok(owner.get(RECENT)))["items"] == []


@pytest.mark.parametrize("interrupt", ["disconnect", "revoke", "root replacement"])
async def test_local_tree_discards_a_preview_if_authorization_changes_mid_read(repos, tmp_path, monkeypatch, interrupt):
    from scripts.harness import local_folder_tree

    folder = tmp_path / "In flight"
    folder.mkdir()
    private = "fixture-stale-body"
    (folder / "live.txt").write_text(private, encoding="utf-8")
    system = _system(tmp_path, repos, Clock(utcnow()))
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    read_preview = local_folder_tree.read_preview

    def delayed_read(*args, **kwargs):
        result = read_preview(*args, **kwargs)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(8), "the isolated read did not receive release"
        return result

    monkeypatch.setattr(local_folder_tree, "read_preview", delayed_read)
    async with system.lifespan(), _socket_server(system, tmp_path, folder) as (owner, _, _):
        await _connect(owner)
        project = await _create_folder(owner, "authorize-read")
        route = _tree_path(project)
        reading = asyncio.create_task(owner.get(route + "/preview", params={"path": "live.txt"}))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            if interrupt == "disconnect":
                assert (await _json_ok(owner.delete(SESSION)))["status"] == "disconnected"
            elif interrupt == "revoke":
                pid, bid = project["project"]["id"], project["binding"]["id"]
                assert (await _json_ok(owner.delete(f"/projects/{pid}/workspaces/{bid}")))["status"] == "revoked"
            else:
                folder.rename(folder.with_name("Former root"))
                folder.mkdir()
                (folder / "live.txt").write_text("different-directory", encoding="utf-8")
        finally:
            release.set()
        await _denied(reading, private, str(folder), statuses=(404, 409))
        expected = {"disconnect": "disconnected", "revoke": "revoked", "root replacement": "root_changed"}
        await _status(owner, route, expected[interrupt])


async def test_local_tree_reports_a_bounded_nonempty_scan_as_limited(repos, tmp_path, monkeypatch):
    from harness import device_workspace

    root = tmp_path / "Bounded folder"
    root.mkdir()
    for index in range(9):
        (root / f"attachment-{index:02d}.xlsx").write_bytes(b"not read at listing")
    monkeypatch.setattr(device_workspace, "MAX_DIRECTORY_ENTRIES", 3)
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan(), _socket_server(system, tmp_path, root) as (owner, _, _):
        await _connect(owner)
        route = _tree_path(await _create_folder(owner, "list-budget"))
        response = await owner.get(route + "/entries")
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["limited"] is True
        assert len(payload["entries"]) == 3
        assert all(entry["kind"] == "file" and not entry["previewable"] for entry in payload["entries"])
        assert payload["next_cursor"] is None
        _assert_redacted(response, str(root), "not read at listing")


@asynccontextmanager
async def _socket_server(system, tmp_path, *choices):
    with bound_socket() as listener:
        async with serve(system, listener, tmp_path, Chooser(*choices)) as clients:
            yield clients
