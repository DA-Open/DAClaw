"""AgenticDataBench admission and independent scoring of sealed Worker exports."""
import ast
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import batch_data, data_suites as ds, demo, product, sample_grade
from environments.benchmarks.harness_product.data_delivery import submitted_tables
from environments.benchmarks.harness_product.product import digest, run_case
from harness import research_evaluation_formal as formal
from harness.research_assessment import project
from harness.runtime.models import result_step, tool_step


SUITE = "agenticdatabench"
PAIR = dict(id="public_1", domain="public", question="Export the rows and totals.", data_sources=["public/sales.csv"],
            output_file_name=["by_row.csv", "summary.csv"], gold_file_name=["private_a.csv", "private_b.csv"],
            eval_func=["compare_csv('summary.csv','private_b.csv',thresholds={0:0.01})",
                       "compare_csv('by_row.csv','private_a.csv')"])


def bank(root, rows, monkeypatch, *, metric="raise AssertionError('not for solver')"):
    folder = root / SUITE
    source = folder / "hf/datasets/public"
    source.mkdir(parents=True)
    (source / "sales.csv").write_bytes(b"units\n7\n2\n")
    archive = folder / "source.zip"
    with ZipFile(archive, "w") as z:
        z.writestr(ds.BASE + "tasks/dev.jsonl", "\n".join(json.dumps(r) for r in rows))
        z.writestr(ds.BASE + "da_agent/evaluators/metrics/table.py", metric)
        for r in rows:
            for name in r.get("gold_file_name", []):
                z.writestr(ds.BASE + "gold/" + r["id"] + "/" + name, "hidden_reference")
    pin = digest(archive.read_bytes())
    monkeypatch.setattr(ds, "PIN", pin)
    monkeypatch.setitem(batch_data._PINS[SUITE], "source.zip", pin)
    return folder


def test_manifest_is_exact_and_sqlite_is_checked_before_selection(tmp_path, monkeypatch):
    db = dict(id="public_2", domain="public", question="Based on the stats.sqlite database, list rows.",
              output_file_name=["output.csv"], eval_func=["compare_csv('output.csv',['a.csv','b.csv'])"],
              gold_file_name=["a.csv", "b.csv"])
    folder = bank(tmp_path, [PAIR, db, db | dict(id="public_3", question="Look for a database.")], monkeypatch)
    path = folder / "hf/datasets/public/stats.sqlite"
    path.write_bytes(b"invalid")
    (folder / "hf.json").write_text(json.dumps({"siblings": [{"rfilename": "datasets/public/stats.sqlite"}]}))
    assert batch_data.discover(SUITE, folder).ids == ("public_1",)
    path.write_bytes(b"")
    connection = sqlite3.connect(path)
    connection.execute("create table t(n integer)")
    connection.close()
    idx = batch_data.discover(SUITE, folder)
    assert idx.ids == ("public_1", "public_2") and idx.total == 3
    assert batch_data.agentic_checks(folder) == {
        "public_1": "input_admitted", "public_2": "input_admitted", "public_3": "unavailable_input",
    }
    assert set(idx.inputs(["public_2"])) == {"source.zip", "hf.json", "hf/datasets/public/stats.sqlite"}
    assert ds.prepare(tmp_path, SUITE, db).data == (("stats.sqlite", path.read_bytes()),)
    assert ds.prepare(tmp_path, SUITE, PAIR).data[0][0] == "sales.csv"
    for path in ("../public/sales.csv", "datasets/other/sales.csv", "unlisted.csv"):
        with pytest.raises(ValueError):
            ds.prepare(tmp_path, SUITE, PAIR | {"data_sources": [path]})


@pytest.mark.parametrize("bad", [
    None, "compare_csv(", "compare_csv()", "compare_csv([], 'x.csv')",
    "other('summary.csv','private_b.csv')",
    "compare_csv('by_row.csv','private_b.csv')",
    "compare_csv('summary.csv','../private_b.csv')",
    "compare_csv('summary.csv','private_b.csv',ignore_order=run())",
    "compare_csv('summary.csv','private_b.csv',**dict())",
    "compare_csv('summary.csv','private_b.csv',gold_file_name='private_a.csv')",
])
def test_unsupported_or_ambiguous_grader_rejected(bad):
    with pytest.raises(ds.Unsupported):
        ds.csv_metrics(PAIR | {"eval_func": [bad, PAIR["eval_func"][1]]})


