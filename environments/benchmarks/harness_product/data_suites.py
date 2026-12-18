"""Single-case DAComp-DA and AgenticDataBench public-development adapters."""
import argparse
import ast
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import zipfile

from harness.results.checkers.analysis_evidence import CSV_OUTPUT_PREFIX, CsvOutputSchema

from .inputs import DATA_SUFFIXES, MAX_INPUT, Unsupported, identifier, normalize, required_text
from .product import FORMAL_MODEL, digest, run_case, write_json

PIN = "06a894dd9014ea7447c4873230c0ad969a2b859ff9fb92de9488d35eb347e17b"
BASE = "AgenticDataBench-main/testbed/"


def dev_archive(root):
    archive = root / "agenticdatabench/source.zip"
    if digest(archive.read_bytes()) != PIN:
        raise ValueError("unexpected AgenticDataBench archive")
    return zipfile.ZipFile(archive)


def questions(root, suite):
    if suite == "dacomp-da":
        lines = (root / suite / "dacomp-da.jsonl").read_bytes()
        key = "instance_id"
    else:
        with dev_archive(root) as z:
            lines = z.read(BASE + "tasks/dev.jsonl")
        key = "id"
    rows = {}
    for line in lines.splitlines():
        row = json.loads(line)
        uid = identifier(row[key])
        if uid in rows:
            raise ValueError("duplicate public question")
        rows[uid] = row
    return rows


def sources(root, suite, row):
    if suite == "dacomp-da":
        uid = identifier(row["instance_id"])
        return [root / suite / uid / (uid + ".sqlite")]
    if row.get("output_file_name") != ["output.csv"] or row.get("post_process_func"):
        raise Unsupported("requires another output type or postprocessor")
    datasets = (root / suite / "hf/datasets").resolve()
    parts = row["domain"].split("/")
    domain = datasets.joinpath(*(identifier(part) for part in parts))
    names = row.get("data_sources")
    if not names and parts[-1] == row["id"]:
        # The official isolated task folder is itself the public input manifest.
        inventory = json.loads((root / suite / "hf.json").read_bytes())
        prefix = f"datasets/{row['domain']}/"
        names = [entry["rfilename"][len(prefix):] for entry in inventory["siblings"]
                 if entry["rfilename"].startswith(prefix)]
    if not names:
        raise Unsupported("no explicit per-task file list")
    paths = []
    for name in names:
        path = (datasets.parent if name.startswith("datasets/") else domain) / name
        if not path.resolve().is_relative_to(domain.resolve()) or not domain.resolve().is_relative_to(datasets):
            raise ValueError("invalid dataset path")
        if not path.exists() and "/" not in name:
            matches = [p for p in domain.rglob("*") if p.name == name and p.is_file()]
            if len(matches) == 1:
                path = matches[0]
        paths.append(path)
    return paths


def prepare(root, suite, row):
    paths = sources(root, suite, row)
    if (len(paths) > 12 or len({p.name.casefold() for p in paths}) != len(paths)
            or any(p.suffix.lower() not in DATA_SUFFIXES for p in paths)):
        raise Unsupported("unsupported file type or ambiguous input names")
    if any(not p.is_file() or p.is_symlink() or not p.resolve().is_relative_to(root.resolve()) for p in paths):
        raise Unsupported("missing standalone input")
    if sum(p.stat().st_size for p in paths) > MAX_INPUT:
        raise Unsupported("exceeds the product input limit")
    if suite == "dacomp-da":
        return normalize(suite, {"task_id": row["instance_id"], "question": row["instruction"],
                                 "files": [paths[0].name]}, paths[0].parent.resolve())
    public_question = required_text(row["question"], "question")
    question = public_question + (
        "\nDeliver output.csv as the result of one final data.query with full_csv=true. Select exactly that query's receipt in "
        "submit_result.evidence. The verified receipt selects the CSV export. If the evidence cannot support "
        "the requested output, write the missing prerequisite in the analysis artifact and submit its actual artifact ID. "
        "Use only successful supporting queries as evidence. Do not present a diagnostic query as the CSV deliverable."
        "\nThe project contains the following uploaded inputs: " + ", ".join(p.name for p in paths))
    if schema := _public_csv_schema(public_question):
        question += "\n" + CSV_OUTPUT_PREFIX + schema.model_dump_json()
    with TemporaryDirectory() as folder:
        for path in paths:
            (Path(folder) / path.name).write_bytes(path.read_bytes())
        case = normalize("dacomp-da", {"task_id": row["id"], "question": question,
                                      "files": [p.name for p in paths]}, Path(folder).resolve())
    return replace(case, export_csv=True)


def _public_csv_schema(question):
    """Project only an explicit ordered, quoted output list from the public instructions."""
    name = r'"([^"\r\n]+)"'
    sequence = r'(?:"[^"\r\n]+"(?:\s*,\s*(?:and\s+)?|\s+and\s+))*"[^"\r\n]+"'
    match = re.search(r"\b(?:containing|with) (?:the )?(?:following )?columns\s*:?\s*(" + sequence + ")",
                      question, flags=re.IGNORECASE)
    if not match:
        return None
    suffix = question[match.end():].lstrip()
    if (re.match(r"and\b", suffix, flags=re.IGNORECASE)
            or (suffix.startswith(",") and not re.match(r"\s*(?:where|which)\b", suffix[1:], flags=re.IGNORECASE))):
        return None  # Do not enforce a partial list when public names mix formats.
    columns = re.findall(name, match[1])
    if len(columns) > 128 or len(set(columns)) != len(columns) or not all(column.strip() for column in columns):
        return None
    nonempty = [column for column in columns if re.search(
        r"\bcalculate (?:the )?" + re.escape(column) + r" for each\b", question, flags=re.IGNORECASE)]
    return CsvOutputSchema(columns=columns, nonempty=nonempty)


