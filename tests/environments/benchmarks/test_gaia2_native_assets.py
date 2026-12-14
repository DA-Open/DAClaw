"""Checks for authenticated-by-hash public Gaia2 asset restoration."""

from hashlib import sha1, sha256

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
