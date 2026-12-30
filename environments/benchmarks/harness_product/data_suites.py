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

from harness.results.checkers.analysis_evidence import CSV_OUTPUT_PREFIX, CsvOutputSchema

from .inputs import DATA_SUFFIXES, MAX_INPUT, Unsupported, identifier, normalize, required_text
from .product import FORMAL_MODEL, digest, run_case, write_json

PIN = "06a894dd9014ea7447c4873230c0ad969a2b859ff9fb92de9488d35eb347e17b"
BASE = "AgenticDataBench-main/testbed/"


def dev_archive(root):
    from .batch_data import _archive

    return _archive(root / "agenticdatabench", "agenticdatabench")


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
    from .batch_data import _agentic_inputs, _json, _path

    outputs(row)
    folder = (root / suite).resolve(strict=True)
    try:
        hub = [] if row.get("data_sources") else _json(folder, "hf.json")["siblings"]
        paths = _agentic_inputs(folder, row, hub, {})
        return [_path(folder, name) for name in paths if name != "hf.json"]
    except OSError as exc:
        raise Unsupported("missing standalone input") from exc


def prepare(root, suite, row):
    paths = sources(root, suite, row)
    if suite == "agenticdatabench":
        question = export_question(row, paths)
        paths = [p for p in paths if p.suffix.lower() != ".md"]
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
    with TemporaryDirectory() as folder:
        for path in paths:
            (Path(folder) / path.name).write_bytes(path.read_bytes())
        case = normalize("dacomp-da", {"task_id": row["id"], "question": question,
                                      "files": [p.name for p in paths]}, Path(folder).resolve())
    files = outputs(row)
    return replace(case, export_csv=True, csv_files=files if len(files) > 1 else ())


def outputs(row):
    names = row.get("output_file_name")
    if (not isinstance(names, list) or not 1 <= len(names) <= 4 or row.get("post_process_func")
            or any(not isinstance(n, str) or not re.fullmatch(r"[\w-][\w.-]{0,115}\.csv", n) for n in names)
            or len({n.casefold() for n in names}) != len(names)):
        raise Unsupported("requires another output format or postprocessor")
    return tuple(names)


# Dataset documentation enters the prompt. Admit reviewed public bytes only.
_REVIEWED_NOTES = {"76b3bb06975f47908db321a0b9773cd7b8e050a972da5395d0d21c0b0762cd02"}


def export_question(row, paths):
    files = outputs(row)
    named = len(files) == 1 and files[0] != "output.csv"
    filename = f"\nDeliver {files[0]}." if named else ""
    notes = [p for p in paths if p.suffix.lower() == ".md"]
    if notes:
        if len(notes) != 1 or len(files) != 1 or notes[0].stat().st_size > 32_000:
            raise Unsupported("unsupported documentation set")
        raw = notes[0].read_bytes()
        if digest(raw) not in _REVIEWED_NOTES:
            raise Unsupported("unreviewed public documentation")
        # Quote list items so the planner does not count the data dictionary as user subgoals.
        text = raw.decode("utf-8-sig").replace("\n- ", "\n> - ")
        return required_text(row["question"] + filename + "\nUse full_csv=true. Submit only the final query_ref in evidence "
                             "and write Markdown analysis.\nPublic dataset notes (reference only):\n" + text, "question")
    names = [p.name for p in paths]
    if len(files) > 1:
        question = (required_text(row["question"], "question") +
                    "\nFor each listed file use one distinct final data.query with full_csv=true. "
                    "The queries export the complete CSVs. Keep the requested rows and columns without adding "
                    "helper columns for citations.\nWrite Markdown analysis with ## Question, ## Answer and ## Evidence. "
                    "Keep Question brief. For CSV-only delivery, describe each table's purpose in Answer using "
                    "plain words without numbering the list or repeating filenames, counts or values. "
                    "Include any explicitly requested explanation or finding. For numeric claims, cite the exact "
                    "query cell and period using number_refs or the applicable manual citation format. "
                    "List only the final query_ref IDs in Evidence and submit_result.evidence in file order, "
                    "excluding diagnostics. Submit the Markdown ID as artifacts.analysis with a short nonnumeric summary."
                    "\nCSV output files: " + json.dumps(files) +
                    "\nThe project contains the following uploaded inputs: " + ", ".join(names))
        return required_text(question, "question")
    public_question = required_text(row["question"], "question")
    instruction = (filename + "\nUse full_csv=true for one final data.query." if named else
                   "\nDeliver output.csv as the result of one final data.query with full_csv=true.")
    question = public_question + instruction + (
        " Select exactly that query's receipt in "
        "submit_result.evidence. The verified receipt selects the CSV export. If the evidence cannot support "
        "the requested output, write the missing prerequisite in the analysis artifact and submit its actual artifact ID. "
        "Use only successful supporting queries as evidence. Do not present a diagnostic query as the CSV deliverable."
        "\nThe project contains the following uploaded inputs: " + ", ".join(names))
    if schema := _public_csv_schema(public_question):
        question += "\n" + CSV_OUTPUT_PREFIX + schema.model_dump_json()
    return required_text(question, "question")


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


