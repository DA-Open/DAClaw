"""Run DABstep through ordinary Dara analysis or validate a held-out submission locally."""
from argparse import ArgumentParser
import asyncio
import csv
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.csv as arrow_csv
import pyarrow.parquet as pq

from harness.contracts import Limits
from harness.dialogue_attachments import TABLE_LIMIT

from . import dabstep_submission as submission
from .extended_data import _DAB_SCORER, _dab_prompts, _data_root, _independent_judge, _rows, REVISIONS
from .native_data import _project, add_model_arguments, model_path, resolve_model_arguments
from .product import model_for, write_json


DEV = Path("hf/data/tasks/dev.jsonl")
CONTEXT = Path("hf/data/context")
SOURCES = ("payments.csv", "acquirer_countries.csv", "merchant_category_codes.csv", "fees.json",
           "merchant_data.json", "manual.md", "payments-readme.md")
LIMITS = Limits(max_model_calls=10, max_total_tokens=100_000, max_tool_calls=14, timeout_sec=180)


def _parquet(table):
    output = BytesIO()
    pq.write_table(table, output, compression="zstd")
    return output.getvalue()


def _payments(body):
    header = next(csv.reader([body.split(b"\n", 1)[0].decode("utf-8-sig")]))
    # Preserve identifiers, decimal spellings, leading zeros and empty fields.
    # Typed analyses can cast the relevant columns in ordinary SELECT queries.
    return arrow_csv.read_csv(BytesIO(body), convert_options=arrow_csv.ConvertOptions(
        column_types={name: pa.string() for name in header}, strings_can_be_null=False,
    ))


def _json_array(body):
    records = json.loads(body)
    if not isinstance(records, list) or not records or not all(isinstance(record, dict) for record in records):
        raise ValueError("DABstep JSON context must be a nonempty object array")
    names = dict.fromkeys(name for record in records for name in record)
    return pa.table({name: [record.get(name) for record in records] for name in names})


def _document(body):
    lines = body.decode("utf-8-sig").splitlines()
    return pa.table({"line_number": range(1, len(lines) + 1), "text": lines})


def _data_files(root):
    files, evidence = [], []
    for name in SOURCES:
        raw = (root / CONTEXT / name).read_bytes()
        digest = sha256(raw).hexdigest()
        receipt = json.loads((root / CONTEXT / (name + ".receipt.json")).read_bytes())
        if receipt["sha256"] != digest or receipt["size"] != len(raw):
            raise ValueError(f"DABstep context differs from its local source receipt: {name}")
        suffix = Path(name).suffix
        transform = {".json": _json_array, ".md": _document}.get(suffix)
        if name == "payments.csv":
            transform = _payments
        if transform is None:
            upload_name, body = name, raw
            rows = None
        else:
            table = transform(raw)
            upload_name, body = Path(name).stem + ".parquet", _parquet(table)
            rows = table.num_rows
        if not 0 < len(body) <= TABLE_LIMIT:
            raise ValueError(f"{upload_name} does not fit the normal project attachment limit")
        files.append((upload_name, body))
        evidence.append({"source": name, "source_sha256": digest, "source_bytes": len(raw), "upload": upload_name,
                         "upload_sha256": sha256(body).hexdigest(), "upload_bytes": len(body), "rows": rows})
    return files, evidence


def _prompts(root, *, heldout=False):
    rows = _dab_prompts(submission.heldout_rows(root) if heldout else _rows(root / DEV))
    keyed = {item.id: item for item in rows}
    if not keyed or len(keyed) != len(rows) or any(not case_id.isdecimal() for case_id in keyed):
        raise ValueError("invalid or duplicate DABstep task IDs")
    return keyed


def _select(root, ids):
    return _selected_tasks(_prompts(root), ids)


def _selected_tasks(tasks, ids):
    if not ids or len(ids) != len(set(ids)) or not set(ids) <= tasks.keys():
        raise ValueError("choose distinct task IDs from the selected DABstep split")
    return [tasks[case_id] for case_id in ids]


def _message(task):
    return (task.text.strip() + "\n\n" + task.format.strip() + "\n\n"
            "Use the selected project sources. The original payments CSV is supplied as Parquet with text columns. "
            "The guide and payments documentation are supplied as tables with line_number and text. "
            "Put the requested final answer by itself under the Answer heading, and retain the normal "
            "Dara query evidence separately.")


