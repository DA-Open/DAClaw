"""Reproducible inventory of local official assets. Never an indicator of model success."""
from __future__ import annotations

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import zipfile

import pyarrow.parquet as pq


def _archive(path):
    with zipfile.ZipFile(path) as archive:
        revision = archive.comment.decode()
        if not revision or len(revision) != 40:
            raise ValueError("expected a GitHub commit archive")
        with path.open("rb") as stream:
            manifest = {"revision": revision, "sha256": file_digest(stream, "sha256").hexdigest()}
        receipt = path.with_suffix(".zip.receipt.json")
        if receipt.exists() and json.loads(receipt.read_bytes())["sha256"] != manifest["sha256"]:
            raise ValueError("archive differs from its original receipt")
        return manifest


def _lfs(directory, archive):
    expected = {}
    for entry in archive.infolist():
        if not 0 < entry.file_size <= 180:
            continue
        data = archive.read(entry)
        if not data.startswith(b"version https://git-lfs.github.com/spec/"):
            continue
        path = entry.filename.split("/", 1)[1]
        expected[path] = data.split(b"oid sha256:")[1].split()[0].decode()
    missing = []
    for path, digest in expected.items():
        f = directory / "lfs" / path
        if not f.resolve().is_relative_to(directory.resolve()) or not f.is_file():
            missing.append(path)
            continue
        with f.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"corrupt LFS asset {path}")
    return {"lfs_total": len(expected), "lfs_missing": missing}


def _unique(ids):
    ids = list(ids)
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate task key")
    return len(ids)


def _lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def audit(root):
    base = root / "official"
    results = {}
    for name in ("dsbench", "dataagentbench", "dataclawbench", "datascibench",
                 "miulife", "agenticdatabench", "tau2"):
        directory = base / name
        path = directory / "source.zip"
        info = _archive(path)
        with zipfile.ZipFile(path) as z:
            members = {n.split("/", 1)[1]: n for n in z.namelist() if "/" in n}

            def read(name):
                return z.read(members[name])

            if name == "dsbench":
                groups = [json.loads(x) for x in read("data_analysis/data.json").splitlines() if x.strip()]
                info["analysis_questions"] = _unique((r["id"], q) for r in groups for q in r["questions"])
                info["modeling_entries"] = sum(bool(x.strip()) for x in read("data_modeling/data.json").splitlines())
            elif name == "dataagentbench":
                queries = json.loads(read("docs/data/queries.json"))
                info["queries"] = _unique((r["dataset"], r["queryId"]) for r in queries)
                info.update(_lfs(directory, z))
            elif name == "dataclawbench":
                raw = [n for n in members if n.startswith("assets/qa_raw/") and n.endswith(".json")]
                info["questions"] = _unique((n.split("/")[-2], json.loads(read(n))["id"]) for n in raw)
                info.update(_lfs(directory, z))
            elif name == "miulife":
                info["scenarios"] = sum(n.startswith("cases/") and n.endswith("/task.md") for n in members)
            elif name == "agenticdatabench":
                info["dev"] = _unique(json.loads(x)["id"] for x in read("testbed/tasks/dev.jsonl").splitlines())
            elif name == "datascibench":
                info["requires_access"] = bool(json.loads((directory / "hf.json").read_bytes()).get("gated"))
        results[name] = info
    results["gaia"] = {"requires_access": bool(json.loads((base / "gaia/metadata.json").read_bytes())["gated"])}
    splits = {}
    for f in (base / "gaia2-cli/hf/data").glob("*.parquet"):
        with f.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != json.loads(f.with_suffix(".parquet.receipt.json").read_bytes())["sha256"]:
                raise ValueError("scenario archive changed")
        splits[f.name.split("-")[0]] = _unique(pq.read_table(f, columns=["scenario_id"])["scenario_id"].to_pylist())
    results["gaia2-cli"] = splits
    tasks = _lines(base / "spider2/spider2-lite.jsonl")
    results["spider2"] = {"lite": _unique(t["instance_id"] for t in tasks),
                          "local": sum(t["instance_id"].startswith("local") for t in tasks)}
    results["appworld"] = {p.stem: _unique(p.read_text().splitlines())
                           for p in (root / "appworld/data/datasets").glob("*.txt")}
    with zipfile.ZipFile(root / "spreadsheet/verified.zip") as z:
        results["spreadsheet"] = {n.split("/")[-2]: len(json.loads(z.read(n))) for n in z.namelist()
                                  if n.endswith("/dataset.json") and not n.startswith("__MACOSX")}
    directory = base / "dacomp-da"
    ids = [r["instance_id"] for r in _lines(directory / "dacomp-da.jsonl")]
    databases = [directory / uid / (uid + ".sqlite") for uid in ids]
    results["dacomp-da"] = {"questions": _unique(ids), "missing": [p.stem for p in databases if not p.is_file()],
                            "oversized": sum(p.is_file() and p.stat().st_size > 16 * 1024**2 for p in databases),
                            "rubrics": len(list(directory.glob("evaluation_suite/src/*/rubric.txt")))}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = audit(args.root)
    with args.out.open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
