"""scripts/harness/export_trajectories.py: a finished run becomes a self-contained trajectory."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "export_trajectories", Path(__file__).resolve().parents[3] / "scripts/harness/export_trajectories.py")
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)

KEY_ENV = "EXPORT_TEST_MODEL_KEY"
KEY = "test-key-0123456789abcdef"


def blob(run_dir, content: bytes) -> str:
    digest = hashlib.sha256(content).hexdigest()
    path = run_dir / "artifacts" / "s1" / digest[:2] / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return f"sha256:{digest}"


def build_run(root, name) -> Path:
    run_dir = root / name
    (run_dir / "rounds" / "1").mkdir(parents=True)
    input_hash = blob(run_dir, json.dumps({"goal": f"read {run_dir}/dataset", "key": KEY}).encode())
    args_hash = blob(run_dir, b'{"ref": "memory:mem_1@1"}')
    # The file stored under the hash of b"original" was replaced by other bytes.
    digest = hashlib.sha256(b"original").hexdigest()
    corrupt_path = run_dir / "artifacts" / "s1" / digest[:2] / digest
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"changed after it was stored")
    (run_dir / "rounds" / "1" / "artifacts.json").write_text(json.dumps({
        "art_in": {"name": None, "media_type": "application/json", "content_hash": input_hash},
        "art_args": {"name": None, "media_type": "application/json", "content_hash": args_hash},
        "art_bad": {"name": None, "media_type": "text/plain", "content_hash": "sha256:" + digest}}),
        encoding="utf-8")
    (run_dir / "trajectory.jsonl").write_text("".join(json.dumps(line) + "\n" for line in [
        {"type": "model_call", "round": "1", "call_id": "t.step-1", "input_ref": "art_in",
         "output_ref": "art_gone"},
        {"type": "tool_call", "round": "2", "tool": "memory.read", "args_ref": "art_args",
         "result_ref": "art_bad"},
    ]), encoding="utf-8")
    (run_dir / "summary.md").write_text("# M1\n\n- result: FAIL (known issue: x)\n", encoding="utf-8")
    return run_dir


def test_refs_are_inlined_and_gaps_are_reported(tmp_path, monkeypatch):
    run_dir = build_run(tmp_path / "runs", "M1")
    monkeypatch.setenv("DARAOS_HARNESS_MODEL_API_KEY_ENV", KEY_ENV)
    monkeypatch.setenv(KEY_ENV, KEY)
    out = tmp_path / "export"

    assert exporter.main([str(tmp_path / "runs"), "--out", str(out)]) == 1

    lines = [json.loads(line) for line in (out / "M1" / "trajectory.jsonl").read_text(
        encoding="utf-8").splitlines()]
    model_call, tool_call = lines
    assert "input_ref" not in model_call and "output_ref" not in model_call
    assert model_call["input"]["content"] == {"goal": "read <run>/dataset", "key": "<redacted>"}
    assert model_call["output"] == {"ref": "art_gone", "missing": True}
    assert tool_call["args"]["content"] == {"ref": "memory:mem_1@1"}
    assert tool_call["result"]["corrupt"] is True and "content" not in tool_call["result"]

    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["complete"] is False
    # One redaction (the key); the run path is replaced too but is not counted as a secret.
    assert index["cases"] == [{"run": "M1", "result": "FAIL", "rounds": ["1", "2"], "redactions": 1,
                               "events": 2, "resolved": 2, "missing": 1, "corrupt": 1,
                               "trajectory": "M1/trajectory.jsonl"}]
    assert KEY not in (out / "M1" / "trajectory.jsonl").read_text(encoding="utf-8")


def test_complete_run_exports_without_the_key_variable(tmp_path, monkeypatch):
    build_run(tmp_path / "runs", "M1")
    for name in ("DARAOS_HARNESS_MODEL_API_KEY_ENV", "DARAOS_HARNESS_MODEL_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    run_dir = tmp_path / "runs" / "M1"
    # Remove the two references that cannot be resolved so the run is complete.
    trajectory = [json.loads(line) for line in (run_dir / "trajectory.jsonl").read_text().splitlines()]
    trajectory[0].pop("output_ref")
    trajectory[1].pop("result_ref")
    (run_dir / "trajectory.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in trajectory), encoding="utf-8")
    out = tmp_path / "export"

    assert exporter.main([str(run_dir), "--out", str(out)]) == 0

    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["complete"] is True and index["cases"][0]["missing"] == 0
    assert index["cases"][0]["redactions"] == 0


def test_key_shaped_strings_are_redacted_without_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("DARAOS_HARNESS_MODEL_API_KEY_ENV", raising=False)
    run_dir = tmp_path / "runs" / "M1"
    (run_dir / "rounds" / "1").mkdir(parents=True)
    leaked = "sk-" + "a" * 24
    digest = blob(run_dir, json.dumps({"note": f"use {leaked}"}).encode())
    (run_dir / "rounds" / "1" / "artifacts.json").write_text(json.dumps({
        "art_in": {"name": None, "media_type": "application/json", "content_hash": digest}}),
        encoding="utf-8")
    (run_dir / "trajectory.jsonl").write_text(json.dumps({"input_ref": "art_in"}) + "\n", encoding="utf-8")

    assert exporter.main([str(run_dir), "--out", str(tmp_path / "export")]) == 0

    assert leaked not in (tmp_path / "export" / "M1" / "trajectory.jsonl").read_text(encoding="utf-8")


def test_batch_keeps_both_trajectories_for_the_same_scenario(tmp_path):
    first, second = tmp_path / "first" / "runs", tmp_path / "second" / "runs"
    for root, result, call in [(first, "FAIL", "first-call"), (second, "PASS", "second-call")]:
        case = root / "D2"
        case.mkdir(parents=True)
        (case / "summary.md").write_text(f"# D2\n\n- result: {result}\n", encoding="utf-8")
        (case / "trajectory.jsonl").write_text(
            json.dumps({"type": "model_call", "call_id": call, "round": "main"}) + "\n",
            encoding="utf-8")
    out = tmp_path / "export"

    assert exporter.main([str(first), str(second), "--out", str(out)]) == 0

    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["complete"] is True
    assert [(case["run"], case["result"]) for case in index["cases"]] == [("D2", "FAIL"), ("D2", "PASS")]
    assert len(list(out.rglob("trajectory.jsonl"))) == 2
    assert [json.loads((out / case["trajectory"]).read_text(encoding="utf-8"))["call_id"]
            for case in index["cases"]] == ["first-call", "second-call"]


def test_no_run_is_an_error(tmp_path):
    with pytest.raises(SystemExit) as raised:
        exporter.main([str(tmp_path), "--out", str(tmp_path / "export")])
    assert raised.value.code == 2
