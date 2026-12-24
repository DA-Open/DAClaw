"""Offline score components kept outside the model and Worker processes."""
import ast
from collections import Counter
from contextlib import contextmanager
import csv
from hashlib import file_digest, sha256
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3
import struct
import sys
from types import SimpleNamespace
import unittest
from zipfile import ZipFile
import zlib


PINS = {"datascibench": "226ea902817ecacc675ff27e14b7b32466d1ce1e85e532320ac2177794a9072e",
        "dataclawbench": "fd31fea188f444456378aefb932a6eabe0cefc188bfe87bfaf0f29b166243d9e"}
DATA_SCI_CASE = "bcb1089"
DATA_SCI_CASES = {
    DATA_SCI_CASE: {"tests": 10, "metrics": 2,
                    "metric_sha256": "61648fb62d66f6b4f247e4a37e95047c04482c2fb4c43458cf70317ae9eb06d8"},
    "bcb902": {"tests": 5, "metrics": 2,
               "metric_sha256": "96a3f37f7d97c7d8f4ba7499a5b3451ce2b70b959e1311e6f194052a8c2f5186"},
}


def _datasci_question(archive, case_id):
    prompt = json.loads(_archive_member(archive, f"data/{case_id}/prompt.json"))["prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("missing function prompt")
    return prompt + (
        "\nReturn only a Python code block containing one task_func definition without annotations, "
        "defaults or decorators. The restricted runner permits only these optional top-level imports: "
        "'import numpy as np' and 'from collections import Counter'. Omit unrelated imports. "
        "Available calls: sum, len, dict, int, float, Counter, isinstance, name.get and np.sum. "
        "Use simple assignments, for/if, indexing, lists, dicts, addition and comprehensions "
        "(list or generator). Comparisons support ==, != and in. No general method calls or I/O."
    )


def _archive_member(archive, name):
    prefix = archive.namelist()[0].split("/")[0] + "/"
    return archive.read(prefix + name)


def _zip_member(root, member):
    source = root / "source.zip"
    if source.is_file():
        with ZipFile(source) as archive:
            return _archive_member(archive, member)
    # The interrupted public repository ZIP can supply complete, CRC-checked
    # schema members that precede the truncation. It cannot stand in for a DB.
    partial = root / "source.zip.part"
    if not partial.is_file():
        raise FileNotFoundError(member)
    with partial.open("rb") as handle:
        limit = partial.stat().st_size
        while handle.tell() + 30 <= limit:
            header = handle.read(30)
            if header[:4] != b"PK\x03\x04":
                break
            _, _, flags, method, _, _, crc, packed, size, name_len, extra_len = struct.unpack("<4s5H3I2H", header)
            name = handle.read(name_len).decode("utf-8").partition("/")[2]
            handle.seek(extra_len, 1)
            if flags & 9 or handle.tell() + packed > limit:
                break
            if name != member:
                handle.seek(packed, 1)
                continue
            if method not in {0, 8} or size > 2_000_000 or packed > 2_000_000:
                raise ValueError("unsupported schema ZIP member")
            raw = handle.read(packed)
            if method == 8:
                decompressor = zlib.decompressobj(-15)
                raw = decompressor.decompress(raw, size + 1)
                if not decompressor.eof:
                    raise ValueError("incomplete schema ZIP member")
            if len(raw) != size or zlib.crc32(raw) != crc:
                raise ValueError("schema ZIP checksum mismatch")
            return raw
    raise FileNotFoundError(member)


def _spider_case(root, case_id):
    rows = [json.loads(line) for line in (root / "spider2-lite.jsonl").read_bytes().splitlines() if line.strip()]
    case, = (row for row in rows if row["instance_id"] == case_id)
    if not case_id.startswith("local"):
        raise ValueError("schema-only SQLite probe requires a local Spider2 Lite case")
    database = case["db"]
    if not re.fullmatch(r"[a-zA-Z0-9_\-]+", database):
        raise ValueError("unexpected SQLite database name")
    raw = _zip_member(root, f"spider2-lite/resource/databases/sqlite/{database}/DDL.csv")
    reader = csv.DictReader(StringIO(raw.decode("utf-8-sig")))
    if not {"table_name", "DDL"} <= set(reader.fieldnames or []):
        raise ValueError("unexpected Spider2 SQLite DDL columns")
    rows = [(row["table_name"], row["DDL"]) for row in reader if row["DDL"] and
            not row["table_name"].casefold().startswith("sqlite_")]
    return case, rows, sha256(raw).hexdigest()


def prepare(dataset, root, case_id):
    if dataset == "datascibench":
        if case_id not in DATA_SCI_CASES:
            return "isolated_function", "", {}, ["No isolated runner has been reviewed for this task."]
        with _checked_archive(root, dataset) as archive:
            return "isolated_function", _datasci_question(archive, case_id), {}, []

    try:
        case, rows, digest = _spider_case(root, case_id)
    except FileNotFoundError as exc:
        return "sqlite_schema_compilation", "", {}, [f"Official schema member not present: {exc}"]
    if case.get("external_knowledge"):
        return "sqlite_schema_compilation", "", {}, ["This case requires an external knowledge document."]
    context = "\n\n".join(ddl for _, ddl in rows)
    message = (case["question"] + "\n\nWrite one read-only SQLite SELECT query. There are no database rows in this turn. "
               "Return only a SQL code block using the supplied public schema.\n\n" + context)
    return "sqlite_schema_compilation", message, {"db": case["db"], "ddl_sha256": digest,
                                                    "ddl_tables": len(rows), "has_database_rows": False}, []


@contextmanager
def _checked_archive(root, dataset):
    with (root / "source.zip").open("rb") as handle:
        if file_digest(handle, "sha256").hexdigest() != PINS[dataset]:
            raise ValueError(f"unexpected {dataset} source archive bytes")
        handle.seek(0)
        with ZipFile(handle) as archive:
            yield archive


def _grade_dataclaw(root, case_id, answer):
    if not re.fullmatch(r"task_[0-9]+_[a-z0-9_]+", case_id):
        raise ValueError("invalid DataClaw task ID")
    with _checked_archive(root, "dataclawbench") as archive:
        task = _archive_member(archive, f"tasks/{case_id}.md").decode("utf-8-sig")
        reference, = re.findall(r"^gold_file:\s*(qa_gold/[a-z0-9_/]+\.json)\s*$", task, re.MULTILINE)
        expected = json.loads(_archive_member(archive, "assets/" + reference))["answer"]
    allowed = {"yes", "no", "no relevant data found"}
    if not isinstance(expected, str) or expected.casefold().strip() not in allowed:
        return {"method": "restricted_single_answer_match", "scored": False, "upstream_llm_judge": False}
    return {"method": "restricted_single_answer_match", "scored": True,
            "passed": answer.strip().casefold() == expected.strip().casefold(), "upstream_llm_judge": False}


def _code(answer, language):
    fenced = re.fullmatch(rf"\s*```(?:{language})?\s*\n(.*?)\n```\s*", answer, re.DOTALL | re.IGNORECASE)
    return fenced[1] if fenced else answer.strip()


def _grade_spider(root, case_id, answer):
    _, rows, _ = _spider_case(root, case_id)
    with sqlite3.connect(":memory:") as connection:
        # Only in-memory CREATE TABLE statements are allowed for the upstream DDL.
        # DDL is never executed with access to attached or on-disk databases.
        ddl_actions = {sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_READ,
                       sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_REINDEX}
        connection.set_authorizer(lambda op, *_: sqlite3.SQLITE_OK if op in ddl_actions else sqlite3.SQLITE_DENY)
        for _, ddl in rows:
            # The descriptive DDL sometimes leaves SQLite's INDEX keyword
            # unquoted when it is a column name.
            connection.execute(re.sub(r'(?im)^(\s*)(index)(?=\s+\w+)', r'\1"\2"', ddl))

        def readonly(op, arg1, arg2, *_):
            if op == sqlite3.SQLITE_FUNCTION and arg2 in {"load_extension", "readfile", "writefile"}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK if op in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
                                                sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE} else sqlite3.SQLITE_DENY

        connection.set_authorizer(readonly)
        try:
            connection.execute("EXPLAIN QUERY PLAN " + _code(answer, "sql")).fetchall()
        except sqlite3.Error as error:
            return {"compiled": False, "error": str(error), "database_rows_used": False, "official_scored": False}
    return {"compiled": True, "database_rows_used": False, "official_scored": False}