def metric(row):
    specs = row.get("eval_func")
    if not isinstance(specs, list) or len(specs) != 1:
        raise Unsupported("composite judge required")
    call = ast.parse(specs[0], mode="eval").body
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "compare_csv":
        raise Unsupported("requires another evaluator")
    options = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
    if len(call.args) > 2:
        raise Unsupported("unrecognized positional arguments")
    for name, arg in zip(("output_file_name", "gold_file_name"), call.args):
        options[name] = ast.literal_eval(arg)
    gold = options.pop("gold_file_name")
    if (options.pop("output_file_name") != "output.csv" or not isinstance(gold, str)
            or Path(gold).name != gold or not gold.endswith(".csv") or "alternatives" in options):
        raise Unsupported("additional reference files required")
    return gold, options


def compare(root, row, submission):
    """Run the pinned upstream metric in a clean child, without evaluating task expressions."""
    gold, options = metric(row)
    with TemporaryDirectory() as folder, dev_archive(root) as z:
        work = Path(folder)
        (work / "metric.py").write_bytes(z.read(BASE + "da_agent/evaluators/metrics/table.py"))
        (work / "gold.csv").write_bytes(z.read(BASE + "gold/" + identifier(row["id"]) + "/" + gold))
        (work / "output.csv").write_bytes(submission)
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP") if k in os.environ}
        python = Path(os.environ.get("DARA_METRIC_PYTHON", sys.executable))
        if not python.is_absolute() or not python.is_file():
            raise ValueError("expected an absolute metric interpreter")
        child = subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c",
                                "import json,runpy,sys; f=runpy.run_path('metric.py')['compare_csv']; "
                                "print(json.dumps(float(f('output.csv','gold.csv',**json.load(sys.stdin))['score'])))"],
                               cwd=work, env=env, timeout=180, capture_output=True, input=json.dumps(options).encode())
        child.check_returncode()
        return json.loads(child.stdout)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("inspect", "solve", "grade"))
    parser.add_argument("suite", choices=("dacomp-da", "agenticdatabench"))
    parser.add_argument("--data", required=True, type=Path, help="official/ bank directory")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--case")
    parser.add_argument("--formal-gpt", action="store_true")
    parser.add_argument("--extended-budget", action="store_true",
                        help="allow up to 96000 tokens and 360s per data task, still at most 12 calls")
    args = parser.parse_args()
    root, out, suite = args.data.resolve(), args.out.resolve(), args.suite
    rows = questions(root, suite)
    if args.phase == "inspect":
        out.mkdir(exist_ok=False, parents=True)
        checks = {}
        for uid, row in rows.items():
            try:
                prepare(root, suite, row)
                if suite == "agenticdatabench":
                    metric(row)
            except (Unsupported, ValueError, KeyError, SyntaxError, TypeError) as exc:
                checks[uid] = str(exc) if isinstance(exc, Unsupported) else type(exc).__name__
            else:
                checks[uid] = "input_admitted"
        write_json(out / "inputs.json", {"denominator": len(rows), "checks": checks})
        return
    if args.case not in rows:
        parser.error("a public --case identifier is required")
    row = rows[args.case]
    case = prepare(root, suite, row)
    if suite == "agenticdatabench":
        metric(row)
    record = out / "run.json"
    if args.phase == "solve":
        if not args.formal_gpt:
            parser.error("billable solve requires --formal-gpt")
        out.mkdir(exist_ok=False, parents=True)
        options = {"token_budget": 96000, "time_budget": 360} if args.extended_budget else {}
        result = await run_case(case, out / "product", max_calls=12, retries=0, url=None,
                                model_name=FORMAL_MODEL, formal_gpt=True, **options)
        result.update(suite=suite, case=args.case, denominator=1)
        write_json(record, result)
        if result["status"] != "delivered":
            raise RuntimeError("no verified delivery")
        if suite == "dacomp-da":
            uid = args.case
            dest = out / "agent_results" / FORMAL_MODEL / uid
            dest.mkdir(parents=True)
            (dest / f"{uid}.md").write_bytes((out / "product/report.md").read_bytes())
            write_json(dest / f"{uid}-traj.txt", result["tasks"])
        return
    if suite != "agenticdatabench":
        parser.error("DAComp reports require the upstream independent rubric and GSB judges")
    if any(os.getenv(key) for key in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY")):
        parser.error("grade without solver credentials")
    from .data_delivery import verified_query_ref

    result = json.loads(record.read_bytes())
    export = (result.get("receipt") or {}).get("export") or {}
    if (result["status"] != "delivered" or export.get("status", "exported") != "exported"
            or not result.get("tasks") or export.get("query_ref") != verified_query_ref(result["tasks"][-1])):
        raise ValueError("no verified CSV delivery to grade")
    data = (out / "product/output.csv").read_bytes()
    if (result["suite"] != suite or result["case"] != args.case
            or result["input_sha256"] != case.fingerprint()[0] or export.get("sha256") != digest(data)
            or result["model"] != FORMAL_MODEL or result["reasoning_effort"] != "low" or (out / "grade.json").exists()):
        raise ValueError("submission mismatch or already graded")
    write_json(out / "grade.json", {"case": args.case, "score": compare(root, row, data),
                                   "metric": "compare_csv", "archive": PIN, "sha256": digest(data)})


if __name__ == "__main__":
    asyncio.run(main())
