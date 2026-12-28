"""Spider2-Lite SQLite smoke set. The upstream evaluator runs intact inside Docker."""
import argparse
import ast
import asyncio
from hashlib import sha256
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from . import native_data_components as components
from . import sql_benchmark_replay as replay
from .official_data_sandbox import isolated, PYTHON

CASES = ("local028", "local168", "local029")
OUTPUT_FORMAT = "Return one SQLite query in a SQL code block."
_BANK = "4ba48916576fbd60311a2478c6d4550b5d8cf3fcbc512457ea493b5941ca009d"
_DATABASES = {
    "Brazilian_E_Commerce": ("96d1becb02714d76ef1a728d8ca0de33e52acead1668abd5f7d8a73a45f6d0f3",
                             "fcdbb1b2c7d77140444769f26522fca2784c823776e55aefd1496ac88f7832c6"),
    "city_legislation": ("6a9714f9fe11676691c38bb6e2cd048ab877415d28c358a2647ff1b8b8bfe763",
                         "bd404248a14b13df3af582ba56dcdd38ae56828c11a13a22f4fd86e2440c7742"),
}
_MANIFESTS = {"local028": "d2f237593dcc91052e830b346c74c2fc1f809de0e5b53143aa103efa3c7081db",
              "local168": "5b820de8bad57c8c394468a889995bd76de8fcd8bac0e877b60d28afd7a45994"}
_THIRD_GOLD = {"local029_a.csv": "13592cb212196327ddbf1e24612d8f5c9be767476537cac76098c8e6382a3d5a",
               "local029_b.csv": "0645e08079eeed5278713e295ec54f92db2c4a5c080c2ca19fc0d300c85b8bdd"}


def _check(path, digest):
    if replay._digest(path) != digest:
        raise ValueError(f"Unexpected Spider2 release file {path.name}")


def _copy(path, target, digest):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, target)
    _check(target, digest)


def stage(bank, assets, stage_root):
    """Only the returned message goes into the product session. No oracle tables."""
    suite = stage_root / "evaluation_suite"
    upstream = bank / "replay"
    _copy(bank / "spider2-lite.jsonl", stage_root / "spider2-lite.jsonl", _BANK)
    _copy(upstream / "evaluate.py", suite / "evaluate.py", replay.SPIDER_EVALUATOR_SHA)
    standard = Path("gold/spider2lite_eval.jsonl")
    _copy(upstream / standard, suite / standard, replay.SPIDER_STANDARD_SHA)
    rules = {r["instance_id"]: r for r in replay._jsonl(suite / standard)}
    inputs, checks = {}, {}
    for case in CASES:
        task, rows, ddl = components._spider_case(bank, case)
        db = task["db"]
        db_hash, ddl_hash = _DATABASES[db]
        if task.get("external_knowledge") or ddl != ddl_hash or not rows:
            raise ValueError("Missing external document or mismatched public schema")
        folder = upstream / case if case == "local168" else upstream
        db_target = stage_root / "resource/databases" / (db + ".sqlite")
        if not db_target.exists():
            _copy(folder / db_target.name, db_target, db_hash)
        gold = suite / "gold/exec_result"
        if case in _MANIFESTS:
            manifest = folder / "gold-sha256.json"
            _check(manifest, _MANIFESTS[case])
            release = json.loads(manifest.read_bytes())
            if release["revision"] != replay.SPIDER_COMMIT:
                raise ValueError("Mismatched Spider2 release")
            src, hashes = folder / "gold/exec_result", release["cases"][case]
        else:
            src, hashes = assets, _THIRD_GOLD
        for name, digest in hashes.items():
            _copy(src / name, gold / name, digest)
        inputs[case] = task["question"] + "\n\n" + "\n\n".join(sql for _, sql in rows)
        checks[case] = dict(db=db, db_sha256=db_hash, ddl_sha256=ddl, ddl_tables=len(rows),
                            oracle_tables=False, external_knowledge=None, rule=rules[case], gold_sha256=hashes)
    return inputs, checks


def coverage(stdout, submitted):
    found = re.findall(r"^(\{[^\n]+\})\s*\nFinal score: [^\n]+Total examples: (\d+)$", stdout, re.M)
    if len(found) != 1:
        raise ValueError("Missing native score and denominator")
    scores = ast.literal_eval(found[0][0])
    if (set(scores) != set(submitted) or not set(scores) <= set(CASES)
            or int(found[0][1]) != len(submitted) or not set(scores.values()) <= {0, 1}):
        raise ValueError("Native grader omitted or added submissions")
    if re.search(r"compare against .* failed|unable to open database|database disk image is malformed", stdout, re.I):
        raise ValueError("Native evaluator infrastructure error")
    return dict(expected=list(CASES), submitted=sorted(submitted), graded=sorted(scores),
                missing=sorted(set(CASES) - set(scores)), scores=scores,
                correct=sum(scores.values()), native_denominator=len(scores), expected_denominator=len(CASES))


