from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product.native_data import _control_model, _project, _solve_inputs
from environments.benchmarks.harness_product.native_data_grader import _dsbench_match
from environments.benchmarks.harness_product.native_data_inputs import inspect_cases


CANARY = "evaluator-only-answer-canary"


def _source(root, members):
    root.mkdir(exist_ok=True)
    with ZipFile(root / "source.zip", "w") as handle:
        handle.writestr("upstream/", b"")
        for path, content in members.items():
            handle.writestr("upstream/" + path, content)


def test_dsbench_resolves_real_question_files_without_answer_or_companion_code(tmp_path):
    index = {"id": "0001", "name": "Analysis", "url": "https://example.org/", "questions": ["question1"],
             "answers": [CANARY]}
    payload = BytesIO()
    with ZipFile(payload, "w") as handle:
        handle.writestr("data/0001/introduction.txt", "Public introduction")
        handle.writestr("data/0001/question1.txt", "How many entries are there?")
        handle.writestr("data/0001/input.xlsx", b"raw workbook")
        handle.writestr("data/0001/answer.ipynb", CANARY)
    _source(tmp_path, {"data_analysis/data.json": json.dumps(index), "data_analysis/data_old.zip": payload.getvalue(),
                       "data_modeling/data.json": b""})
    case, = inspect_cases("dsbench", tmp_path)
    files, visible = _solve_inputs(tmp_path, case)
    assert visible["question"] == "Public introduction\n\nHow many entries are there?"
    assert files == [("input.xlsx", b"raw workbook")]
    assert CANARY not in json.dumps(case.inventory())
    assert not case.ready
    assert case.details["excluded_companion_code"] == ["data/0001/answer.ipynb"]


def test_dataclaw_loader_keeps_workspace_and_prompt_but_excludes_judge_sections(tmp_path):
    _source(tmp_path, {"tasks/task_1.md": """---
id: task_1
category: industry
grading_type: llm_judge
gold_file: qa_gold/task_1.json
workspace_files: [{source: database/stat.csv, dest: database/stat.csv}]
---
## Prompt
What is the total?

## Expected Behavior
Compute the total.

## LLM Judge Rubric
""" + CANARY, "assets/qa_gold/task_1.json": CANARY, "assets/database/stat.csv": "amount\n8\n"})
    case, = inspect_cases("dataclawbench", tmp_path)
    assert case.prompt == "What is the total?"
    assert not case.ready and not case.missing
    assert case.inputs[0].path == "assets/database/stat.csv"
    assert CANARY not in json.dumps(case.inventory())


def test_dataagentbench_checks_lfs_and_selects_only_no_hint_description(tmp_path):
    path = "query_sales/query_dataset/sales.db"
    content = b"raw database data"
    digest = sha256(content).hexdigest()
    members = {
        "docs/data/queries.json": json.dumps([{"dataset": "sales", "queryId": "query1"}]),
        "query_sales/query1/query.json": json.dumps("  What is the total?\n"),
        "query_sales/query1/ground_truth.csv": CANARY,
        "query_sales/query1/validate.py": CANARY,
        "query_sales/db_description.txt": "The database records sales.\r\n",
        "query_sales/db_description_withhint.txt": CANARY,
        "query_sales/db_config.yaml": "db_clients: {sales: {db_type: sqlite, db_path: query_dataset/sales.db}}",
        path: f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(content)}\n",
    }
    _source(tmp_path, members)
    case, = inspect_cases("dataagentbench", tmp_path)
    assert not case.ready and "missing Git LFS" in case.missing[0]
    file = tmp_path / "lfs" / path
    file.parent.mkdir(parents=True)
    file.write_bytes(b"x" * len(content))
    case, = inspect_cases("dataagentbench", tmp_path)
    assert not case.ready and "SHA-256 differs" in case.missing[0]
    file.write_bytes(content)
    case, = inspect_cases("dataagentbench", tmp_path)
    files, visible = _solve_inputs(tmp_path, case)
    assert case.ready and case.split == "website"
    assert files == [("sales.sqlite", content)]
    assert visible["question"] == "  What is the total?\n\n\nThe database records sales.\r\n"
    assert CANARY not in json.dumps(visible)