@pytest.mark.parametrize("manifest", [None, "a.csv", [["private_a.csv"], "private_b.csv"]])
def test_ambiguous_reference_manifest_is_unsupported(manifest):
    with pytest.raises(ds.Unsupported):
        ds.csv_metrics(PAIR | {"gold_file_name": manifest})


def test_isolated_metric_preserves_integer_thresholds_without_solver_access(tmp_path, monkeypatch):
    bank(tmp_path, [PAIR], monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    monkeypatch.delenv("DARA_METRIC_PYTHON", raising=False)

    def child(args, *, cwd, env, input, **kw):
        assert "-I" in args and "OPENAI_API_KEY" not in env and "PYTHONPATH" not in env
        jobs = ast.literal_eval(input.decode())
        assert jobs[1][2] == {"thresholds": {0: 0.01}}
        assert [Path(cwd, out).read_bytes() for out, _, _ in jobs] == [b"first", b"second"]
        Path(cwd, "scores.json").write_bytes(b"[1.0, 0.0]")
        return SimpleNamespace(stdout=b"diagnostic messages", check_returncode=lambda: None)

    monkeypatch.setattr(ds.subprocess, "run", child)
    assert ds.csv_scores(tmp_path, PAIR, {"summary.csv": b"second", "by_row.csv": b"first"}) == [1, 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["description", "cited", "uncited", "missing_both", "missing_submission"])
async def test_multi_csv_uses_final_verified_order_and_scores_all_slots(tmp_path, monkeypatch, mode):
    root = tmp_path / "official"
    row = PAIR
    if mode == "cited":
        row = PAIR | {"question": "Export rows and totals. Include period in the totals and state the overall total."}
    bank(root, [row], monkeypatch)
    case = ds.prepare(root, SUITE, row)
    assert case.message().startswith(row["question"])
    assert "without adding helper columns" in case.message()
    assert "explicitly requested explanation" in case.message()
    assert 'CSV output files: ["by_row.csv", "summary.csv"]' in case.message()
    assert all(word not in case.message() for word in ("private_", "hidden_reference", "thresholds", "compare_csv"))

    # Check the specific cause in memory. The persisted receipt redacts this error as unclassified.
    receipt = product._check_receipt
    slot_failures = []

    def observe(check):
        if check.id == "report_numbers" and check.status.value == "failed":
            slot_failures.append("one distinct full_csv query per listed CSV" in (check.detail or ""))
        return receipt(check)

    monkeypatch.setattr(product, "_check_receipt", observe)

    def refs(ctx):
        diagnostic, total, sales = re.findall(r"^query_ref: (\S+)", demo.tool_text(ctx), re.M)
        assert diagnostic not in (total, sales)
        return [sales, total]

    def write(ctx):
        answer = "The exports show the individual sales and the aggregate."
        args = {}
        if mode == "cited":
            answer = "Overall sales were {{sales}} units."
            args["number_refs"] = [dict(label="sales", query_ref=refs(ctx)[1], column="total", row=0, period="Overall")]
        elif mode == "uncited":
            answer = "Overall sales were 9 units."
        selected = refs(ctx)[:1] if mode == "missing_both" else refs(ctx)
        body = f"## Question\nExport.\n## Answer\n{answer}\n## Evidence\n" + "\n".join(selected)
        return tool_step(("artifacts.write", dict(name="analysis", media_type="text/markdown", content=body, **args)))

    def submit(ctx):
        ref = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", demo.tool_text(ctx))[-1]
        selected = refs(ctx)[:1] if mode.startswith("missing") else refs(ctx)
        return result_step("Ready.", {"analysis": ref}, selected)

    def steps(case, path):
        period = "'Overall' as period, " if mode == "cited" else ""
        return [tool_step(("data.connect", {"path": path, "name": "ledger"})),
                tool_step(("data.query", dict(sql="select count(*) as rows from ledger"))),
                tool_step(("data.query", dict(sql=f"select {period}sum(units) as total from ledger", full_csv=True))),
                tool_step(("data.query", dict(sql="select units from ledger order by units", full_csv=True))),
                write, submit]

    monkeypatch.setattr(demo, "analysis_steps", steps)
    out = tmp_path / "product"
    result = await run_case(case, out, max_calls=6, retries=0, url=None, model_name="scripted", token_budget=65000)
    if mode not in {"description", "cited"}:
        assert result["status"] != "delivered" and not (out / "tables.json").exists()
        checks = result["tasks"][-1]["verification"][-1]["checks"]
        failed = next(c for c in checks if c["id"] == "report_numbers" and c["status"] == "failed")
        if mode == "uncited":
            assert failed["reason"].startswith("uncited_number")
        else:
            assert slot_failures == [True]
        return
    assert result["status"] == "delivered", result.get("receipt")
    result.update(suite=SUITE, case=case.id)
    package = (out / "tables.json").read_bytes()
    expected = {"by_row.csv": b"units\n2\n7\n", "summary.csv": b"total\n9\n"}
    if mode == "cited":
        expected["summary.csv"] = b"period,total\nOverall,9\n"
    assert submitted_tables(case, result, package) == expected

    def score(root, row, bodies):
        assert bodies == expected
        return [1.0, 0.0]

    monkeypatch.setattr(ds, "csv_scores", score)
    metrics = {}
    passed = await sample_grade.assess(SUITE, tmp_path, package, tmp_path, metrics, case_id=case.id, delivery=result)
    assert passed is False
    binding = dict(suite=SUITE, task=case.id, submission_sha256=digest(package))
    output = binding.copy()
    project(output, dict(binding, passed=passed, **metrics))
    assert output["grading"] == "failed" and "0.5" in output["assessment"]["detail"]
    with pytest.raises(ValueError):
        project(binding.copy(), dict(binding, passed=True, **metrics))
    for change in ("swap", "missing", "tamper", "repeat", "wrong_task", "malformed", "missing_csv"):
        doc = json.loads(package)
        tables = doc["tables"]
        if change == "swap":
            tables.reverse()
        elif change == "missing":
            tables.pop()
        elif change == "repeat":
            tables[1] = tables[0]
        elif change == "malformed":
            tables[0] = None
        elif change == "missing_csv":
            tables[0].pop("csv")
        elif change == "wrong_task":
            doc["case"] = "other"
        else:
            tables[1]["csv"] = "total\n10\n"
        body = json.dumps(doc).encode()
        result["receipt"]["export"]["sha256"] = digest(body)
        with pytest.raises(ValueError):
            submitted_tables(case, result, body)


def test_single_public_destination_is_preserved_through_admission(tmp_path, monkeypatch):
    from harness.results.checkers.analysis_artifacts import csv_requirements

    single = PAIR | {"output_file_name": ["orders.csv"], "gold_file_name": ["private.csv"],
                     "eval_func": ["compare_csv('orders.csv','private.csv')"]}
    folder = bank(tmp_path, [single], monkeypatch)
    assert batch_data.discover(SUITE, folder).ids == (single["id"],)
    case = ds.prepare(tmp_path, SUITE, single)
    assert case.export_csv and not case.csv_files
    assert "orders.csv" in case.message() and "output.csv" not in case.message()
    assert "private.csv" not in case.message() and csv_requirements(case.message())[2]
    for invalid in ["../orders.csv", "orders.txt", "unlisted.csv"]:
        with pytest.raises(ds.Unsupported):
            ds.csv_metrics(single | {"output_file_name": [invalid]})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["output.csv", "orders.csv"])
