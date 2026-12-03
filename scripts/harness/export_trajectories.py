"""Export self-contained trajectories from finished p2_demo.py runs.

``p2_demo.py`` records each model call and tool call with artifact references only,
because the model inputs and outputs are large. The reference-to-content mapping
lives in the run's repositories, which end with the run, so the demo writes an
``artifacts.json`` index per round. This script reads a run directory (one case,
or a folder of cases) and writes, for each case, a ``trajectory.jsonl`` in which
every reference that can be resolved is inlined:

    {"type": "model_call", ..., "round": "1",
     "input": {"ref": "art_...", "name": ..., "media_type": ..., "content": {...}},
     "output": {...}}

    python scripts/harness/export_trajectories.py RUN_DIR [RUN_DIR ...] --out EXPORT_DIR

Content is parsed as JSON when the media type says so, and kept as text otherwise.
Each file is checked against its recorded SHA-256. A reference is ``missing``
when no index entry or no file is found, and ``corrupt`` when the hash differs;
both are listed in ``index.json`` and make the script exit 1, so an incomplete
export is not mistaken for a complete one. Runs made before the index existed
export with every reference missing.

Before anything is written, the values of the model key (the variable named by
``DARAOS_HARNESS_MODEL_API_KEY_ENV``) and of ``DARAOS_HARNESS_MODEL_BASE_URL`` are
replaced by ``<redacted>`` wherever they occur, as are strings shaped like
``sk-...`` keys, and the run directory's absolute path is replaced by ``<run>``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

REFS = {"input": "input_ref", "output": "output_ref", "args": "args_ref", "result": "result_ref"}
REDACTED = "<redacted>"
RUN_PLACEHOLDER = "<run>"
KEY_SHAPED = re.compile(r"sk-[A-Za-z0-9_-]{16,}")
RESULT_LINE = re.compile(r"^- result: (PASS|FAIL)", re.M)


def secrets():
    """Values that must not reach the export, taken from the environment only."""
    values = []
    for name in ("DARAOS_HARNESS_MODEL_API_KEY_ENV", "DARAOS_HARNESS_MODEL_BASE_URL"):
        value = os.environ.get(name)
        if name.endswith("_ENV") and value:
            value = os.environ.get(value)
        if value:
            values.append(value)
    return values


class Redactor:
    def __init__(self, run_dir, secret_values):
        self.run_dir = str(run_dir)
        self.secret_values = secret_values
        self.count = 0

    def text(self, value):
        for secret in self.secret_values:
            if secret in value:
                self.count += value.count(secret)
                value = value.replace(secret, REDACTED)
        value, hits = KEY_SHAPED.subn(REDACTED, value)
        self.count += hits
        if self.run_dir in value:
            value = value.replace(self.run_dir, RUN_PLACEHOLDER)
        return value

    def walk(self, node):
        if isinstance(node, str):
            return self.text(node)
        if isinstance(node, list):
            return [self.walk(item) for item in node]
        if isinstance(node, dict):
            return {key: self.walk(item) for key, item in node.items()}
        return node


def load_index(run_dir):
    index = {}
    for path in sorted(run_dir.glob("rounds/*/artifacts.json")):
        index.update(json.loads(path.read_text(encoding="utf-8")))
    return index


def resolve(run_dir, index, ref):
    """The inline form of one reference, or a short record saying why it is not there."""
    entry = index.get(ref)
    if entry is None:
        return {"ref": ref, "missing": True}
    digest = entry["content_hash"].removeprefix("sha256:")
    matches = list((run_dir / "artifacts").glob(f"*/{digest[:2]}/{digest}"))
    if not matches:
        return {"ref": ref, "missing": True}
    data = matches[0].read_bytes()
    record = {"ref": ref, "name": entry.get("name"), "media_type": entry.get("media_type")}
    if hashlib.sha256(data).hexdigest() != digest:
        return {**record, "corrupt": True}
    text = data.decode("utf-8", errors="replace")
    if "json" in (entry.get("media_type") or ""):
        try:
            record["content"] = json.loads(text)
        except ValueError:
            record["content"] = text
    else:
        record["content"] = text
    return record


def export_case(run_dir, out_dir, secret_values):
    events = [json.loads(line) for line in (run_dir / "trajectory.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]
    index = load_index(run_dir)
    redactor = Redactor(run_dir, secret_values)
    counts = {"events": len(events), "resolved": 0, "missing": 0, "corrupt": 0}
    exported = []
    for event in events:
        line = {key: value for key, value in event.items() if value is not None}
        for field, ref_key in REFS.items():
            ref = event.get(ref_key)
            if not ref:
                continue
            record = redactor.walk(resolve(run_dir, index, ref))
            counts["missing" if record.get("missing") else "corrupt" if record.get("corrupt")
                   else "resolved"] += 1
            line.pop(ref_key)
            line[field] = record
        exported.append(line)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "trajectory.jsonl").write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in exported), encoding="utf-8")
    summary = run_dir / "summary.md"
    result = RESULT_LINE.search(summary.read_text(encoding="utf-8")) if summary.is_file() else None
    rounds = sorted({str(event.get("round", "")) for event in events})
    return {"run": run_dir.name, "result": result.group(1) if result else None, "rounds": rounds,
            "redactions": redactor.count, **counts}


def find_runs(paths):
    runs = []
    for path in paths:
        path = path.resolve()
        if (path / "trajectory.jsonl").is_file():
            runs.append(path)
        else:
            runs.extend(sorted(child for child in path.iterdir()
                               if (child / "trajectory.jsonl").is_file()))
    return runs


def main(argv):
    parser = argparse.ArgumentParser(description="Export p2_demo.py runs with refs inlined")
    parser.add_argument("runs", nargs="+", type=Path, help="a case directory or a folder of cases")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    runs = find_runs(args.runs)
    if not runs:
        parser.error("no run directory with a trajectory.jsonl was found")
    secret_values = secrets()
    duplicate_names = len({run.name.casefold() for run in runs}) < len(runs)
    cases = []
    for number, run in enumerate(runs, 1):
        folder = Path(f"{number:02d}-{run.name}" if duplicate_names else run.name)
        case = export_case(run, args.out / folder, secret_values)
        cases.append({**case, "trajectory": (folder / "trajectory.jsonl").as_posix()})
    complete = all(not c["missing"] and not c["corrupt"] for c in cases)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "index.json").write_text(
        json.dumps({"cases": cases, "complete": complete}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"out": str(args.out), "cases": len(cases),
                      "missing": sum(c["missing"] for c in cases),
                      "corrupt": sum(c["corrupt"] for c in cases)}, ensure_ascii=False))
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