def _restricted_func(answer):
    tree = ast.parse(_code(answer, "python"))
    body = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if ast.unparse(node) not in {"import numpy as np", "from collections import Counter"}:
                raise ValueError("unexpected import in submitted function")
        else:
            body.append(node)
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef) or body[0].name != "task_func":
        raise ValueError("expected a single task_func declaration")
    allowed = (ast.FunctionDef, ast.arguments, ast.arg, ast.Assign, ast.AugAssign, ast.For, ast.If, ast.Expr,
               ast.Return, ast.Name, ast.Load, ast.Store, ast.Constant, ast.Call, ast.Attribute, ast.Subscript,
               ast.BinOp, ast.Add, ast.Tuple, ast.List, ast.Dict, ast.comprehension, ast.ListComp, ast.DictComp,
               ast.GeneratorExp, ast.IfExp, ast.UnaryOp, ast.USub, ast.Compare, ast.Eq, ast.NotEq, ast.In)
    builtins = {"sum": sum, "len": len, "dict": dict, "float": float, "int": int, "Counter": Counter,
                "isinstance": isinstance}
    # NumPy scalar normalization is a common part of returning ordinary Python numbers.
    # Permit only the type guard and the corresponding zero-argument conversion.
    scalar_attrs = set()
    for node in ast.walk(body[0]):
        if not isinstance(node, ast.IfExp):
            continue
        match node:
            case ast.IfExp(
                test=ast.Call(func=ast.Name(id="isinstance"), keywords=[], args=[
                    ast.Name(id=name), ast.Attribute(value=ast.Name(id="np"), attr="generic") as kind]),
                body=ast.Call(func=ast.Attribute(value=ast.Name(id=owner), attr="item") as method,
                              args=[], keywords=[]),
            ) if name == owner:
                scalar_attrs.update((kind, method))
    for node in ast.walk(body[0]):
        if not isinstance(node, allowed) or (node is not body[0] and isinstance(node, ast.FunctionDef)):
            raise ValueError(f"unexpected syntax in isolated function: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ValueError("private and special names not supported")
        if isinstance(node, ast.Attribute) and node not in scalar_attrs and not (isinstance(node.value, ast.Name) and
                (node.attr == "get" or (node.value.id == "np" and node.attr == "sum"))):
            raise ValueError("unexpected attribute in isolated function")
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Attribute) or
                isinstance(node.func, ast.Name) and node.func.id in builtins):
            raise ValueError("unexpected callable in isolated function")
    function = body[0]
    if (function.decorator_list or function.args.defaults or function.args.kw_defaults or function.returns or
            any(arg.annotation is not None for arg in ast.walk(function.args) if isinstance(arg, ast.arg))):
        raise ValueError("unexpected definition-time expression in isolated function")
    numpy = SimpleNamespace(sum=sum)
    if scalar_attrs:
        from numpy import generic
        numpy.generic = generic
    scope = {"__builtins__": builtins, "np": numpy}
    exec(compile(ast.Module(body=body, type_ignores=[]), "<candidate>", "exec"), scope)
    return scope["task_func"]


