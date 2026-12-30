"""Run DABstep through ordinary Dara analysis or validate a held-out submission locally."""
from argparse import ArgumentParser
import asyncio
import csv
from hashlib import sha256
from io import BytesIO, TextIOWrapper
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.csv as arrow_csv
import pyarrow.parquet as pq

from harness.contracts import Limits
from harness.dialogue_attachments import TABLE_LIMIT
from harness.results.checkers.analysis_preview import PREVIEW_WIDTH

from . import dabstep_submission as submission
from .extended_data import _DAB_SCORER, _dab_prompts, _data_root, _independent_judge, _rows, REVISIONS
from .native_data import _project, add_model_arguments, model_path, resolve_model_arguments
from .product import model_for, write_json


DEV = Path("hf/data/tasks/dev.jsonl")
CONTEXT = Path("hf/data/context")
SOURCES = ("payments.csv", "acquirer_countries.csv", "merchant_category_codes.csv", "fees.json",
           "merchant_data.json", "manual.md", "payments-readme.md")
SOURCE_SHA256 = {
    "acquirer_countries.csv": "6744cf1962e4b5086342821e627f4557c32f06c3c58e8b0ff3b449dcc634f37f",
    "fees.json": "9a833666ae9be5a8e756dd1fe076c72e7c502d64161315ffa8fee9e5bf2599dc",
    "manual.md": "bb7f4ca6fdc759af1f480702b3a3b12e17e9293b0d38a1dbfbbc8ffc1e572d2c",
    "merchant_category_codes.csv": "83247d79f5ddcdd180e02f184b644f4912731942a2fc58d91f2a06b911d04b41",
    "merchant_data.json": "f158e834de27ee8407e99d9c32da690357981d2770958fd302a9bb79ced83581",
    "payments-readme.md": "8754b92d0b3127856ff72266ea482995d2a1f6a34d0a12732f7c26f527f2c4a5",
    "payments.csv": "5fbb26210a45427d7a6560cfab3a362a08e4067f27cd03695f211a51c47ffc25",
}
LIMITS = Limits(max_model_calls=10, max_total_tokens=100_000, max_tool_calls=14, timeout_sec=180)
# Dara's own public-dev safety cap. The upstream judge only consumes submitted answers.
DEV_LIMITS = Limits(max_model_calls=20, max_total_tokens=240_000, max_tool_calls=24, timeout_sec=600)


def _parquet(table):
    output = BytesIO()
    pq.write_table(table, output, compression="zstd")
    return output.getvalue()


def _payments(body):
    header = next(csv.reader([body.split(b"\n", 1)[0].decode("utf-8-sig")]))
    # Preserve identifiers, decimal spellings, leading zeros and empty fields.
    # Typed analyses can cast the relevant columns in ordinary SELECT queries.
    table = arrow_csv.read_csv(BytesIO(body), convert_options=arrow_csv.ConvertOptions(
        column_types={name: pa.string() for name in header}, strings_can_be_null=False,
    ))
    # An unnamed leading index makes automatic CSV detection lose *all*
    # column names. Keep the index values and every named field as supplied.
    if not header[0]:
        header[0] = "source_index"
        if len(set(header)) != len(header) or "" in header:
            raise ValueError("ambiguous CSV header")
        table = table.rename_columns(header)
    return table


def _json_array(body):
    records = json.loads(body)
    if not isinstance(records, list) or not records or not all(isinstance(record, dict) for record in records):
        raise ValueError("DABstep JSON context must be a nonempty object array")
    names = dict.fromkeys(name for record in records for name in record)
    return pa.table({name: [record.get(name) for record in records] for name in names})


def _document(body):
    lines = body.decode("utf-8-sig").splitlines()
    columns = {"line_number": range(1, len(lines) + 1), "text": lines}
    # Keep original searchable lines. SELECT * can also read long definitions
    # without repeated SUBSTR queries against clipped preview cells.
    parts = [_preview_parts(line) for line in lines]
    count = max(map(len, parts), default=0)
    if count > 1:
        for i in range(count):
            columns[f"part_{i+1}"] = [row[i] if i < len(row) else "" for row in parts]
    return pa.table(columns)


def _preview_parts(line):
    chunks = []
    start = width = 0
    for i, ch in enumerate(line):
        size = 2 if ch == "|" else 1  # Escaped by the data.query preview.
        if width + size > PREVIEW_WIDTH:
            chunks.append(line[start:i])
            start, width = i, 0
        width += size
    return [*chunks, line[start:]]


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
        if name == "payments.csv" or (suffix == ".csv" and raw.removeprefix(b"\xef\xbb\xbf").startswith(b",")):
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


