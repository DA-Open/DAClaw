"""Offline published DABstep and DV-World judges. Starts after product teardown."""
import csv
from hashlib import file_digest
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

SCORER_SHA256 = "229c04ecaa249ccc5b555dee11c85fe93d073d41eee61b6c3584065ae33c9df3"
DV_ARCHIVE_SHA256 = "98485f095d27d57edc375efa593b12b0ae4a7f02983c9a7b5861b6beb4661cec"
DV_GOLD_SHA256 = "0929b3fb72a3c1761bfa71339758ee5ca26498e4427b89fe64cd5126f97329bc"


def rows(path):
    with path.open(encoding="utf-8-sig") as source:
        return [json.loads(line) for line in source if line.strip()]


def grade(scorer, gold, predictions, selected):
    with scorer.open("rb") as source:
        if file_digest(source, "sha256").hexdigest() != SCORER_SHA256:
            raise ValueError("unexpected DABstep scorer bytes")
    spec = importlib.util.spec_from_file_location("official_dabstep_scorer", scorer)
    implementation = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(implementation)
    answers = {str(row["task_id"]): row["answer"] for row in rows(gold)}
    submitted = rows(predictions)
    candidates = {str(row["task_id"]): row["agent_answer"] for row in submitted}
    if (len(selected) != len(set(selected)) or len(candidates) != len(submitted)
            or not set(candidates) <= set(selected) or any(not isinstance(value, str) for value in candidates.values())):
        raise ValueError("candidate IDs do not match the selected development cases")
    scores = {}
    for key in selected:
        expected = answers[key]
        if not expected:
            raise ValueError("official held-out answers are unavailable")
        scores[key] = bool(key in candidates and implementation.question_scorer(candidates[key], expected))
    return {"split": "public-dev", "correct": sum(scores.values()), "selected": len(scores), "by_task": scores}


def grade_dv(archive, gold, candidate):
    for path, expected in ((archive, DV_ARCHIVE_SHA256), (gold, DV_GOLD_SHA256)):
        with path.open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"unexpected DV-World bytes: {path.name}")
    for metadata in (gold, candidate):
        with metadata.open(encoding="utf-8-sig", newline="") as source:
            header = next(csv.reader(source))
            if header != ["Type", "Low (0-10)", "Medium (10-50)", "High (50-100)", "Very High (100+)", "Avg Comments"]:
                raise ValueError("DV candidate must provide all six expected fields")
    with TemporaryDirectory(prefix="dv-world-score-") as temp, ZipFile(archive) as source:
        module = Path(temp) / "evaluation_suite/dv_evolution"
        module.mkdir(parents=True)
        for name in ("evaluator.py", "config.py", "prompt.py"):
            member = f"DV-World-main/evaluation_suite/dv_evolution/{name}"
            (module / name).write_bytes(source.read(member))
        sys.path.insert(0, temp)
        try:
            from evaluation_suite.dv_evolution.evaluator import table_similarity

            return {"case": "dv-evol-001", "table_similarity": table_similarity(gold, candidate), "visual_scored": False}
        finally:
            sys.path.pop(0)


if __name__ == "__main__":
    visual = sys.argv[1] == "dv-table"
    start = 2 if visual else 1
    source, gold, candidate, output = map(Path, sys.argv[start:start + 4])
    result = grade_dv(source, gold, candidate) if visual else grade(source, gold, candidate, sys.argv[5:])
    with output.open("x", encoding="utf-8") as target:
        json.dump(result, target, ensure_ascii=False, indent=2)