async def _judge(root, out, rows, prompts):
    predictions = out / "predictions.jsonl"
    target = out / "score.json"
    with predictions.open("x", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    await _independent_judge(str(Path(__file__).with_name("extended_data_grader.py")), str(root / _DAB_SCORER),
                             str(root / DEV), str(predictions), str(target), *(task.id for task in prompts))
    return json.loads(target.read_bytes())


async def _run(args):
    root = _data_root(args.data.resolve(), "dabstep")
    out = args.output.resolve()
    if args.command in {"assemble", "validate"}:
        tasks = submission.heldout_rows(root)
        out.mkdir(parents=True, exist_ok=False)
        result = (submission.assemble(args.run, tasks, out) if args.command == "assemble"
                  else submission.validate(args.predictions, tasks))
        write_json(out / "summary.json", result)
        return result

    heldout = getattr(args, "split", "dev") == "heldout"
    tasks = _prompts(root, heldout=heldout)
    cases = (_selected_tasks(tasks, args.task) if args.command == "solve" and not getattr(args, "all_tasks", False)
             else list(tasks.values()))
    uploads, provenance = _data_files(root)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / "context-receipt.json", provenance)
    write_json(out / "visible-inputs.json", [{"id": task.id, "message": _message(task)} for task in cases])
    scope = {"dataset": "dabstep", "split": "official-heldout" if heldout else "public-dev", "revision": REVISIONS["dabstep"],
             "selected": [task.id for task in cases], "benchmark_aggregate": False,
             "official_heldout_scored": False}
    if heldout:
        scope["task_manifest_sha256"] = submission.HELDOUT_SHA256
    if args.command == "inspect":
        result = {**scope, "status": "inputs_ready"}
        write_json(out / "summary.json", result)
        return result

    scope.update(path=model_path(args), model=args.model)
    write_json(out / "run.json", scope)
    predictions = []
    calls = 0
    for task in cases:
        with TemporaryDirectory(prefix="runtime-", dir=out) as temporary:
            async with model_for(args.model_url, args.model, LIMITS.max_model_calls, False,
                                 formal_gpt=args.formal_gpt) as model:
                product = await _project(Path(temporary).resolve(), model, _message(task), uploads, [], limits=LIMITS)
        calls += len(product["model_calls"])
        queried = any(step["tool"] == "data.query" and step["status"] == "succeeded"
                      for step in product["tool_results"])
        write_json(out / f"case-{task.id}.json", {"id": task.id, "successful_data_query": queried,
                                                  "source_task_sha256": submission.task_digest(task.text, task.format),
                                                  **product})
        if product["verified"] and queried:
            predictions.append({"task_id": task.id, "agent_answer": product["answer"]})
    if heldout:
        status = "generated" if len(predictions) == len(cases) else "generated_with_unverified_cases"
        score = None
    else:
        score = await _judge(root, out, predictions, cases)
        status = "scored" if len(predictions) == len(cases) else "scored_with_unverified_cases"
    result = {**scope, "status": status, "model_calls": calls,
              "product_verified_and_queried": len(predictions), "score": score}
    write_json(out / "summary.json", result)
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "solve", "assemble", "validate"):
        sub = actions.add_parser(command)
        sub.add_argument("--data", type=Path, required=True, help="Dara-Benchmarks root containing official/")
        sub.add_argument("--output", type=Path, required=True, help="new output directory")
        if command in {"inspect", "solve"}:
            sub.add_argument("--split", choices=("dev", "heldout"), default="dev")
        if command == "solve":
            cases = sub.add_mutually_exclusive_group(required=True)
            cases.add_argument("--task", action="append", help="task ID from the selected split, repeat for more cases")
            cases.add_argument("--all-tasks", action="store_true", help="explicitly generate every task in the selected split")
            add_model_arguments(sub)
        if command == "assemble":
            sub.add_argument("--run", type=Path, action="append", required=True, help="held-out solve directory")
        if command == "validate":
            sub.add_argument("--predictions", type=Path, required=True, help="held-out submission JSONL to check offline")
    args = parser.parse_args()
    if args.command == "solve":
        resolve_model_arguments(parser, args)
    result = asyncio.run(_run(args))
    displayed = {(key + "_count" if isinstance(value, list) and len(value) > 20 else key):
                 len(value) if isinstance(value, list) and len(value) > 20 else value
                 for key, value in result.items()}
    print(json.dumps(displayed, ensure_ascii=True, indent=2))
    return 0 if result["status"] in {"inputs_ready", "scored", "generated", "ready"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
