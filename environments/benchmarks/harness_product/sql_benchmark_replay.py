"""Opt-in offline replay of archived Spider2 SQL and public BIRD material checks."""
import argparse
import ast
from collections import Counter
from contextlib import closing
import csv
from functools import lru_cache
from hashlib import file_digest, sha256
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic
from zipfile import ZipFile

from .native_data_components import _code


SPIDER_COMMIT = "cafb867313aab4e674652054198f383cf4018943"
SPIDER_EVALUATOR_SHA = "e93624e4ffa00e51c67bdee1d9e42b534630087cb453270c0dedc0c73e618480"
SPIDER_STANDARD_SHA = "5113ddaea6107492c08a898241a9f69ec99b03bc60d014e9f0b12ec59fa28970"
# Keep the original directory usable. Each added replay is a self-contained
# package, so a selection never stages another question's database or results.
SPIDER_REPLAYS = {
    "local028": ("replay", "Brazilian_E_Commerce.sqlite",
                 "96d1becb02714d76ef1a728d8ca0de33e52acead1668abd5f7d8a73a45f6d0f3",
                 "d2f237593dcc91052e830b346c74c2fc1f809de0e5b53143aa103efa3c7081db"),
    "local168": ("replay/local168", "city_legislation.sqlite",
                 "6a9714f9fe11676691c38bb6e2cd048ab877415d28c358a2647ff1b8b8bfe763",
                 "5b820de8bad57c8c394468a889995bd76de8fcd8bac0e877b60d28afd7a45994"),
}
CSV_LIMIT = 5 * 1024 * 1024
SQLITE_LIMIT = 256 * 1024 * 1024
_READ_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_UNSAFE_FUNCTIONS = {"load_extension", "fts3_tokenizer", "readfile", "writefile", "edit"}
_EXEC_RESULT_HELPERS = {
    "load_gold_csv", "compare_multi_pandas_table", "compare_pandas_table", "resolve_gold_paths",
    "evaluate_single_exec_result_instance",
}


def _jsonl(path):
    with path.open(encoding="utf-8-sig") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def bird_inventory(root: Path, dumps: Path) -> dict:
    """Read public files and dump paths without extracting SQL or starting a simulator."""
    tasks = root / "hf/bird_interact_data.jsonl"
    rows = _jsonl(tasks)
    databases = {Path(row["selected_database"]).name for row in rows}
    with ZipFile(dumps) as archive:
        sql = {member.filename for member in archive.infolist()
               if not member.is_dir() and member.filename.startswith("livesqlbench-base-lite-dumps/")}
    covered = []
    for db in sorted(databases):
        prefix = "livesqlbench-base-lite-dumps/"
        if f"{prefix}{db}_table_orders.txt" in sql and any(
            file.startswith(f"{prefix}{db}_template/") and file.endswith(".sql") for file in sql
        ):
            covered.append(db)
    return {
        "suite": "bird-interact-lite",
        "status": "materials_checked",
        "official_scored": False,
        "simulator_calls": 0,
        "tasks": len(rows),
        "categories": dict(Counter(row["category"] for row in rows)),
        "task_sha256": _digest(tasks),
        "dumps_sha256": _digest(dumps),
        "databases": len(databases),
        "with_public_schema": sum((root / "hf" / db / f"{db}_schema.txt").is_file() for db in databases),
        "with_dump_layout": covered,
        "with_solution_sql": sum(bool(row.get("sol_sql")) for row in rows),
        "with_executable_test_cases": sum(bool(row.get("test_cases")) for row in rows),
        "with_follow_up_test_cases": sum(isinstance(row.get("follow_up"), dict)
                                         and bool(row["follow_up"].get("test_cases")) for row in rows),
    }


