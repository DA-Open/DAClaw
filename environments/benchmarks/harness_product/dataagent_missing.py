"""Apply DataAgentBench's original empty-answer rule to failed StockIndex reply receipts only.

This never makes a prediction or changes product results. Empty replies are kept
separate from scores on delivered answers. Run in a fresh evaluator directory.
"""
from argparse import ArgumentParser
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from .native_data_inputs import sha256_file
from .native_data_grader import DAB_SOURCE_SHA


def read(path):
    return json.loads(path.read_bytes())


def write(path, record):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)


def grade_missing(root, trial, out):
    summary = read(trial / "summary.json")
    receipt = trial / "product-evidence.json"
    product = read(receipt)
    uid = summary["id"]
    if (summary["dataset"] != "dataagentbench" or uid not in {f"query_stockindex/query{i}" for i in range(1, 4)}
            or summary["product_verified"] or summary["score"] is not None
            or summary["path"] != "product_deepseek" or summary["status"] != "product_unverified"
            or product["verified"] or product["reply_status"] != "failed" or product["answer"] != ""
            or product["task"]["status"] != "failed" or not product["model_calls"]):
        raise ValueError("requires a genuine failed attempt and an empty published reply")
    if sha256_file(root / "source.zip") != DAB_SOURCE_SHA:
        raise ValueError("unexpected DataAgentBench evaluator")
    out.mkdir(parents=True, exist_ok=False)
    entry, verdict = out / "reply.json", out / "validator.json"
    write(entry, {"id": uid, "answer": product["answer"]})
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "LANG", "LC_ALL") if k in os.environ}
    env.update(TEMP=str(out), TMP=str(out), TMPDIR=str(out))
    subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).with_name("native_data_grader.py")),
                    "dataagentbench", str(root), str(entry), str(verdict)], env=env, check=True, timeout=60)
    result = read(verdict)
    if not (result["upstream_validator"] and result["id"] == uid and result["passed"] is False):
        raise ValueError("unexpected upstream verdict for an empty reply")
    record = dict(id=uid, status="missing", upstream_is_valid=result["passed"], delivered=False,
                  task_specific_evaluation=False, benchmark_aggregate=False, source=DAB_SOURCE_SHA,
                  receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest())
    write(out / "status.json", record)
    return record


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Dara-Benchmarks root")
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    record = grade_missing(args.data.resolve() / "official/dataagentbench", args.trial.resolve(), args.out.resolve())
    print(json.dumps(record))


if __name__ == "__main__":
    main()
