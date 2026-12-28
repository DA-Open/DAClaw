"""Restore a verified, pinned Gaia2 public filesystem without credentials.

Obtain --manifest as JSON using DATASET_API. Use separate directories for an
existing cache (--source), restored files (--output), and resumable downloads
(--staging). --report is a path for local verification, not agent input.
This only verifies the published files. Keep scenario-specific checks for
unpublished or missing cloud-drive references.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha1, sha256
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import time
from urllib.parse import quote

REVISION = "132e26376f5e963bb59f64bcccdd02188cb08dee"
DATASET_API = ("https://huggingface.co/api/datasets/meta-agents-research-environments/"
               f"gaia2_filesystem/revision/{REVISION}?blobs=true")
_INVENTORY_SHA = "bdba128aaabaa78f014b7d4a7196a1c4a2aaf87f5eac480450fd13e726e75903"
_ORIGIN = "https://huggingface.co/datasets/meta-agents-research-environments/gaia2_filesystem/resolve/"


def manifest_rows(path):
    manifest = json.loads(path.read_bytes())
    if manifest["sha"] != REVISION:
        raise ValueError("unexpected Gaia2 filesystem revision")
    rows = [row for row in manifest["siblings"] if row["rfilename"].startswith("demo_filesystem/")]
    # Download counts, card metadata and JSON formatting can change at a
    # fixed revision. Bind the complete set of names, sizes and content IDs.
    identities = sorted((row["rfilename"], row["size"], row.get("lfs", {}).get("sha256"), row["blobId"])
                        for row in rows)
    encoded = json.dumps(identities, separators=(",", ":")).encode()
    if sha256(encoded).hexdigest() != _INVENTORY_SHA:
        raise ValueError("unexpected Gaia2 filesystem inventory")
    return rows


def verified(path, row):
    if not path.is_file() or path.stat().st_size != row["size"]:
        return False
    with path.open("rb") as stream:
        if row.get("lfs"):
            actual = file_digest(stream, "sha256").hexdigest()
            return actual == row["lfs"]["sha256"]
        git_digest = sha1(f"blob {row['size']}\0".encode())
        for block in iter(lambda: stream.read(128 * 1024), b""):
            git_digest.update(block)
        return git_digest.hexdigest() == row["blobId"]


def _within(root, name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
        raise ValueError("invalid Gaia2 asset manifest path")
    target = root.joinpath(*path.parts)
    if target.resolve() != target:
        raise ValueError("Gaia2 assets cannot traverse links")
    return target


def _fetch(curl, row, stage, seconds, resume, query):
    url = f"{_ORIGIN}{REVISION}/{quote(row['rfilename'], safe='/')}{query}"
    argv = [curl, "-q", "-fLsS", "--proto", "=https", "--proto-redir", "=https",
            "--http1.1", "--ipv4", "--connect-timeout", "5",
            "--max-time", str(seconds), "--output", str(stage),
            "--write-out", "%{http_code} %{size_download}", "--", url]
    if resume:
        argv[2:2] = ["--continue-at", "-"]
    # Curl does not consult netrc by default. Disable proxy/config inheritance.
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "TEMP", "TMP") if key in os.environ}
    try:
        response = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  timeout=seconds + 2)
    except subprocess.TimeoutExpired:
        return {"curl": "timeout", "http": 0, "wire_bytes": 0, "resume": resume}
    fields = response.stdout.strip().split()
    code, received = map(int, fields) if len(fields) == 2 and all(field.isdecimal() for field in fields) else (0, 0)
    return {"curl": response.returncode, "http": code, "wire_bytes": received, "resume": resume}


def restore(manifest, source, output, staging, *, seconds=240, curl=None):
    """Keep verified assets only under output. Staging can be reused across calls."""
    source, output, staging = (Path(root).resolve() for root in (source, output, staging))
    if (source == output or staging.is_relative_to(output) or output.is_relative_to(staging)):
        raise ValueError("use separate source, asset, and staging locations")
    curl = curl or shutil.which("curl")
    if curl is None:
        raise ValueError("curl is required to restore public Gaia2 files")
    deadline = time.monotonic() + seconds
    rows = manifest_rows(Path(manifest))
    entries = []
    for row in rows:
        name = row["rfilename"]
        target = _within(output, name)
        original = _within(source, name)
        if verified(target, row):
            entries.append({"path": name, "status": "already_verified"})
        elif verified(original, row):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            entries.append({"path": name, "status": "reused"})
    present = {entry["path"] for entry in entries}

    def stage_path(name):
        return _within(staging, name + ".partial")

    def initial_partial(row):
        name = row["rfilename"]
        sizes = [path.stat().st_size for path in (stage_path(name), _within(source, name + ".partial"))
                 if path.is_file() and path.stat().st_size <= row["size"]]
        return max(sizes, default=0)

    pending = [row for row in rows if row["rfilename"] not in present]
    # On Windows resolving a missing path while another worker creates
    # its parents can look like a link traversal. Stabilize the directory
    # tree first, then keep the worker's checks on the actual file paths.
    for row in pending:
        name = row["rfilename"]
        stage_path(name).parent.mkdir(parents=True, exist_ok=True)
        _within(output, name).parent.mkdir(parents=True, exist_ok=True)
    pending.sort(key=lambda row: row["size"] - initial_partial(row))

    def fetch(row):
        name = row["rfilename"]
        stage = stage_path(name)
        target = _within(output, name)
        old_partial = _within(source, name + ".partial")
        if old_partial.is_file() and old_partial.stat().st_size == initial_partial(row) and not stage.exists():
            shutil.copyfile(old_partial, stage)
        attempts = []
        for attempt in range(2):
            if verified(stage, row):
                break
            remaining = int(deadline - time.monotonic())
            if remaining < 4:
                break
            partial = stage.is_file() and 0 < stage.stat().st_size < row["size"]
            resume = partial and (not attempts or (
                attempts[-1]["http"] in (0, 200, 206) and attempts[-1]["curl"] not in (33, 36)
            ))
            query = "" if attempt == 0 else "?download=true"
            attempts.append(_fetch(curl, row, stage, min(remaining - 2, 18), resume, query))
        if verified(stage, row):
            temporary = target.with_suffix(target.suffix + ".gaia2-install")
            shutil.copyfile(stage, temporary)
            temporary.replace(target)
            return {"path": name, "status": "downloaded", "attempts": attempts}
        return {"path": name, "status": "unverified", "attempts": attempts,
                "staged_bytes": stage.stat().st_size if stage.is_file() else 0}

    with ThreadPoolExecutor(max_workers=3) as workers:
        entries.extend(workers.map(fetch, pending))
    return {"revision": REVISION, "expected": len(rows), "statuses": dict(Counter(e["status"] for e in entries)),
            "verified_bytes": sum(row["size"] for row in rows if verified(_within(output, row["rfilename"]), row)),
            "transfers": entries}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "source", "output", "staging", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=240)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    report = restore(args.manifest, args.source, args.output, args.staging, seconds=args.seconds)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "transfers"}))


if __name__ == "__main__":
    main()
