"""Synthetic, offline input discovery. No solver or evaluator is run."""
from hashlib import sha256
import json
import sqlite3
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import batch_data as bd


def pointer(payload):
    return (b"version https://git-lfs.github.com/spec/v1\n"
            + f"oid sha256:{sha256(payload).hexdigest()}\nsize {len(payload)}\n".encode())


def test_local_lfs_sources_must_match_before_selection(tmp_path, monkeypatch):
    target = tmp_path / "lfs/query_town/nested/db.sqlite"
    target.parent.mkdir(parents=True)
    db = sqlite3.connect(target)
    try:
        db.execute("CREATE TABLE places(id INTEGER)")
    finally:
        db.close()
    payload = target.read_bytes()
    source = tmp_path / "source.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr("repo/docs/data/queries.json", json.dumps([{"dataset": "town", "queryId": "query1"}]))
        archive.writestr("repo/query_town/db_config.yaml",
                         "db_clients:\n  town:\n    db_type: sqlite\n    db_path: nested/db.sqlite\n")
        archive.writestr("repo/query_town/nested/db.sqlite", pointer(payload))
        archive.writestr("repo/query_town/query1/query.json", '"Count places"')
        for name in ("validate.py", "ground_truth.csv"):
            archive.writestr("repo/query_town/query1/" + name, "fixture")
    suite = "dataagentbench"
    monkeypatch.setitem(bd._PINS[suite], "source.zip", sha256(source.read_bytes()).hexdigest())
    ready = bd.discover(suite, tmp_path)
    assert ready.ids == ("query_town/query1",)
    assert ready.pins["lfs/query_town/nested/db.sqlite"] == sha256(payload).hexdigest()
    target.rename(target.parent.parent / target.name)
    assert not bd.discover(suite, tmp_path).ids
    target.write_bytes(payload[:-1] + bytes([payload[-1] ^ 1]))
    damaged = bd.discover(suite, tmp_path)
    assert damaged.total == 1 and not damaged.ids


def test_nested_basename_and_duplicate_rejection(tmp_path):
    root = tmp_path.resolve()
    base = root / "hf/datasets/town"
    row = {"domain": "town", "data_sources": ["places.csv"]}
    nested = base / "sub/places.csv"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"id\n1\n")
    assert bd._agentic_inputs(root, row, [], {}) == ("hf/datasets/town/sub/places.csv",)
    other = base / "second/places.csv"
    other.parent.mkdir()
    other.write_bytes(nested.read_bytes())
    with pytest.raises(ValueError, match="ambiguous"):
        bd._agentic_inputs(root, row, [], {})
    row["data_sources"] = ["town/sub/places.csv"]
    assert bd._agentic_inputs(root, row, [], {}) == ("hf/datasets/town/sub/places.csv",)


def test_agentic_rejects_over_limit_and_unresolved_lfs(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    path = root / "hf/datasets/town/places.csv"
    path.parent.mkdir(parents=True)
    row = {"domain": "town", "data_sources": [path.name]}
    monkeypatch.setattr(bd, "MAX_INPUT", 256)
    path.write_bytes(b"x" * 257)
    with pytest.raises(ValueError):
        bd._agentic_inputs(root, row, [], {})
    for newline in (b"\n", b"\r\n"):
        path.write_bytes(pointer(b"id\n1\n").replace(b"\n", newline))
        with pytest.raises(ValueError, match="Git LFS"):
            bd._agentic_inputs(root, row, [], {})
    path.write_bytes(b"version https://git-lfs.github.com/spec/v1\nordinary row\n")
    assert bd._agentic_inputs(root, row, [], {}) == ("hf/datasets/town/places.csv",)
