"""Fixed-source dataset transfer with no network or access to personal files."""
import asyncio
from dataclasses import replace
from hashlib import sha256
import os
import subprocess

import httpx
import pytest

from scripts.harness import evaluation_downloads as downloads


PAYLOAD = b"opaque test archive; must never be unpacked by download"
ASSET = downloads.Asset("a/source.zip", "https://datasets.example/snapshot", len(PAYLOAD), sha256(PAYLOAD).hexdigest())


@pytest.fixture
def output_dir(tmp_path):
    directory = tmp_path / "downloads"
    directory.mkdir()
    return directory


def mock_download(monkeypatch, handler, *, asset=ASSET):
    monkeypatch.setattr(downloads, "_PACKAGES", {"fixture": downloads.Package(
        "datasets.example", (asset,), {"a/metadata.json": b"{}"},
    )})
    monkeypatch.setattr(downloads, "_transport", lambda: httpx.MockTransport(handler))


def test_download_keeps_existing_data_and_publishes_only_verified_files(output_dir, monkeypatch):
    marker = output_dir / "source.zip"
    marker.write_bytes(b"existing")

    def serve(request):
        assert str(request.url) == ASSET.url
        assert request.headers.get("Authorization") is None and request.headers.get("Cookie") is None
        return httpx.Response(200, content=PAYLOAD)

    mock_download(monkeypatch, serve)
    assert downloads.packages() == {"fixture": {"bytes": len(PAYLOAD), "host": "datasets.example"}}
    folder = downloads.download("fixture", output_dir)
    assert folder.parent == output_dir and marker.read_bytes() == b"existing"
    assert (folder / ASSET.name).read_bytes() == PAYLOAD
    assert (folder / "a/metadata.json").read_bytes() == b"{}"
    assert downloads.download("fixture", output_dir) != folder


@pytest.mark.parametrize("reply", [
    lambda: httpx.Response(302, headers={"location": "https://other.example/steal"}),
    lambda: httpx.Response(200, content=b"x" * len(PAYLOAD)),
    lambda: httpx.Response(200, content=PAYLOAD + b"!"),
    lambda: httpx.Response(200, content=PAYLOAD[:-1]),
])
def test_redirect_or_bad_bytes_remove_the_partial_run(output_dir, monkeypatch, reply):
    seen = []

    def serve(request):
        seen.append(str(request.url))
        return reply()

    mock_download(monkeypatch, serve)
    with pytest.raises(ValueError):
        downloads.download("fixture", output_dir)
    assert seen == [ASSET.url]
    assert list(output_dir.iterdir()) == []


def test_no_network_for_unknown_suite_invalid_source_or_traversal(output_dir, monkeypatch):
    def refuse(_):
        pytest.fail("unexpected network request")

    wrong_host = downloads.Asset(ASSET.name, "https://other.example/snapshot", ASSET.size, ASSET.sha256)
    mock_download(monkeypatch, refuse, asset=wrong_host)
    with pytest.raises(ValueError):
        downloads.download("fixture", output_dir)
    with pytest.raises(ValueError):
        downloads.download("https://other.example/snapshot", output_dir)
    traversal = replace(ASSET, name="../source.zip")
    mock_download(monkeypatch, refuse, asset=traversal)
    with pytest.raises(ValueError):
        downloads.download("fixture", output_dir)
    assert list(output_dir.iterdir()) == []


def test_selected_directory_symlink_is_rejected(output_dir, monkeypatch):
    def refuse(_):
        pytest.fail("unexpected network request")

    real = output_dir / "real"
    real.mkdir()
    link = output_dir / "link"
    if os.name == "nt":
        # A directory junction also exercises the Windows reparse-point guard.
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(real)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(real, target_is_directory=True)
    mock_download(monkeypatch, refuse)
    with pytest.raises(ValueError):
        downloads.download("fixture", link)
    assert list(real.iterdir()) == []


@pytest.mark.parametrize("different_path", [False, True])
def test_only_exact_registered_huggingface_cdn_object_can_redirect(output_dir, monkeypatch, different_path):
    cdn = "https://us.aws.cdn.hf.co/xet-bridge-us/revision/object"
    location = (cdn + "-other" if different_path else cdn) + "?Signature=synthetic"
    requests = []

    def serve(request):
        requests.append(str(request.url))
        assert request.headers.get("Cookie") is None
        assert request.headers.get("Authorization") is None
        if str(request.url) == ASSET.url:
            return httpx.Response(302, headers={"Location": location, "Set-Cookie": "session=synthetic"})
        assert str(request.url) == location
        return httpx.Response(200, content=PAYLOAD)

    mock_download(monkeypatch, serve, asset=replace(ASSET, redirect=cdn))
    if different_path:
        with pytest.raises(ValueError):
            downloads.download("fixture", output_dir)
        assert requests == [ASSET.url]
        assert list(output_dir.iterdir()) == []
    else:
        folder = downloads.download("fixture", output_dir)
        assert (folder / ASSET.name).read_bytes() == PAYLOAD
        assert requests == [ASSET.url, location]


def test_whole_transfer_deadline_cleans_its_attempt(output_dir, monkeypatch):
    async def stall(_):
        await asyncio.sleep(10)
        pytest.fail("deadline did not abort the attempt")

    mock_download(monkeypatch, stall)
    monkeypatch.setattr(downloads, "_TOTAL_SECONDS", 0.05)
    with pytest.raises(ValueError):
        downloads.download("fixture", output_dir)
    assert list(output_dir.iterdir()) == []


def test_public_registry_contains_24_canonical_links_and_only_checked_packages():
    assert len(downloads.HOME) == 24
    assert all(url.startswith("https://") for url in downloads.HOME.values())
    assert {"dsbench", "dabstep", "bird-interact", "tau2", "pare"} <= downloads.packages().keys()
    assert downloads.packages().keys() <= downloads.HOME.keys()
    for package in downloads._PACKAGES.values():
        downloads._validate(package)
