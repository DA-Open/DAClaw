"""Three public AgenticDataBench tasks, original v1.2.3 evaluator and verified CSV exports."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import unquote

from . import data_suites, paper_deepseek
from .data_delivery import verified_query_ref
from .product import digest, write_json

SUITE = "agenticdatabench"
CASES = ("agriculture_06", "healthcare_14", "tourism_02")
# Tag v1.2.3, commit 926ca9efdddba0104631dd4ff141ae867385d67b. Pin only the imported code and selected inputs.
PIN = "5936ab8bd95842e70c60fd5840ac398bab47cb98094ad14351801b85529a8408"
DATA_REV = "3b0ac3fde63fd615de92bf70c1dd93b73f92d92f"


def check_source(source):
    paths = sorted([source / "evaluate.py", source / "tasks/dev.jsonl", *(source / "da_agent").rglob("*.py"),
                    *(source / "gold" / uid / "result.csv" for uid in CASES)])
    payload = b"".join(p.relative_to(source).as_posix().encode() + b"\0" + sha256(p.read_bytes()).digest()
                       for p in paths)
    if digest(payload) != PIN:
        raise ValueError("unexpected v1.2.3 checkout")


def task_definition(source, uid):
    check_source(source)
    if uid not in CASES:
        raise ValueError("unsupported public sample")
    row, = [r for r in map(json.loads, (source / "tasks/dev.jsonl").read_bytes().splitlines()) if r["id"] == uid]
    gold, _ = data_suites.metric(row)
    if row.get("post_process_func") or row["output_file_name"] != ["output.csv"] or gold != "result.csv":
        raise ValueError("unsupported output contract")
    return row


def task(source, bank, uid):
    """Read historic filtered input receipts only. Never launch a solver from this path."""
    row = task_definition(source, uid)
    case = data_suites.prepare(bank, SUITE, row)
    # The public dev track ships task definitions and data in different repositories.
    # Bind the exact relative data paths, not just the local upload basenames.
    for relative, (name, raw) in zip(row["data_sources"], case.data, strict=True):
        remote = f"datasets/{row['domain']}/{relative}"
        path = bank / SUITE / "hf" / remote
        receipt = json.loads(path.with_name(path.name + ".receipt.json").read_bytes())
        expected = f"https://huggingface.co/datasets/shawnzzzh/AgenticDataBench/resolve/{DATA_REV}/{remote}"
        if (name != path.name or unquote(receipt["url"]) != expected or receipt["size"] != len(raw)
                or receipt["sha256"] != digest(raw)):
            raise ValueError("unbound public dev data source")
    return case, row


def export(trial, case, output, *, offline_control=False):
    run = json.loads((trial / "run.json").read_bytes())
    expected = ("scripted", "checked") if offline_control else (paper_deepseek.MODEL, "delivered")
    if (run["suite"] != SUITE or run["case"] != case.id or (run["model"], run["status"]) != expected
            or (run["input_sha256"], run["sources"]) != case.fingerprint() or not run["tasks"]
            or not run["model_inputs"] or any(c["blocked_fixture_label"] for c in run["model_inputs"])):
        raise ValueError("missing or unbound product delivery")
    report = (trial / "product/report.md").read_bytes()
    csv = (trial / "product/output.csv").read_bytes()
    receipt = run["receipt"]["export"]
    if (receipt.get("status", "exported") != "exported" or digest(csv) != receipt["sha256"]
            or digest(report) != run["report"]["sha256"]
            or receipt["query_ref"] != verified_query_ref(run["tasks"][-1])):
        raise ValueError("unverified CSV")
    dest = output / case.id
    (dest / "dabench").mkdir(parents=True, exist_ok=False)
    (dest / "output.csv").write_bytes(csv)
    trajectory = [step for task in run["tasks"] for step in task["steps"]]
    if not trajectory:
        raise ValueError("missing task trace")
    write_json(dest / "dabench/result.json", dict(trajectory=trajectory, steps=len(trajectory),
               finished=True, result=report.decode("utf8"), result_files={"added_files": ["output.csv"],
                                                                         "changed_files": []}))


def evaluate(source, lib, row, out):
    check_source(source)
    uid = row["id"]
    # Copy only verified upstream code, this task's gold and the sealed candidate. No credentials or solver runtime.
    runner = out / "judge"
    runner.mkdir()
    for p in [source / "evaluate.py", source / "gold" / uid / "result.csv", *(source / "da_agent").rglob("*.py")]:
        target = runner / p.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, target)
    (runner / "task.jsonl").write_text(json.dumps(row) + "\n", encoding="utf8")
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    home = out / "judge-home"
    home.mkdir()
    env.update(TEMP=str(out), TMP=str(out), USERPROFILE=str(home), HOME=str(home),
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    bootstrap = ("import runpy,sys; sys.path[:0]=[sys.argv[1],sys.argv[2]]; "
                 "sys.argv=sys.argv[3:]; runpy.run_path('evaluate.py',run_name='__main__')")
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap, str(runner), str(lib),
           "evaluate.py", "--output_dir", "../submission", "--gold_dir", "gold", "--eval_json",
           "task.jsonl", "--result_dir", "../results"]
    with (out / "native.log").open("xb") as f:
        subprocess.run(cmd, cwd=runner, env=env, check=True, timeout=180, stdout=f, stderr=f)
    grade = json.loads((out / "results/submission.json").read_bytes())
    if (grade["num_tasks"] != 1 or grade["num_results"] != 1 or grade["missing_tasks"]
            or [r["id"] for r in grade["results"]] != [uid]):
        raise ValueError("wrong upstream denominator")
    return grade["average_score_all_tasks"]


def main():
    # The old task-selected project upload hid distractors. All public CLI paths use the same domain.
    from .agentic_workspace import main as workspace_main

    workspace_main()


if __name__ == "__main__":
    main()