def _archived_answer(root: Path):
    run = json.loads((root / "sample.json").read_bytes())
    if (run.get("suite") != "spider2" or run.get("evidence") != "product-evidence.json"
            or run.get("verified") is not True or not re.fullmatch(r"local\d+", run.get("task", ""))):
        raise ValueError("replay needs a verified archived Spider2-Lite SQLite sample")
    raw = (root / "sample/product-evidence.json").read_bytes()
    if sha256(raw).hexdigest() != run.get("submission_sha256"):
        raise ValueError("archived candidate digest does not match its receipt")
    submission = json.loads(raw)
    if submission.get("verified") is not True or not isinstance(submission.get("answer"), str):
        raise ValueError("archived sample lacks a verified candidate")
    if ("task_id" in submission or "dataset" in submission) and (
            submission.get("task_id") != run["task"] or submission.get("dataset") != "spider2"):
        raise ValueError("archived SQL belongs to another task")
    return run["task"], _code(submission["answer"], "sql"), run["submission_sha256"]


def _authorizer(action, first, second, db, _source):
    if (action not in _READ_ACTIONS or (action == sqlite3.SQLITE_READ and db != "main")
            or (action == sqlite3.SQLITE_FUNCTION and (second or "").lower() in _UNSAFE_FUNCTIONS)):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _sqlite_csv(snapshot: Path, sql: str) -> bytes:
    if len(sql.encode()) > 32_768:
        raise ValueError("SQLite candidate exceeds the SQL size limit")
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
        connection.set_authorizer(_authorizer)
        deadline = monotonic() + 8
        # A 100k-row calendar join can take 20M+ VM instructions in under a
        # second. Bound work separately from the unchanged wall-clock limit.
        ticks = iter(range(10_000))
        connection.set_progress_handler(lambda: next(ticks, None) is None or monotonic() > deadline, 4_000)
        result = connection.execute(sql)
        if result.description is None:
            raise ValueError("SQLite candidate did not produce a table")
        row = StringIO()
        writer = csv.writer(row, lineterminator="\n")
        body = bytearray()
        for index, values in enumerate(_result_rows(result)):
            if index > 10_000 or monotonic() > deadline:
                raise ValueError("SQLite replay exceeded its row or time limit")
            writer.writerow(values)
            body.extend(row.getvalue().encode())
            row.seek(0)
            row.truncate()
            if len(body) > CSV_LIMIT:
                raise ValueError("SQLite replay exceeded its CSV size limit")
    return bytes(body)


def _result_rows(result):
    yield [column[0] for column in result.description]
    yield from result


def _official_helpers(upstream: Path):
    source = upstream / "evaluate.py"
    if _digest(source) != SPIDER_EVALUATOR_SHA:
        raise ValueError("Spider2 evaluator does not match the pinned upstream revision")
    import pandas as pd

    module = ast.parse(source.read_bytes(), filename=source.name)
    helpers = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in _EXEC_RESULT_HELPERS]
    if {node.name for node in helpers} != _EXEC_RESULT_HELPERS:
        raise ValueError("Spider2 evaluator is missing expected execution-result helpers")
    scope = {"pd": pd, "os": os, "Path": Path, "math": math, "re": re, "lru_cache": lru_cache}
    exec(compile(ast.Module(body=helpers, type_ignores=[]), source.name, "exec"), scope)
    return scope


