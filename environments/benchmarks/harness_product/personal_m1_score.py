"""Run pinned MemoryAgentBench deterministic metrics over saved hypotheses."""
from collections import defaultdict
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
from tempfile import TemporaryDirectory

from .personal_m1_inputs import MAB_ENTITY_HASH, MAB_SCORE_HASH, _metric, verified


def score(dataset: Path, predictions: Path) -> dict:
    dataset, predictions = dataset.resolve(strict=True), predictions.resolve(strict=True)
    upstream = runpy.run_path(str(verified(dataset / "upstream/utils/eval_other_utils.py", MAB_SCORE_HASH)))
    post_process = upstream["post_process"]
    scores = {}
    original_cwd = Path.cwd()
    with TemporaryDirectory(prefix="dara-memoryagentbench-score-") as scratch:
        try:
            # Upstream ReDial scorer looks up this exact relative data path.
            entity = verified(dataset / "entity2id.json", MAB_ENTITY_HASH)
            names = Path(scratch) / "processed_data" / "Recsys_Redial"
            names.mkdir(parents=True)
            try:
                os.link(entity, names / "entity2id.json")
            except OSError:
                shutil.copyfile(entity, names / "entity2id.json")
            os.chdir(scratch)
            for file in sorted(predictions.glob("*_dara.json")):
                source = file.stem.removesuffix("_dara").replace("_s_star", "_s*")
                rows = json.loads(file.read_text(encoding="utf-8"))["data"]
                metric = _metric(source)
                if metric is None:
                    scores[source] = {"metric": None, "judge_required": True, "count": len(rows)}
                    continue
                if not rows or len({row["qa_pair_id"] for row in rows}) != len(rows):
                    raise ValueError(f"empty or duplicate question IDs in {file.name}")
                values = {}
                for row in rows:
                    score_value = 0.0
                    if row["dara_verified"] and row["output"]:
                        measured, _ = post_process({"output": row["output"]}, row["answer"],
                                                   {"sub_dataset": source.lower()})
                        score_value = float(measured[metric])
                    values[row["qa_pair_id"]] = score_value
                scores[source] = {"metric": metric, "count": len(rows), "value": sum(values.values()) / len(rows),
                                  "succeeded": sum(bool(row["dara_verified"] and row["output"]) for row in rows),
                                  "per_question": values}
        finally:
            os.chdir(original_cwd)
    if not scores:
        raise ValueError("no official-format predictions found")
    rollup = defaultdict(int)
    for result in scores.values():
        rollup["judged_rows" if result["metric"] is not None else "pending_judge_rows"] += result["count"]
    return {"metrics": scores, **rollup, "protocol": "pinned upstream deterministic metrics, failed predictions score 0"}


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("usage: python -m environments.benchmarks.harness_product.personal_m1_score DATASET UPSTREAM_FORMAT EMPTY_OUTPUT_JSON")
    dataset, predictions, output = (Path(arg).resolve() for arg in sys.argv[1:])
    report = score(dataset, predictions)
    with output.open("x", encoding="utf-8") as result:
        json.dump(report, result, ensure_ascii=False, indent=2)
        result.write("\n")
