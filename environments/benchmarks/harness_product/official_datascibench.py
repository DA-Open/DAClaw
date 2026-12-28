"""Three DataSciBench BCB items, using the original experiments.evaluate_tmc in Docker."""
import argparse
from collections import Counter
import re
from zipfile import ZipFile, ZIP_DEFLATED
import asyncio
import json
from hashlib import sha256
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from . import native_data_components as components
from .official_data_sandbox import PYTHON, isolated
from .official_spider2 import solve

CASES = ("bcb1089", "bcb902", "bcb250")
OUTPUT_FORMAT = (
    "Return only a Python code block. The entire summary is parsed as one executable block."
    " No prose outside the fence. Preserve the requested interface, names and return structure."
)
FILES = ("experiments/evaluate_tmc.py", "src/utils.py", "utils/test_code.py",
         "utils/json_operator.py", "utils/used_libs.py", "utils/cr_for_bcb.py")


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def prepare(bank, folder):
    prompts, metrics = {}, {}
    with components._checked_archive(bank, "datascibench") as upstream:
        for path in FILES:
            write(folder / path, components._archive_member(upstream, path))
        for case in CASES:
            prompt = json.loads(components._archive_member(upstream, f"data/{case}/prompt.json"))["prompt"]
            prompts[case] = prompt
            path = f"metric/{case}/metric.yaml"
            blob = components._archive_member(upstream, path)
            write(folder / path, blob)
            metrics[case] = yaml.safe_load(blob)
    return prompts, metrics


def _evaluate_one(root, metrics, answers, out):
    report = {}
    for case, answer in answers.items():
        if case not in CASES:
            raise ValueError("Unexpected task ID")
        code = components._code(answer, "python")
        item = dict(plan=[dict(code=code)], output_dir=f"data/{case}", time_cost=None, error_list=[], cost=None)
        write(root / f"data/{case}/dara_outputs.jsonl", (json.dumps(item) + "\n").encode())
    if not answers:
        return report
    deps = root / "empty"
    deps.mkdir()
    # A fresh interpreter per item prevents the upstream exec namespace from carrying over.
    script = f"""cp -R /source/. /tmp/
for d in data/bcb*; do
  {PYTHON} -B -m experiments.evaluate_tmc --model_id dara --task_id "$(basename "$d")"
  printf '\\nDARA_TMC:%s:' "$(basename "$d")"
  cat "$d/dara_tmc_results.jsonl"
done"""
    raw = isolated(root, deps, script, seconds=400)
    with (out / "native.log").open("a", encoding="utf-8") as log:
        log.write(raw + "\n")
    for line in raw.splitlines():
        if line.startswith("DARA_TMC:"):
            _, case, result = line.split(":", 2)
            row = json.loads(result)
            if case not in answers or case in report or row["completion"] != components._code(answers[case], "python"):
                raise ValueError("Unbound native metric result")
            expected = metrics[case]["TMC-list"]
            if [t["function"] for t in row["TMC_results"]] != [t["function"] for t in expected]:
                raise ValueError("Incomplete TMC result")
            report[case] = {"cr": row["cr"], "tmc": [t["result"] for t in row["TMC_results"]]}
    if set(report) != set(answers):
        raise ValueError("Missing native metrics")
    return report


def evaluate(root, metrics, answers, out):
    """Do not expose sibling answers, test files or writable state to another submission."""
    report = {}
    for case, answer in answers.items():
        if case not in CASES:
            raise ValueError("Unexpected task ID")
        with TemporaryDirectory(dir=out) as tmp:
            stage = Path(tmp)
            for name in (*FILES, f"metric/{case}/metric.yaml"):
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / name, stage / name)
            report.update(_evaluate_one(stage, metrics, {case: answer}, out))
    return report


def rescore(run, prompts):
    answers = {}
    for case, prompt in prompts.items():
        record = json.loads((run / f"{case}.json").read_bytes())
        if record["task_id"] != case or sha256(prompt.encode()).hexdigest() != record["prompt_sha256"]:
            raise ValueError("Mismatched BCB submission")
        if record["verified"] is True and record["answer"].strip():
            answers[case] = record["answer"]
    return answers


def inventory(bank, out, extra_deps=None):
    with TemporaryDirectory(dir=out) as tmp, components._checked_archive(bank, "datascibench") as source:
        root = Path(tmp)
        names = [n.partition("/")[2] for n in source.namelist()]
        families = Counter(re.sub(r"[_\d]+$", "", n.split("/")[1])
                           for n in names if re.fullmatch("data/[^/]+/prompt.json", n))
        with ZipFile(root / "code.zip", "w", ZIP_DEFLATED) as staged:
            for name in names:
                if name.startswith(("experiments/", "role/", "src/", "utils/", "MetaGPT/metagpt/")):
                    if name.endswith((".py", "/")):
                        staged.writestr(name.removeprefix("MetaGPT/"), components._archive_member(source, name))
        deps = root / "empty"
        deps.mkdir()
        # Run only the official CLI import and argument parser; never launch a task.
        script = f"""{PYTHON} -m zipfile -e /source/code.zip /tmp/project
cd /tmp/project
{PYTHON} -m experiments.evaluate --help"""
        try:
            message = isolated(root, extra_deps or deps, script)
            ready = "--task_id" in message
        except RuntimeError as exc:
            ready, message = False, str(exc)
        (out / "non_bcb.log").write_text(message, encoding="utf-8")
        return dict(task_families=dict(families), non_bcb_cli_ready=ready, score_invocations=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("reference", "negative", "solve", "rescore", "inventory"))
    parser.add_argument("--run", type=Path)
    parser.add_argument("--extra-deps", type=Path)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    if args.action == "inventory":
        report = inventory(args.bank, args.out, args.extra_deps)
        write(args.out / "report.json", json.dumps(report, indent=2).encode())
        print(report)
        return
    with TemporaryDirectory(dir=args.out) as temp:
        root = Path(temp)
        prompts, metrics = prepare(args.bank, root)
        write(args.out / "visible.json", json.dumps(prompts, indent=2).encode())
        if args.action == "reference":
            answers = {c: metrics[c]["ground_truth"] for c in CASES}
        elif args.action == "rescore":
            if not args.run:
                parser.error("rescore requires --run")
            answers = rescore(args.run, prompts)
        elif args.action == "negative":
            answers = dict.fromkeys(CASES, "def task_func(*args):\n    raise ValueError('negative control')")
        else:
            answers = asyncio.run(solve(prompts, args.out, output_format=OUTPUT_FORMAT))
        native = evaluate(root, metrics, answers, args.out)
        summary = dict(action=args.action, scope="DataSciBench BCB native TMC only", expected=CASES,
                       submitted=list(answers), missing=sorted(set(CASES) - set(answers)),
                       per_item=native, isolated_by_case=True, aggregate_pass_at_k=None)
        write(args.out / "report.json", json.dumps(summary, indent=2, allow_nan=False).encode())
        print(summary)


if __name__ == "__main__":
    main()