def test_gaia_gated_paths_are_manifest_files_until_task_rows_exist(tmp_path):
    meta = tmp_path / "metadata.json"
    parquet = "2023/validation/metadata.parquet"
    attachment = "2023/validation/asset.xlsx"
    meta.write_text(json.dumps({"gated": "auto", "siblings": [{"rfilename": p} for p in (parquet, attachment)]}),
                    encoding="utf-8")
    entries = inspect_cases("gaia", tmp_path)
    assert len(entries) == 2 and all(case.details["record_kind"] == "hub_manifest_file" for case in entries)
    assert not any(case.prompt or case.ready for case in entries)

    import pyarrow as pa
    import pyarrow.parquet as pq

    (tmp_path / parquet).parent.mkdir(parents=True)
    pq.write_table(pa.table({"task_id": ["1"], "Question": ["Read the workbook."], "Level": [1],
                             "file_name": ["asset.xlsx"], "Final answer": [CANARY]}), tmp_path / parquet)
    case, = inspect_cases("gaia", tmp_path)
    assert case.details["record_kind"] == "task" and case.prompt == "Read the workbook."
    assert attachment in case.missing[0] and not case.ready
    assert CANARY not in json.dumps(case.inventory())


@pytest.mark.parametrize(("expected", "candidate", "correct"), [
    ("B", "100", True), ("B", "B.", True), ("B", "98", False), ("B", "98 or 100", False),
    (100, "100.00", True), (100, "100 or 200", False), ("multiple answers", "multiple answers", None),
])
def test_dsbench_deterministic_scoring(expected, candidate, correct):
    assert _dsbench_match(expected, candidate, "QUESTION 1 How much? a. 98 b. 100 c. 200") is correct


@pytest.mark.asyncio
async def test_scalar_control_delivers_query_value_with_daily_verification(tmp_path):
    files = [("input.csv", b"units\n3\n5\n")]
    sql = "SELECT SUM(units) AS answer FROM input_1"
    binding = []
    model = _control_model(binding, len(files), sql)
    model.canaries = (CANARY,)
    (tmp_path / "grader-reference.txt").write_text(CANARY, encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    evidence = await _project(runtime.resolve(), model, "How many units in total?", files, binding)
    assert evidence["verified"] and evidence["answer"] == "8"
    assert evidence["model_calls"] and not any(call["blocked_fixture_label"] for call in evidence["model_calls"])
    assert evidence["operator_query_csv"].splitlines() == ["period,answer", "full snapshot,8"]
    assert [step["tool"] for step in evidence["tool_results"]] == ["data.connect", "data.query", "artifacts.write"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_text", "expression", "expected"), [
    ("Return only the code of the warehouse with the most units.",
     "code AS answer FROM input_1 ORDER BY units DESC LIMIT 1", "QN"),
    ("Return only the mean inventory, to two decimal places.",
     "CAST(AVG(units) AS DECIMAL(12,2)) AS answer FROM input_1", "4.50"),
])
async def test_exact_analysis_answer_retains_query_evidence(tmp_path, request_text, expression, expected):
    binding = []
    model = _control_model(binding, 1, "SELECT " + expression)
    files = [("stock.csv", b"code,units\nXT,3\nQN,6\n")]
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    result = await _project(runtime.resolve(), model, request_text, files, binding)
    assert result["verified"] and result["answer"] == expected
    assert result["task"]["effective_capability"] == "data_analysis@4"
    assert result["operator_query_csv"].splitlines()[-1] == "full snapshot," + expected
    for context in model.adapter.calls:
        assert context.messages[1]["content"] == request_text
        assert "Only the Answer body is published" in context.messages[0]["content"]
