"""Checks for authenticated-by-hash public Gaia2 asset restoration."""

from hashlib import sha1, sha256
import json

import pytest

from environments.benchmarks.harness_product import gaia2_native_assets as assets


def _row(name, payload):
    return {"rfilename": f"demo_filesystem/{name}", "size": len(payload),
            "lfs": {"sha256": sha256(payload).hexdigest()}}


def test_git_blob_bytes_are_checked(tmp_path):
    location = tmp_path / "asset"
    payload = b"example"
    location.write_bytes(payload)
    header = f"blob {len(payload)}\0".encode()
    row = {"size": len(payload), "blobId": sha1(header + payload).hexdigest()}
    assert assets.verified(location, row)
    location.write_bytes(b"example"[:5] + b"..")
    assert not assets.verified(location, row)


def test_restores_existing_data_and_resumes_only_with_verified_output(tmp_path, monkeypatch):
    manifest = tmp_path / "manifest"
    source = tmp_path / "source"
    output = tmp_path / "verified"
    staging = tmp_path / "staging"
    rows = [_row("reused.txt", b"cached"), _row("resume.txt", b"partial-complete"), _row("invalid.txt", b"good")]
    monkeypatch.setattr(assets, "manifest_rows", lambda _: rows)
    (source / "demo_filesystem").mkdir(parents=True)
    (source / "demo_filesystem/reused.txt").write_bytes(b"cached")
    (source / "demo_filesystem/resume.txt.partial").write_bytes(b"partial")
    calls = []

    def fetch(curl, row, stage, seconds, resume, query):
        calls.append((row["rfilename"], resume))
        if row["rfilename"].endswith("/resume.txt"):
            assert stage.read_bytes() == b"partial"
            stage.write_bytes(stage.read_bytes() + b"-complete")
            return {"curl": 0, "http": 206, "wire_bytes": 9, "resume": True}
        stage.write_bytes(b"fake")
        return {"curl": 0, "http": 200, "wire_bytes": 4, "resume": False}

    monkeypatch.setattr(assets, "_fetch", fetch)
    report = assets.restore(manifest, source, output, staging, curl="mock")
    assert report["statuses"] == {"reused": 1, "downloaded": 1, "unverified": 1}
    assert (output / "demo_filesystem/reused.txt").read_bytes() == b"cached"
    assert (output / "demo_filesystem/resume.txt").read_bytes() == b"partial-complete"
    assert not (output / "demo_filesystem/invalid.txt").exists()
    assert calls.count(("demo_filesystem/invalid.txt", False)) == 2
    assert ("demo_filesystem/resume.txt", True) in calls
    assert (source / "demo_filesystem/resume.txt.partial").read_bytes() == b"partial"


def test_manifest_path_cannot_escape_workspace(tmp_path):
    with pytest.raises(ValueError, match="manifest path"):
        assets._within(tmp_path, "demo_filesystem/../../outside")


def test_rejected_range_retries_from_first_byte(tmp_path, monkeypatch):
    row = _row("file", b"complete")
    monkeypatch.setattr(assets, "manifest_rows", lambda _: [row])
    source, output, staging = (tmp_path / name for name in ("source", "output", "staging"))
    partial = staging / "demo_filesystem/file.partial"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"com")

    def fetch(curl, row, stage, seconds, resume, query):
        if not query:
            assert resume
            return {"curl": 33, "http": 200, "wire_bytes": 0, "resume": resume}
        assert not resume
        stage.write_bytes(b"complete")
        return {"curl": 0, "http": 200, "wire_bytes": 8, "resume": resume}

    monkeypatch.setattr(assets, "_fetch", fetch)
    result = assets.restore(tmp_path / "manifest", source, output, staging, curl="mock")
    assert result["statuses"] == {"downloaded": 1}


def test_workers_never_race_to_create_shared_parent_paths(tmp_path, monkeypatch):
    rows = [_row(f"demo_filesystem/shared/{name}.txt", b"ok") for name in ("a", "b")]
    monkeypatch.setattr(assets, "manifest_rows", lambda _: rows)
    source, output, stage = (tmp_path / name for name in ("input", "output", "staging"))

    def fetch(curl, row, partial, seconds, resume, query):
        assert all((root / entry["rfilename"]).parent.is_dir()
                   for root in (stage, output) for entry in rows)
        partial.write_bytes(b"ok")
        return {"http": 200, "curl": 0}

    monkeypatch.setattr(assets, "_fetch", fetch)
    report = assets.restore(tmp_path / "manifest", source, output, stage, curl="unused")
    assert report["statuses"] == {"downloaded": 2}


def test_inventory_binds_every_file_and_ignores_unrelated_metadata(tmp_path, monkeypatch):
    path = tmp_path / "response.json"
    rows = [
        {"rfilename": "demo_filesystem/b", "size": 2, "blobId": "bb"},
        {"rfilename": "demo_filesystem/a", "size": 1, "blobId": "aa", "lfs": {"sha256": "ff"}},
    ]
    manifest = {"sha": assets.REVISION, "downloads": 0, "siblings": rows}
    identities = b'[["demo_filesystem/a",1,"ff","aa"],["demo_filesystem/b",2,null,"bb"]]'
    monkeypatch.setattr(assets, "_INVENTORY_SHA", sha256(identities).hexdigest())
    path.write_text(json.dumps(manifest), encoding="utf8")
    assert assets.manifest_rows(path) == rows
    rows.reverse()
    path.write_text(json.dumps(dict(manifest, downloads=7), indent=2), encoding="utf8")
    assert assets.manifest_rows(path) == rows
    for changed in (rows[1:], rows + [rows[1]], [dict(rows[0], size=9), rows[1]],
                    [dict(rows[0], lfs={"sha256": "00"}), rows[1]],
                    [rows[0], dict(rows[1], rfilename="demo_filesystem/x")],
                    [rows[0], dict(rows[1], blobId="cc")]):
        path.write_text(json.dumps(dict(manifest, siblings=changed)), encoding="utf8")
        with pytest.raises(ValueError, match="inventory"):
            assets.manifest_rows(path)
    path.write_text(json.dumps(dict(manifest, sha="different")), encoding="utf8")
    with pytest.raises(ValueError, match="revision"):
        assets.manifest_rows(path)
