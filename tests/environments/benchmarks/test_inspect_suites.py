"""Input inventory must not report model or scoring success."""
import hashlib
import json

import pytest

from environments.benchmarks.harness_product import extended_m1, inspect_suites


@pytest.mark.asyncio
async def test_metadata_only_and_missing_suite_are_distinct(tmp_path):
    root = tmp_path / "bank"
    gaia = root / "official/gaia"
    gaia.mkdir(parents=True)
    (gaia / "metadata.json").write_text(json.dumps({"siblings": [{"rfilename": "2023/test/test.png"}], "gated": True}))
    out = tmp_path / "results"
    result = await inspect_suites.inspect_all(root, out, ("miulife", "gaia"))
    assert result["official_score"] is None and result["model_calls"] == 0
    assert result["datasets"]["miulife"]["state"] == "blocked"
    summary = result["datasets"]["gaia"]["summary"]
    assert summary["tasks"] == summary["runner_candidates"] == 0
    assert summary["hub_manifest_files"] == 1
    assert result["datasets"]["gaia"]["inputs"] == "missing"
    assert result["datasets"]["gaia"]["assessment_without_optional_runtime"] == "pending"
    with pytest.raises(FileExistsError):
        await inspect_suites.inspect_all(root, out, ("gaia",))
    with pytest.raises(ValueError):
        await inspect_suites.inspect_all(root, root / "output", ("gaia",))
    with pytest.raises(ValueError):
        await inspect_suites.inspect_all(root, tmp_path / "unknown", ("../unknown",))


def test_question_images_require_both_manifest_and_verified_content(tmp_path, monkeypatch):
    name = "question_screenshots/cafe.png"
    images = [{"image": name}, {"image": None}]
    check = extended_m1._question_images
    path = tmp_path / name
    path.parent.mkdir()
    path.write_bytes(b"image")
    assert check(tmp_path, images)["verified"] == 0
    manifest = tmp_path / "checksums.sha256"
    manifest.write_text(hashlib.sha256(b"image").hexdigest() + "  " + name, encoding="utf8")
    monkeypatch.setattr(extended_m1, "_LME_CHECKSUMS", hashlib.sha256(manifest.read_bytes()).hexdigest())
    assert check(tmp_path, images)["verified"] == 1
    path.write_bytes(b"truncated image")
    with pytest.raises(ValueError, match="SHA256"):
        check(tmp_path, images)