def _check_public_dev(root, uploads):
    """Check pinned inputs independently of the upload receipts, before any model call."""
    from .batch_data import _PINS, _verify
    from itertools import zip_longest

    _verify(root, _PINS["dabstep"])
    if len(uploads) != len(SOURCES):
        raise ValueError("incomplete DABstep input set")
    checks = {}
    for source, (name, body) in zip(SOURCES, uploads, strict=True):
        original = (root / CONTEXT / source).read_bytes()
        if sha256(original).hexdigest() != SOURCE_SHA256[source]:
            raise ValueError(f"unexpected DABstep source: {source}")
        if name == source:
            equal = original == body
        else:
            if name != Path(source).stem + ".parquet":
                raise ValueError("unexpected DABstep attachment")
            table = pq.read_table(BytesIO(body))
            if source.endswith(".csv"):
                csv_rows = csv.reader(TextIOWrapper(BytesIO(original), encoding="utf-8-sig", newline=""))
                header = next(csv_rows)
                if not header[0]:
                    header[0] = "source_index"
                def converted():
                    for batch in table.to_batches(max_chunksize=4096):
                        yield from zip(*(column.to_pylist() for column in batch.columns), strict=True)
                equal = header == table.column_names and all(
                    row is not None and staged is not None and row == list(staged)
                    for row, staged in zip_longest(csv_rows, converted()))
            elif source.endswith(".json"):
                equal = json.loads(original) == table.to_pylist()
            elif source.endswith(".md"):
                lines = original.decode("utf-8-sig").splitlines()
                parts = [f"part_{n+1}" for n in range(table.num_columns - 2)]
                equal = (table.column_names == ["line_number", "text", *parts]
                         and table["line_number"].to_pylist() == list(range(1, len(lines) + 1))
                         and table["text"].to_pylist() == lines)
                for row in table.to_pylist() if equal else ():
                    visible = [row[col] for col in (parts or ["text"])]
                    if (not all(isinstance(v, str) and len(v.replace("|", "\\|")) <= PREVIEW_WIDTH
                                for v in visible) or "".join(visible) != row["text"]):
                        equal = False
                        break
            else:
                equal = False
        if not equal:
            raise ValueError(f"DABstep import changed content: {source}")
        checks[source] = sha256(body).hexdigest()
    return checks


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
    return task.text + "\n\n" + task.format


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
    strict = getattr(args, "official_dev", False)
    limits = DEV_LIMITS if strict else LIMITS
    if strict and heldout:
        raise ValueError("--official-dev requires the public development split")
    checked = _check_public_dev(root, uploads) if strict else None
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / "context-receipt.json", provenance)
    visible = [{"id": task.id, "message": _message(task)} for task in cases]
    write_json(out / "visible-inputs.json", visible)
    scope = {"dataset": "dabstep", "split": "official-heldout" if heldout else "public-dev", "revision": REVISIONS["dabstep"],
             "selected": [task.id for task in cases], "benchmark_aggregate": False,
             "official_heldout_scored": False}
    if strict:
        scope.update(checked_uploads=checked, task_manifest_sha256=sha256((root / DEV).read_bytes()).hexdigest())
    if heldout:
        scope["task_manifest_sha256"] = submission.HELDOUT_SHA256
    if args.command == "inspect":
        result = {**scope, "status": "inputs_ready"}
        write_json(out / "summary.json", result)
        return result

    scope.update(path=model_path(args), model=args.model, limits=limits.model_dump(mode="json"),
                 limits_origin="Dara solver")
    write_json(out / "run.json", scope)
    predictions = []
    verified_queries = 0
    calls = 0
    for task, request in zip(cases, visible, strict=True):
        with TemporaryDirectory(prefix="runtime-") as temporary:
            async with model_for(args.model_url, args.model, limits.max_model_calls, False,
                                 formal_gpt=args.formal_gpt,
                                 extended_analysis=strict and getattr(args, "deepseek", False)) as model:
                product = await _project(Path(temporary).resolve(), model, request["message"], uploads, [], limits=limits)
        calls += len(product["model_calls"])
        queried = any(step["tool"] == "data.query" and step["status"] == "succeeded"
                      for step in product["tool_results"])
        write_json(out / f"case-{task.id}.json", {"id": task.id, "successful_data_query": queried,
                                                  "source_task_sha256": submission.task_digest(task.text, task.format),
                                                  **product})
        verified_queries += int(product["verified"] and queried)
        # An eligible public-dev answer is not conditional on a particular tool choice.
        if product["verified"] and (strict or queried):
            predictions.append({"task_id": task.id, "agent_answer": product["answer"]})
    if heldout:
        status = "generated" if len(predictions) == len(cases) else "generated_with_unverified_cases"
        score = None
    else:
        if strict:
            from .batch_data import _PINS, _verify
            _verify(root, _PINS["dabstep"])
        score = await _judge(root, out, predictions, cases)
        if strict and (set(score["by_task"]) != set(scope["selected"]) or score["selected"] != len(cases)):
            raise ValueError("DABstep official score coverage mismatch")
        status = "scored" if len(predictions) == len(cases) else "scored_with_unverified_cases"
    result = {**scope, "status": status, "model_calls": calls,
              "product_verified_and_queried": verified_queries, "score": score}
    if strict:
        submitted = {p["task_id"] for p in predictions}
        result.update(submitted=len(submitted), missing=[t.id for t in cases if t.id not in submitted],
                      evaluated_predictions={uid: score["by_task"][uid] for uid in sorted(submitted)})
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
            sub.add_argument("--official-dev", action="store_true", help="verify full public inputs and score all delivered answers")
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