@pytest.mark.parametrize("cells,score", [(b"0\n0\n", 0.0), (b"1\n0\n", 0.5), (b"1\n1\n", 1.0)])
async def test_formal_single_csv_score_from_isolated_metric(tmp_path, monkeypatch, cells, score, name):
    # Synthetic metric only. Exercise the real subprocess, sealed receipt and public projection.
    monkeypatch.delenv("DARA_METRIC_PYTHON", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    row = dict(id="public_2", output_file_name=[name], gold_file_name=["ref.csv"],
               eval_func=[f"compare_csv('{name}','ref.csv')"])
    bank(tmp_path / "official", [row], monkeypatch, metric="""
from pathlib import Path
def compare_csv(output, reference):
    cells = Path(output).read_text().splitlines()[1:]
    return {"score": cells.count("1") / len(cells), "error": "private diagnostic"}
""")
    name = "product/output.csv"
    artifact = tmp_path / "sample" / name
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"flag\n" + cells)
    result = dict(suite=SUITE, task=row["id"], submission_sha256=digest(artifact.read_bytes()))
    (tmp_path / "sample.json").write_text(json.dumps(dict(result, evidence=name, verified=True)))
    runner = formal.FormalEvaluationRunner(environ={})
    monkeypatch.setattr(runner, "_csv_grader", lambda: {})

    async def grade(root, folder, stage, args, env):
        assert stage == "grade"
        await sample_grade.main(root, folder, SUITE, case_id=row["id"])
        return 0

    monkeypatch.setattr(runner, "_invoke", grade)
    await runner._assess(tmp_path, tmp_path, SUITE, result)
    report = json.loads((tmp_path / "assessment.json").read_bytes())
    assert report["csv_scores"] == [score] and report["passed"] is (score == 1)
    assert result["grading"] == ("passed" if score == 1 else "failed")
    assert str(score) in result["assessment"]["detail"]
    assert set(result["assessment"]) == {"kind", "outcome", "label", "detail"}
    assert "csv_scores" not in result and "private diagnostic" not in str((report, result))


