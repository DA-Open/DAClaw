"""Offline inventory across public benchmark adapters. Never executes an agent or a judge."""
import argparse
import asyncio
from collections import Counter
from importlib import import_module
import json
from pathlib import Path
import zipfile

from harness.research_assessment import assessment_kind
from harness.research_benchmarks import SAMPLES, check_files, input_scope, spider_replay_available

from . import bank_audit, extended_cli, personal_cli
from .native_data_inputs import DATASETS
from .inputs import Unsupported

SUITES = (*personal_cli._MODULES, *extended_cli._ADAPTERS, *DATASETS, "spreadsheet", "gaia2-cli",
          "appworld", "miulife", "dacomp-da", "agenticdatabench")


def _admission(official, suite):
    from . import data_suites

    if suite == "agenticdatabench":
        from .batch_data import agentic_checks

        checks = agentic_checks(official / suite)
        return {"questions": len(checks), "checks": dict(Counter(checks.values()))}
    rows = data_suites.questions(official, suite)
    counts = Counter()
    for row in rows.values():
        try:
            data_suites.prepare(official, suite, row)
        except (Unsupported, ValueError, KeyError, SyntaxError, TypeError) as exc:
            counts[type(exc).__name__] += 1
        else:
            counts["input_admitted"] += 1
    return {"questions": len(rows), "checks": dict(counts)}


async def inspect_one(root, suite, out):
    folder = root / "official" / suite
    if suite in personal_cli._MODULES:
        return (await personal_cli.execute(suite, "inspect", folder, out / suite, limit=1))["result"]
    if suite in extended_cli._ADAPTERS:
        return (await extended_cli.execute(suite, "inspect", folder, out / suite, limit=1))["result"]
    if suite in DATASETS:
        from . import native_data

        return native_data._summary(native_data.inspect_cases(suite, folder))
    if suite in ("spreadsheet", "gaia2-cli"):
        module = import_module(".sheet_batch" if suite == "spreadsheet" else ".gaia2_native", __package__)
        return {"partitions": {p: len(rows) for p, rows in module.list_tasks(root).items()}}
    if suite == "appworld":
        from . import appworld_actions

        base = root / "appworld/data"
        tasks = (base / "datasets/dev.txt").read_text(encoding="utf8").splitlines()
        if not tasks or len(set(tasks)) != len(tasks) or not all(tasks):
            raise ValueError("empty or duplicate task IDs")
        catalog = appworld_actions.tools(base / "api_docs/standard")
        return {"dev": len(tasks), "api_count": len(catalog)}
    if suite == "miulife":
        from .miulife import ARCHIVE

        archive = folder / "source.zip"
        manifest = bank_audit._archive(archive)
        if manifest["sha256"] != ARCHIVE:
            raise ValueError("unexpected MiuLifeBench version")
        with zipfile.ZipFile(archive) as bundle:
            return dict(manifest, case_count=sum("/cases/" in n and n.endswith("/task.md")
                                                 for n in bundle.namelist()))
    if suite in ("dacomp-da", "agenticdatabench"):
        return _admission(folder.parent, suite)
    raise ValueError("unknown dataset")


async def inspect_all(root, out, suites=SUITES):
    root, out = root.resolve(strict=True), out.resolve()
    if not root.is_dir() or out.is_relative_to(root):
        raise ValueError("select a new output directory outside the bank")
    if not suites or len(set(suites)) != len(suites) or set(suites) - set(SUITES):
        raise ValueError("expected distinct, known datasets")
    out.mkdir(parents=True, exist_ok=False)
    records = {}
    for suite in suites:
        try:
            summary = await inspect_one(root, suite, out)
        except (OSError, ValueError, ImportError, KeyError, zipfile.BadZipFile) as exc:
            # Missing local assets should not hide coverage of other suites.
            records[suite] = {"state": "blocked", "error": type(exc).__name__}
        else:
            key = "sheet" if suite == "spreadsheet" else suite
            files = check_files(root / "official" / suite, SAMPLES[key]) if key in SAMPLES else "unknown"
            replay = key == "spider2" and spider_replay_available(root / "official" / suite)
            records[suite] = {
                "state": "inspected", "summary": summary, "suite": key,
                "inputs": input_scope(key, files, replay=replay),
                "assessment_without_optional_runtime": assessment_kind(key, replay=replay),
            }
    report = {"scope": "offline_input_inspection_only", "model_calls": 0, "official_score": None,
              "datasets": records}
    (out / "inspection.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--suite", choices=SUITES, action="append")
    args = parser.parse_args()
    result = asyncio.run(inspect_all(args.root, args.out, args.suite or SUITES))
    blocked = [k for k, item in result["datasets"].items() if item["state"] == "blocked"]
    inputs = {name: row.get("inputs", "unknown") for name, row in result["datasets"].items()}
    print(json.dumps({"checked": len(inputs), "blocked": blocked, "inputs": inputs, "scope": result["scope"]}))
    raise SystemExit(2 if blocked else 0)