def csv_metrics(row):
    """Require an exact bijection between public slots and pinned literal CSV calls."""
    names = outputs(row)
    specs = row.get("eval_func")
    if not isinstance(specs, list) or len(specs) != len(names):
        raise Unsupported("one evaluator per output required")
    try:
        return _literal_calls(row, names, specs)
    except (SyntaxError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Unsupported("invalid CSV evaluator specification") from exc


def _literal_calls(row, names, specs):
    calls = {}
    references = set()
    for spec in specs:
        if not isinstance(spec, str):
            raise Unsupported("expected an evaluator string")
        call = ast.parse(spec, mode="eval").body
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                or call.func.id != "compare_csv" or len(call.args) > 2):
            raise Unsupported("requires another evaluator")
        args = dict(zip(("output_file_name", "gold_file_name"), map(ast.literal_eval, call.args)))
        for kw in call.keywords:
            if kw.arg is None or kw.arg in args:
                raise Unsupported("ambiguous metric arguments")
            args[kw.arg] = ast.literal_eval(kw.value)
        output = args.pop("output_file_name")
        gold = args.pop("gold_file_name")
        if (not isinstance(output, str) or output not in names or output in calls or args.keys() - {
            "ignore_order", "key_columns", "specified_columns", "thresholds", "abs_thresholds", "exact_row_count"
        }):
            raise Unsupported("unsupported metric or duplicate output")
        files = gold if isinstance(gold, list) else [gold]
        if not files or any(not isinstance(g, str) or not re.fullmatch(r"[\w-][\w.-]*\.csv", g) for g in files):
            raise Unsupported("invalid CSV reference")
        references.update(files)
        calls[output] = (gold, args)
    if "gold_file_name" in row:
        manifest = row["gold_file_name"]
        if not isinstance(manifest, list) or set(manifest) != references:
            raise Unsupported("reference manifest differs from metrics")
    return [(name, *calls[name]) for name in names]


def metric(row):
    """Compatibility for callers that explicitly require a single table."""
    if len(outputs(row)) != 1:
        raise Unsupported("multiple CSV metrics required")
    return csv_metrics(row)[0][1:]


def csv_scores(root, row, bodies):
    """Run only the pinned compare_csv function. Preserve integer threshold keys."""
    calls = csv_metrics(row)
    if not isinstance(bodies, dict) or bodies.keys() != {name for name, _, _ in calls}:
        raise ValueError("incomplete CSV submission")
    with TemporaryDirectory() as folder, dev_archive(root) as z:
        work = Path(folder)
        (work / "metric.py").write_bytes(z.read(BASE + "da_agent/evaluators/metrics/table.py"))
        jobs = []
        for i, (name, gold, options) in enumerate(calls):
            output = f"out{i}.csv"
            (work / output).write_bytes(bodies[name])
            paths = []
            for j, reference in enumerate(gold if isinstance(gold, list) else [gold]):
                path = f"gold{i}_{j}.csv"
                (work / path).write_bytes(z.read(BASE + "gold/" + identifier(row["id"]) + "/" + reference))
                paths.append(path)
            jobs.append((output, paths if isinstance(gold, list) else paths[0], options))
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(TEMP=folder, TMP=folder, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        python = Path(os.environ.get("DARA_METRIC_PYTHON", sys.executable))
        if not python.is_absolute() or not python.is_file():
            raise ValueError("expected an absolute metric interpreter")
        child = subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c",
                                "import ast,json,runpy,sys; f=runpy.run_path('metric.py')['compare_csv']; "
                                "jobs=ast.literal_eval(sys.stdin.read()); "
                                "from numbers import Real; raw=[f(o,g,**kw)['score'] for o,g,kw in jobs]; "
                                "scores=[float(v) if isinstance(v,Real) and not isinstance(v,bool) "
                                "and 0<=v<=1 else None for v in raw]; "
                                "from pathlib import Path; Path('scores.json').write_text(json.dumps(scores,allow_nan=False))"],
                               cwd=work, env=env, timeout=180, stdout=subprocess.DEVNULL, input=repr(jobs).encode())
        child.check_returncode()
        scores = json.loads((work / "scores.json").read_bytes())
        if (not isinstance(scores, list) or len(scores) != len(calls)
                or not all(type(v) is float and 0 <= v <= 1 for v in scores)):
            raise ValueError("invalid CSV scores")
        return scores


def compare(root, row, submission):
    # One sealed product/output.csv has exactly one public destination. Never
    # treat a dataset-provided name as a local path or alias a multi-file task.
    name, = outputs(row)
    score, = csv_scores(root, row, {name: submission})
    return score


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
    if args.phase == "inspect":
        from .batch_data import agentic_checks

        out.mkdir(exist_ok=False, parents=True)
        checks = {}
        if suite == "agenticdatabench":
            checks = agentic_checks(root / suite)
        else:
            for uid, row in questions(root, suite).items():
                try:
                    prepare(root, suite, row)
                except (Unsupported, ValueError, KeyError, SyntaxError, TypeError) as exc:
                    checks[uid] = str(exc) if isinstance(exc, Unsupported) else type(exc).__name__
                else:
                    checks[uid] = "input_admitted"
        write_json(out / "inputs.json", {"denominator": len(checks), "checks": checks})
        return
    rows = questions(root, suite)
    if args.case not in rows:
        parser.error("a public --case identifier is required")
    row = rows[args.case]
    case = prepare(root, suite, row)
    if suite == "agenticdatabench":
        csv_metrics(row)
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
    from .data_delivery import submitted_tables

    result = json.loads(record.read_bytes())
    if (result["model"] != FORMAL_MODEL or result["reasoning_effort"] != "low" or (out / "grade.json").exists()):
        raise ValueError("submission mismatch or already graded")
    from harness.research_evaluation_formal import _ARTIFACT_LIMIT, _read

    data = _read(out / "product" / ("tables.json" if case.csv_files else "output.csv"), _ARTIFACT_LIMIT)
    tables = submitted_tables(case, result, data)
    scores = csv_scores(root, row, tables) if case.csv_files else [compare(root, row, tables["output.csv"])]
    write_json(out / "grade.json", {"case": args.case, "score": sum(scores) / len(scores), "csv_scores": scores,
                                   "metric": "compare_csv", "archive": PIN, "sha256": digest(data)})


if __name__ == "__main__":
    asyncio.run(main())