def inventory(stage_root):
    tasks = replay._jsonl(stage_root / "spider2-lite.jsonl")
    standards = replay._jsonl(stage_root / "evaluation_suite/gold/spider2lite_eval.jsonl")
    ids = [r["instance_id"] for r in tasks]
    if len(set(ids)) != len(ids) or sorted(ids) != sorted(r["instance_id"] for r in standards):
        raise ValueError("Task and evaluation coverage disagree")
    prefixes = Counter(re.match("[a-z]+", name)[0] for name in ids)
    local = [r for r in tasks if r["instance_id"].startswith("local")]
    backed = [r for r in local if (stage_root / "resource/databases" / (r["db"] + ".sqlite")).is_file()]
    return dict(total=len(ids), prefixes=dict(prefixes), sql_routes={"local": "SQLite",
                "bq": "BigQuery", "ga": "BigQuery", "sf": "requires external execution + exec_result"},
                sqlite_databases=len({r["db"] for r in local}), sqlite_db_backed=len(backed),
                backed_requiring_documents=[r["instance_id"] for r in backed if r.get("external_knowledge")],
                pinned_complete=list(CASES), cloud_invocations=0)


def evaluate(stage_root, assets, answers, out, *, dual=False):
    if not answers or not set(answers) <= set(CASES):
        raise ValueError("Expected nonempty SQLite submissions from the fixed set")
    pred = stage_root / "pred"
    pred.mkdir()
    for case, answer in answers.items():
        (pred / f"{case}.sql").write_bytes(answer.encode())
    # The SQLite backup loop is page-oriented. Keep the original database bytes
    # in the disposable filesystem rather than issuing each read across WSL.
    script = f"""cp -R /source/. .
mv pred submissions
{PYTHON} evaluation_suite/evaluate.py --mode sql --gold_dir evaluation_suite/gold --result_dir submissions
for file in submissions_csv/*.csv; do if test -f "$file"; then sha256sum "$file"; fi; done
"""
    if dual:
        script += f"""echo DARA_CSV_REPLAY
{PYTHON} evaluation_suite/evaluate.py --mode exec_result --gold_dir evaluation_suite/gold --result_dir submissions_csv
"""
    raw = isolated(stage_root, assets / "linux311", script, seconds=480)
    (out / "native.log").write_text(raw, encoding="utf-8")
    sql, _, csv = raw.partition("DARA_CSV_REPLAY")
    result = coverage(sql, answers)
    if dual:
        csv_result = coverage(csv, answers)
        if result["scores"] != csv_result["scores"]:
            raise ValueError("Upstream SQLite and CSV replay disagree")
        result["exec_result_scores"] = csv_result["scores"]
    return result


async def solve(messages, out, *, output_format=None):
    from harness.contracts import Limits
    from . import paper_deepseek, product
    from .data_probes import _ask

    if os.environ.get("DARA_EVAL_FORMAL_KEY_ENV") != paper_deepseek.KEY:
        raise ValueError("Require the designated DeepSeek profile")
    answers = {}
    for case, message in messages.items():
        if len(message) > 8000:
            raise ValueError("Message would be truncated")
        with TemporaryDirectory() as runtime:
            limits = Limits(max_model_calls=1, max_total_tokens=100_000, max_tool_calls=1, timeout_sec=180)
            async with product.model_for(None, paper_deepseek.MODEL, 1, False, formal_gpt=True) as model:
                evidence = await _ask(Path(runtime), model, message, limits, output_format=output_format)
        if output_format:
            evidence["dara_output_format"] = output_format
        evidence.update(task_id=case, model=paper_deepseek.MODEL, prompt_sha256=sha256(message.encode()).hexdigest())
        product.write_json(out / f"{case}.json", evidence)
        if evidence["verified"] is True and evidence["answer"].strip():
            answers[case] = evidence["answer"]
    return answers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "archive", "negative", "solve", "rescore"])
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--archive", type=Path, action="append", default=[])
    parser.add_argument("--run", type=Path)
    parser.add_argument("--dual", action="store_true", help="Require native SQL and CSV grades to agree")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(dir=args.assets) as tmp:
        root = Path(tmp)
        inputs, checks = stage(args.bank, args.assets, root)
        (args.out / "visible.json").write_text(json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8")
        report = dict(revision=replay.SPIDER_COMMIT, checks=checks, action=args.action,
                      full_leaderboard=False, model_attempts=0, inventory=inventory(root))
        answers = {}
        if args.action == "archive":
            report["source_sha256"] = {}
            for folder in args.archive:
                case, sql, digest = replay._archived_answer(folder)
                if case in answers:
                    raise ValueError("Duplicate archive")
                answers[case] = sql
                report["source_sha256"][case] = digest
            if not answers:
                parser.error("archive requires --archive")
        elif args.action == "rescore":
            if args.run is None:
                parser.error("rescore requires --run")
            report["source_sha256"] = {}
            for case, prompt in inputs.items():
                raw = (args.run / f"{case}.json").read_bytes()
                row = json.loads(raw)
                if row["task_id"] != case or row["prompt_sha256"] != sha256(prompt.encode()).hexdigest():
                    raise ValueError("Submitted task does not match the visible prompt")
                if row["verified"] is True and row["answer"].strip():
                    answers[case] = row["answer"]
                    report["source_sha256"][case] = sha256(raw).hexdigest()
        elif args.action == "negative":
            answers = {CASES[0]: "SELECT 0 AS bad", CASES[1]: "SELECT FROM", CASES[2]: "SELECT 0 AS bad"}
        elif args.action == "solve":
            answers = asyncio.run(solve(inputs, args.out, output_format=OUTPUT_FORMAT))
            report["model_attempts"] = len(inputs)
        if answers:
            report.update(evaluate(root, args.assets, answers, args.out, dual=args.dual))
        elif args.action in {"solve", "rescore"}:
            report.update(expected=list(CASES), submitted=[], graded=[], missing=list(CASES))
        (args.out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(args.action, report.get("scores"), "missing", report.get("missing"))


if __name__ == "__main__":
    main()