def _datasci_metric(root, case_id, *, question_sha256=None):
    if case_id not in DATA_SCI_CASES:
        raise ValueError("no approved code-task evaluator")
    import yaml

    with _checked_archive(root, "datascibench") as archive:
        if question_sha256 is not None:
            question = _datasci_question(archive, case_id)
            if sha256(question.encode()).hexdigest() != question_sha256:
                raise ValueError("unbound function prompt")
        raw = _archive_member(archive, f"metric/{case_id}/metric.yaml")
    if sha256(raw).hexdigest() != DATA_SCI_CASES[case_id]["metric_sha256"]:
        raise ValueError("unexpected DataSciBench metric bytes")
    return yaml.safe_load(raw)


def _grade_datasci(root, case_id, answer):
    # The legacy probe launches a local Python child, not the pinned container.
    if case_id != DATA_SCI_CASE:
        return {"upstream_metric_executed": False, "error": "requires isolated scoring"}
    return _measure_function(_datasci_metric(root, case_id), answer)


class _FunctionResult(unittest.TextTestResult):
    """Record tests that actually start, including failures and skips."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_ids = []

    def startTest(self, test):
        super().startTest(test)
        self.test_ids.append(f"{type(test).__name__}.{test._testMethodName}")


def _run_function_tests(test_class):
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_class)
    tests = unittest.TextTestRunner(stream=StringIO(), resultclass=_FunctionResult).run(suite)
    return {"tests": tests.testsRun, "test_ids": tests.test_ids, "test_skipped": len(tests.skipped),
            "test_failures": len(tests.failures), "test_errors": len(tests.errors),
            "expected_failures": len(tests.expectedFailures), "unexpected_successes": len(tests.unexpectedSuccesses)}


def _reference_checks(metric):
    """Independent copy, in the same isolated grading environment as the submission."""
    reference = {}
    exec(metric["ground_truth"], reference)
    scope = {"task_func": reference["task_func"]}
    exec(metric["testcase"], scope)
    tests = _run_function_tests(scope["TestCases"])
    data, = ast.parse(metric["data"]).body
    expected = reference["task_func"](*ast.literal_eval(data.value))
    scores = []
    for entry in metric["TMC-list"]:
        namespace = {}
        exec(entry["code"], namespace)
        measure, = (v for k, v in namespace.items() if k != "__builtins__")
        scores.append({"metric": entry["metric"], "passed": bool(measure(expected, expected))})
    return {"upstream_metric_executed": True, "metrics": scores, **tests}


def _measure_function(metric, answer):
    try:
        candidate = _restricted_func(answer)
    except (ValueError, SyntaxError) as error:
        return {"upstream_metric_executed": False, "error": str(error)}
    data, = ast.parse(metric["data"]).body
    args = ast.literal_eval(data.value)
    reference = {}
    exec(metric["ground_truth"], reference)
    expected = reference["task_func"](*args)
    try:
        output = candidate(*args)
        scores = []
        for entry in metric["TMC-list"]:
            scope = {}
            exec(entry["code"], scope)
            measure, = (value for name, value in scope.items() if name != "__builtins__")
            scores.append({"metric": entry["metric"], "passed": bool(measure(output, expected))})
        test_scope = {"task_func": candidate}
        exec(metric["testcase"], test_scope)
        tests = _run_function_tests(test_scope["TestCases"])
    except (TypeError, ValueError, KeyError, NameError, IndexError) as error:
        return {"upstream_metric_executed": False, "candidate_execution_error": type(error).__name__}
    return {"upstream_metric_executed": True, "metrics": scores, **tests}


def main():
    dataset, root, candidate, target = sys.argv[1:]
    row = json.loads(Path(candidate).read_bytes())
    judge = {"dataclawbench": _grade_dataclaw, "datascibench": _grade_datasci, "spider2": _grade_spider}[dataset]
    outcome = judge(Path(root), row["id"], row["answer"])
    with Path(target).open("x", encoding="utf-8") as handle:
        json.dump({"id": row["id"], "full_benchmark_scored": False, **outcome}, handle, indent=2)


if __name__ == "__main__":
    main()