def test_metric_does_not_coerce_bool_to_full_credit(tmp_path, monkeypatch):
    monkeypatch.delenv("DARA_METRIC_PYTHON", raising=False)
    bank(tmp_path, [PAIR], monkeypatch, metric="def compare_csv(*a, **kw): return {'score': True}")
    with pytest.raises(ValueError, match="invalid CSV scores"):
        ds.csv_scores(tmp_path, PAIR, {"by_row.csv": b"x", "summary.csv": b"y"})


@pytest.mark.parametrize("scores,passed", [
    ([True], True), ([False], False), ([float("nan")], False), ([float("inf")], False),
    ([-0.1], False), ([1.1], False), (["1"], True), ([], True), ([1.0] * 5, True),
    ([1.0], 1), ([0.0], None), ([0.99999999], True), ([1.0], False), ([1, True], True),
])
def test_reject_invalid_csv_verdict(scores, passed):
    binding = dict(suite=SUITE, task="public_2", submission_sha256="b" * 64)
    with pytest.raises(ValueError):
        project(binding.copy(), dict(binding, csv_scores=scores, passed=passed))


@pytest.mark.parametrize("changes", [
    {"suite": "other"}, {"task": "other"}, {"submission_sha256": "c" * 64},
    {"error": "private diagnostic"}, {"csv_scores": None},
])
def test_single_csv_score_requires_exact_binding_and_fields(changes):
    binding = dict(suite=SUITE, task="public_2", submission_sha256="b" * 64)
    result = binding.copy()
    with pytest.raises(ValueError):
        project(result, dict(binding, passed=False, csv_scores=[0.5]) | changes)
    assert result == binding


def test_legacy_single_csv_does_not_infer_zero_or_round_up_near_pass():
    binding = dict(suite=SUITE, task="public_2", submission_sha256="b" * 64)
    result = binding.copy()
    project(result, dict(binding, passed=False))
    assert result["assessment"]["detail"] == "上游单表比较。"
    project(result, dict(binding, passed=False, csv_scores=[0.99999999]))
    assert result["grading"] == "failed" and "0.99999999" in result["assessment"]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count,scores,ok", [
    (None, [1.0, 1.0], False), (None, [], False), (None, 1.0, False),
    (1, [1.0], False), (2, None, False), (2, [1.0], False), (2, [1.0, 1.0], True),
    (3, [1.0] * 3, True), (4, [1.0] * 4, True), (5, [1.0] * 5, False),
])
async def test_formal_grade_requires_all_table_scores(tmp_path, monkeypatch, count, scores, ok):
    runner = formal.FormalEvaluationRunner(environ={})
    monkeypatch.setattr(runner, "_csv_grader", lambda: {})
    name = "product/tables.json" if count is not None else "product/output.csv"
    artifact = tmp_path / "sample" / name
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(json.dumps({"tables": [{}] * count}).encode() if count is not None else b"flag\n1\n")
    (tmp_path / "sample.json").write_text(json.dumps({"evidence": name}))
    binding = dict(suite=SUITE, task=PAIR["id"], submission_sha256=digest(artifact.read_bytes()))

    async def grade(root, folder, stage, args, env):
        assert stage == "grade"
        report = dict(binding, passed=True, trial_sha256=formal._trial_digest(folder))
        if scores is not None:
            report["csv_scores"] = scores
        (folder / "assessment.json").write_text(json.dumps(report))
        return 0

    monkeypatch.setattr(runner, "_invoke", grade)
    result = binding.copy()
    if ok:
        await runner._assess(tmp_path, tmp_path, SUITE, result)
        assert result["grading"] == "passed" and result["assessment"]["kind"] == "task"
    else:
        with pytest.raises(ValueError, match="incomplete CSV assessment"):
            await runner._assess(tmp_path, tmp_path, SUITE, result)


def test_missing_reference_excluded_in_both_discovery_and_inspection(tmp_path, monkeypatch):
    row = PAIR.copy()
    del row["gold_file_name"]
    folder = bank(tmp_path, [row], monkeypatch)
    assert not batch_data.discover(SUITE, folder).ids
    assert batch_data.agentic_checks(folder) == {"public_1": "unavailable_reference"}