def spider_compare(case: str, candidate: bytes, upstream: Path) -> dict:
    if not re.fullmatch(r"[a-z][a-z0-9_]+", case) or len(candidate) > CSV_LIMIT:
        raise ValueError("invalid Spider2 case or candidate size")
    standard_path = upstream / "gold/spider2lite_eval.jsonl"
    if _digest(standard_path) != SPIDER_STANDARD_SHA:
        raise ValueError("Spider2 settings do not match the pinned upstream revision")
    standard = {row["instance_id"]: row for row in _jsonl(standard_path)}
    if case not in standard:
        raise ValueError("case is absent from the pinned evaluation settings")
    helpers = _official_helpers(upstream)
    gold = upstream / "gold/exec_result"
    paths, _ = helpers["resolve_gold_paths"](case, gold)
    if not paths or any(not path.is_file() or path.stat().st_size > CSV_LIMIT
                        or path.resolve().parent != gold.resolve() for path in paths):
        raise ValueError("pinned Spider2 gold results are missing or out of bounds")
    manifest = json.loads((upstream / "gold-sha256.json").read_bytes())
    digests = {path.name: _digest(path) for path in paths}
    if manifest.get("revision") != SPIDER_COMMIT or manifest.get("cases", {}).get(case) != digests:
        raise ValueError("Spider2 gold files do not match the case's prepared upstream manifest")
    with TemporaryDirectory(prefix="spider-exec-result-") as temporary:
        directory = Path(temporary)
        (directory / f"{case}.csv").write_bytes(candidate)
        result = helpers["evaluate_single_exec_result_instance"](case, standard, directory, gold)
    if result.get("error_info") is not None and result["error_info"] != "Result Error":
        raise ValueError("upstream execution-result comparison could not be completed")
    return {
        "case": case,
        "scope": "offline_exec_result_comparison",
        "upstream_revision": SPIDER_COMMIT,
        "upstream_metric_executed": True,
        "comparison_passed": result["score"] == 1,
        "candidate_csv_sha256": sha256(candidate).hexdigest(),
        "gold_sha256": digests,
        "official_submission": False,
    }


def spider_replay(bank_root: Path, archived: Path, database: Path, database_sha: str, upstream: Path) -> dict:
    case, sql, archived_sha = _archived_answer(archived)
    database_name, = (row["db"] for row in _jsonl(bank_root / "spider2-lite.jsonl") if row["instance_id"] == case)
    if database.name != f"{database_name}.sqlite":
        raise ValueError("database name does not match the archived task")
    with TemporaryDirectory(prefix="spider-db-replay-") as temporary:
        snapshot = Path(temporary).resolve() / "benchmark.sqlite"
        with database.open("rb") as source:
            remaining = os.fstat(source.fileno()).st_size
            if not 0 < remaining <= SQLITE_LIMIT:
                raise ValueError("benchmark SQLite database exceeds the snapshot limit")
            with snapshot.open("wb") as destination:
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("benchmark SQLite file changed while being copied")
                    destination.write(chunk)
                    remaining -= len(chunk)
        if snapshot.stat().st_size > SQLITE_LIMIT or _digest(snapshot) != database_sha:
            raise ValueError("SQLite snapshot does not match the prepared public benchmark file")
        table = _sqlite_csv(snapshot, sql)
    return spider_compare(case, table, upstream) | {
        "suite": "spider2-lite",
        "source": "archived_verified_candidate",
        "archived_submission_sha256": archived_sha,
        "database": database_name,
        "database_sha256": database_sha,
        "model_calls": 0,
    }


def evaluate_pinned_sample(folder: Path, output: Path, case="local028") -> bool:
    """Evaluate the managed SQLite sample only after its submission was sealed."""
    directory, database, database_hash, manifest_hash = SPIDER_REPLAYS[case]
    upstream = folder / directory
    if _digest(upstream / "gold-sha256.json") != manifest_hash:
        raise ValueError("unexpected SQLite reference set")
    record = spider_replay(folder, output, upstream / database, database_hash, upstream)
    if record["case"] != case:
        raise ValueError("SQLite replay belongs to another task")
    return record["comparison_passed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    bird = commands.add_parser("bird-inventory")
    for argument in ("root", "dumps"):
        bird.add_argument(argument, type=Path)
    spider = commands.add_parser("spider-replay")
    for argument in ("bank", "archived", "database", "upstream"):
        spider.add_argument(argument, type=Path)
    spider.add_argument("--database-sha256", required=True)
    sample = commands.add_parser("spider-csv")
    sample.add_argument("case")
    sample.add_argument("csv", type=Path)
    sample.add_argument("upstream", type=Path)
    args = parser.parse_args()
    if args.command == "bird-inventory":
        result = bird_inventory(args.root, args.dumps)
    elif args.command == "spider-csv":
        with args.csv.open("rb") as candidate:
            result = spider_compare(args.case, candidate.read(CSV_LIMIT + 1), args.upstream) | {"source": "supplied_csv"}
    else:
        result = spider_replay(args.bank, args.archived, args.database, args.database_sha256, args.upstream)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
