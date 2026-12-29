"""DV-Evolution text-only programming component. The visual score is never inferred."""
import argparse
import asyncio
from base64 import b64decode
import csv
from hashlib import sha256
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from . import native_data_components as components
from .extended_data_grader import DV_ARCHIVE_SHA256
from .official_data_sandbox import isolated, PYTHON
from .official_spider2 import solve

CASES = ("dv-evol-001", "dv-evol-074", "dv-evol-078")
FILES = ("task.md", "fig.png", "data_new.csv")

# The program has no access to the gold directory. Return only named bounded outputs.
_EXPORT = r"""
import base64, json, pathlib
outputs = {}
for name in ('result.csv', 'result.png'):
    path = pathlib.Path(name)
    if path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 16777216:
        outputs[name] = base64.b64encode(path.read_bytes()).decode()
print('DV_RESULTS:' + json.dumps(outputs))
"""
_RENDER = f"""cp /source/* .
export MPLBACKEND=Agg
ulimit -f 32768
if timeout 420 {PYTHON} candidate.py >run.log 2>&1; then
  {PYTHON} -c "{_EXPORT}"
else
  tail -c 1400 run.log
  exit 1
fi"""


def prepare(bank):
    prompts, inputs = {}, {}
    for case in CASES:
        folder = bank / "hf/DV-Evol/tasks" / case
        inputs[case] = {name: sha256((folder / name).read_bytes()).hexdigest() for name in FILES}
        with (folder / "data_new.csv").open(encoding="utf-8-sig", newline="") as file:
            header = next(csv.reader(file))
        task = (folder / "task.md").read_text(encoding="utf-8-sig")
        prompts[case] = (task + "\n\nWrite a standalone Python program for this task. The working directory "
                         "contains data_new.csv and fig.png. Save result.png and the chart data as result.csv. "
                         "Return only a Python code block.\nCSV columns: " + json.dumps(header, ensure_ascii=False))
    return prompts, inputs


def table(bank, case, csv_path):
    if not csv_path.is_file():
        return 0.0
    source = bank / "source.zip"
    if sha256(source.read_bytes()).hexdigest() != DV_ARCHIVE_SHA256:
        raise ValueError("Unexpected DV-World release")
    with TemporaryDirectory() as tmp, ZipFile(source) as z:
        folder = Path(tmp) / "evaluation_suite/dv_evolution"
        folder.mkdir(parents=True)
        for name in ("config.py", "evaluator.py", "prompt.py"):
            (folder / name).write_bytes(components._archive_member(z, "evaluation_suite/dv_evolution/" + name))
        gold = bank / "hf/DV-Evol/gold" / case / "gold.csv"
        script = ("import sys; from pathlib import Path; "
                  "from evaluation_suite.dv_evolution.evaluator import table_similarity; "
                  "print(table_similarity(Path(sys.argv[1]), Path(sys.argv[2])))")
        return float(subprocess.check_output([sys.executable, "-B", "-c", script, str(gold), str(csv_path)],
                                             cwd=tmp, timeout=90))


def program(bank, answer):
    """Delegate fenced-block handling to the pinned Evolution Python action."""
    source = bank / "source.zip"
    if sha256(source.read_bytes()).hexdigest() != DV_ARCHIVE_SHA256:
        raise ValueError("Unexpected DV-World release")
    member = "dv-evolution/dvworld-agent-evolution/dvworld_agent_fcmode/agent/action.py"
    with TemporaryDirectory() as tmp, ZipFile(source) as archive:
        path = Path(tmp) / "action.py"
        path.write_bytes(components._archive_member(archive, member))
        action = runpy.run_path(str(path))["Python"].parse_action_from_text(answer)
    if action is None or not action.code:
        raise ValueError("No upstream Python action")
    return action.code


def render(bank, assets, case, answer, out):
    out.mkdir()
    with TemporaryDirectory(dir=assets) as tmp:
        stage = Path(tmp)
        for name in FILES:
            shutil.copyfile(bank / "hf/DV-Evol/tasks" / case / name, stage / name)
        code = program(bank, answer).encode()
        (stage / "candidate.py").write_bytes(code)
        raw = isolated(stage, assets / "linux311", _RENDER, seconds=500)
        outputs = json.loads(raw.split("DV_RESULTS:", 1)[1].splitlines()[0])
        for name in ("result.csv", "result.png"):
            if name in outputs:
                (out / name).write_bytes(b64decode(outputs[name], validate=True))
    return dict(delivered=sorted(outputs), program_sha256=sha256(code).hexdigest(),
                table=table(bank, case, out / "result.csv"), visual_scored=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "solve", "rescore"))
    parser.add_argument("--run", type=Path)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    bank, out = args.bank.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    prompts, inputs = prepare(bank)
    (out / "visible.json").write_text(json.dumps(prompts, indent=2), encoding="utf-8")
    details = {}
    report = dict(action=args.action, expected=CASES, scope="text_only_chart_program",
                  inputs=inputs, model_received_image=False, visual_scored=False, items=details)
    if args.action == "check":
        answers = {CASES[0]: "```python\nimport matplotlib.pyplot as plt, pandas as pd, sklearn, seaborn\n"
                   "df = pd.read_csv('data_new.csv')\ndf.head(1).to_csv('result.csv',index=False)\n"
                   "plt.figure().savefig('result.png')\n```"}
    elif args.action == "rescore":
        if args.run is None:
            parser.error("rescore requires --run")
        answers = {}
        report["source_sha256"] = {}
        for case in CASES:
            raw = (args.run / f"{case}.json").read_bytes()
            row = json.loads(raw)
            if row["task_id"] != case or row["prompt_sha256"] != sha256(prompts[case].encode()).hexdigest():
                raise ValueError("Unbound DV-World submission")
            if row["verified"] is True and row["answer"].strip():
                answers[case] = row["answer"]
                report["source_sha256"][case] = sha256(raw).hexdigest()
    else:
        answers = asyncio.run(solve(prompts, out))
    for case in CASES:
        if case not in answers:
            details[case] = {"submitted": False}
        else:
            try:
                details[case] = render(bank, args.assets, case, answers[case], out / case)
            except (RuntimeError, subprocess.SubprocessError, ValueError, IndexError) as error:
                details[case] = {"render_or_eval_error": str(error)[:1600], "table": None}
        (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(details)


if __name__ == "__main__":
    main()
