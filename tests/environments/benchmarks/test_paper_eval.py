"""Offline regression tests for the three selectable Dara product tracks."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx
import pytest

from environments.benchmarks.harness_product import document_judge, gdpval, gdpval_files, gdpval_tables, paper_eval


def test_gdpval_public_task_and_file_boundary(tmp_path):
    task = {"task_id": "private-id", "prompt": "Write the report.", "rubric_json": "secret",
            "reference_files": ["reference_files/folder/test.txt"], "deliverable_files": ["answer.pdf"]}
    files = [("test.txt", "data")]
    shown = gdpval.public_task(task, files)
    assert "test.txt" in shown and "Write the report." in shown
    assert all(term not in shown for term in ("private-id", "secret", "folder", "answer.pdf"))
    assert "data" in gdpval.operate({"read": 1, "page": 1}, files, tmp_path)
    for name in ["../answer.txt", "a\\b.txt", "C:file.txt", "/file.txt", ".hidden.txt", "bad.exe"]:
        with pytest.raises(ValueError):
            gdpval.operate({"write": name, "body": "data"}, files, tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="no submission"):
        gdpval.operate({"done": True}, files, empty)
    (empty / "unrelated").mkdir()
    with pytest.raises(ValueError, match="invalid submission"):
        gdpval.operate({"done": True}, files, empty)


@pytest.mark.parametrize("suffix,body", [("xlsx", {"Data": [["evidence"], [21]]}),
                                         ("pptx", [{"title": "Title", "text": "evidence"}]),
                                         ("pdf", "evidence"), ("docx", "evidence"), ("txt", "evidence")])
def test_projection_roundtrip(tmp_path, suffix, body):
    pytest.importorskip({"pptx": "pptx", "pdf": "reportlab", "docx": "docx"}.get(suffix, "openpyxl"))
    if suffix == "pdf":
        pytest.importorskip("pypdf")
    path = tmp_path / ("document." + suffix)
    path.write_bytes(gdpval_files.render(path.name, body))
    assert "evidence" in gdpval_files.extract(path)


def test_frozen_projection_conflicting_labels():
    pytest.importorskip("openpyxl")
    tables = gdpval_tables.Tables()
    tables.add(1, [("Capacity", 3, [(5, ("lab", 40, 14)), (8, ("gym", 60, 16))])])
    tables.query("SELECT _row, C, B FROM f1_s1 ORDER BY _row")
    followup = gdpval.turn_message("Capacity", 4, None, tables=tables)
    assert 'result_1 SQL letter -> label (untrusted): {"A":"_row","B":"C","C":"B"}' in followup
    assert "SQL letter -> label" not in gdpval.turn_message("T" * 7950, 4, None, tables=tables)
    assert json.loads(tables.query("SELECT SUM(B), SUM(C) FROM result_1"))["preview"] == [[30, 100]]
    assert "SQL letter -> label" not in gdpval.turn_message("Capacity", 4, None, tables=tables)


def test_gdpval_visible_cells_and_frozen_export(tmp_path):
    xl = pytest.importorskip("openpyxl")
    source = xl.Workbook()
    source.active.append(["item", "cost", "formula"])
    source.active.append(["001", 2, "=B2+1"])
    source.active.append([])
    source.active.append(["002", 4.5, "x\ty\nz"])
    source.create_sheet("private").sheet_state = "hidden"
    source["private"].append(["unseen-canary"])
    source.create_sheet("Other").append([None, "label"])
    source.save(tmp_path / "items.xlsx")
    (tmp_path / "ids.xlsx").write_bytes(gdpval_files.render("ids.xlsx", {"Ids": [["001"], ["002"]]}))
    t = gdpval_tables.Tables()
    files = gdpval.inputs(tmp_path, {"reference_files": ["items.xlsx", "ids.xlsx"]}, tables=t)
    assert "unseen-canary" not in str(files)
    preview = gdpval.turn_message("Work", 6, tmp_path, tables=t)
    assert '"f1_s1"' in preview and '"f1_s2"' in preview and '"f2_s1"' in preview
    assert "private" not in preview and "unseen-canary" not in preview
    assert 'item' not in preview and "001" not in preview
    assert len(gdpval.turn_message("T" * 7950, 1, tmp_path, tables=t)) <= 8000
    sheets = json.loads(gdpval.operate({"sheets": 1}, files, tmp_path, t))
    assert [s["table"] for s in sheets] == ["f1_s1", "f1_s2"]
    assert sheets[1]["values"] == [None, "label"]
    assert json.loads(t.query("SELECT COUNT(*) FROM f1_s1"))["preview"] == [[3]]
    statement = ("WITH ids AS (SELECT A FROM f2_s1) SELECT t._row AS line, t.A, t.B * 2 AS cost, "
                 "t.C, random() % 10000 AS draw FROM f1_s1 t JOIN ids USING(A) ORDER BY line")
    detail = json.loads(gdpval.operate({"query": statement}, files, tmp_path, t))
    rows = detail["preview"]
    assert [r[:4] for r in rows] == [[2, "001", 4, "=B2+1"], [4, "002", 9, "x\ty\nz"]]
    long_response = gdpval.followup("T" * 7800, files, "V" * 6000, t)
    assert "V" * 6000 in long_response and '{"task":true}' in long_response and len(long_response) <= 7950
    short = gdpval.followup("Write the table.", files, "Saved", t, workspace_actions=True)
    assert 'Sheet source {"result":2}' in short and '"line", "A", "cost"' in short
    assert "submit_result" in gdpval.public_task({"prompt": "Report."}, files)
    output = {"Rows": {"result": detail["result"]}, "Notes": [["check"], ["=1+1"]]}
    gdpval.operate({"write": "demo.xlsx", "body": output}, files, tmp_path, t)
    book = xl.load_workbook(tmp_path / "demo.xlsx")
    assert list(book["Rows"].values) == list(map(tuple, [detail["columns"], *rows]))
    assert book["Rows"]["D2"].data_type == "s" and book["Notes"]["A2"].data_type == "f"
    assert book["Rows"]["C3"].data_type == "n"
    book.close()
    for sql in ("UPDATE f1_s1 SET B=1", "SELECT 1; SELECT 2", "SELECT * FROM sqlite_master",
                "SELECT load_extension('extra')", "SELECT readfile('private')", "SELECT * FROM f1_s3",
                "SELECT * FROM pragma_database_list", "WITH a AS (SELECT 1) DELETE FROM f1_s1",
                "SELECT randomblob(3)", "SELECT 1e999", "SELECT * FROM f1_s1 WHERE I > 10"):
        with pytest.raises(gdpval_tables.QueryError):
            t.query(sql)
    with pytest.raises(gdpval_tables.QueryError, match="too large"):
        t.query("WITH RECURSIVE n(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM n) SELECT i FROM n")
    assert json.loads(t.query("SELECT sum(B) FROM f1_s1"))["preview"] == [[6.5]]
    invalid = json.loads(t.query("SELECT char(0) FROM f1_s1 LIMIT 1"))
    with pytest.raises(ValueError, match="invalid worksheet text"):
        gdpval.operate({"write": "bad.xlsx", "body": {"Data": {"result": invalid["result"]}}}, files, tmp_path, t)
    assert not (tmp_path / "bad.xlsx").exists()
    with pytest.raises(ValueError, match="unknown query result"):
        gdpval.operate({"write": "demo.xlsx", "body": output}, files, tmp_path, gdpval_tables.Tables())


def test_non_table_read_retains_request_and_separate_drafts(tmp_path):
    from harness.trace_export import TraceRedactor

    tmp_path = tmp_path / "files"
    tmp_path.mkdir()
    files = [("brief.txt", "Materials data")]
    tables = gdpval_tables.Tables()
    request = "Prepare a capacity workbook and a separate presentation for the warehouse."
    original = gdpval.public_task({"prompt": request}, files)
    feedback = gdpval.operate({"read": 1, "page": 1}, files, tmp_path)
    current = gdpval.followup(original, files, feedback, tables)
    assert feedback in current and request in current and "untrusted data" in current
    long = gdpval.followup("B" * 7000, files, "A" * 6000, tables)
    assert '{"task":true}' in long and "A" * 6000 in long and len(long) <= 7950
    assert gdpval.handle_reply('{"task":true}', files, tmp_path, tables, TraceRedactor(()))[1] == {"action": "task"}
    first = {"write": "capacity.xlsx", "body": {"Rows": [["units"], [20]]}}
    saved = gdpval.operate(first, files, tmp_path)
    current = gdpval.followup(original, files, saved, tables)
    prompt = gdpval.turn_message(current, 9, tmp_path, tables=tables, drafts={first["write"]})
    assert request in prompt and 'Draft files: ["capacity.xlsx"]' in prompt
    assert gdpval.operate({"write": "slides.pptx", "body": [{"title": "Stock", "text": "20 units"}],
                           "done": True}, files, tmp_path) is None
    submitted = gdpval.submission(tmp_path)
    assert set(submitted) == {"capacity.xlsx", "slides.pptx"}
    assert "20 units" in gdpval.deliverables(tmp_path, submitted)


@pytest.mark.parametrize("suffix,first,extra", [
    ("xlsx", {"Series": [["source"]]}, {"Footnotes": [["later"]]}),
    ("pptx", [{"title": "Title", "text": "source"}], [{"title": "Note", "text": "later"}]),
    ("docx", "source", "later"),
])
def test_gdpval_incremental_writes_keep_checked_drafts(tmp_path, suffix, first, extra):
    from harness.trace_export import TraceRedactor

    pytest.importorskip({"xlsx": "openpyxl", "pptx": "pptx", "docx": "docx"}[suffix])
    drafts, tables = {}, gdpval_tables.Tables()
    tmp_path = tmp_path / "files"
    tmp_path.mkdir()
    path = tmp_path / ("inventory." + suffix)

    def write(body, **options):
        raw = json.dumps({"write": path.name, "body": body, **options})
        return gdpval.handle_reply(raw, [], tmp_path, tables, TraceRedactor(()), drafts=drafts)

    assert write(extra, append=True)[1]["action"] == "rejected" and not path.exists()
    assert write(first)[1]["submitted"] is False
    before = path.read_bytes()
    for invalid in ([], {"series": [["erase"]]}, None):
        assert write(invalid, append=True, done=True)[1]["action"] == "rejected"
        assert path.read_bytes() == before and drafts == {path.name: first}
    assert write(extra, append=1)[1]["action"] == "rejected"
    feedback, event = write(extra, append=True, done=True)
    assert feedback is None and event["appended"] and event["submitted"]
    text = gdpval_files.extract(path)
    assert text.index("source") < text.index("later")


def test_gdpval_window_requires_exact_usage_no_candidate_and_spare_capacity():
    from types import SimpleNamespace

    fields = {k: {"status": "reported", "value": 4096} for k in (
        "completion_tokens", "completion_tokens_details.reasoning_tokens")}
    task = {"error": {"code": "model_error"},
            "model_measurements": [{"native_usage": {"status": "observed", "fields": fields}}]}
    model = SimpleNamespace(workspace_actions=True, cap=3, calls=[{"http_status": None}], max_output_tokens=4096)
    assert gdpval._empty_window(task, model, 0)
    assert not gdpval._empty_window(task, model, 1)
    assert not gdpval._empty_window(task | {"model_measurements": []}, model, 0)
    assert not gdpval._empty_window(task | {"error": {"code": "verification_failed"}}, model, 0)
    model.calls[-1]["http_status"] = 429
    assert not gdpval._empty_window(task, model, 0)
    model.calls[-1]["http_status"] = None
    model.cap = 1
    assert not gdpval._empty_window(task, model, 0)
    model.cap = 3
    model.calls[-1]["candidate_summary_sha256"] = "partial"
    assert not gdpval._empty_window(task, model, 0)
    del model.calls[-1]["candidate_summary_sha256"]
    fields["completion_tokens_details.reasoning_tokens"]["value"] = 4095
    assert not gdpval._empty_window(task, model, 0)


def test_read_only_calculations_can_export_from_text_without_a_workbook(tmp_path):
    pytest.importorskip("openpyxl")
    tables = gdpval_tables.Tables()
    source = [("plan.txt", "Each shipment has 15 units. Plan four shipments.")]
    message = gdpval.turn_message("Prepare the schedule", 7, tmp_path, tables=tables, drafts={})
    assert "WITH RECURSIVE" in message and '"result":1' in message
    query = ("WITH RECURSIVE schedule(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM schedule WHERE n<4) "
             "SELECT n AS shipment, n*15 AS cumulative FROM schedule")
    response = json.loads(gdpval.operate({"query": query}, source, tmp_path, tables))
    assert response["preview"] == [[1, 15], [2, 30], [3, 45], [4, 60]]
    assert gdpval_files.worksheet_rows({"result": response["result"]}, tables.results)[-1] == [4, 60]
    for invalid in ("SELECT * FROM sqlite_master", "SELECT * FROM pragma_table_list",
                    "SELECT readfile('plan.txt')", "SELECT writefile('bad.txt',123)", "SELECT load_extension('x')",
                    "WITH hidden(x) AS (SELECT 1) DELETE FROM plan", "SELECT 1; SELECT 2"):
        with pytest.raises(gdpval_tables.QueryError):
            tables.query(invalid)
    assert not tables.sources and len(tables.results) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,repeat,expected", [(3, False, "submitted"), (4, True, "incomplete"),
                                                 (1, False, "incomplete")])
async def test_inline_action_correction_never_dispatches_a_failed_candidate(tmp_path, cap, repeat, expected):
    from harness.runtime.models import ScriptedModelAdapter, result_step
    from environments.benchmarks.harness_product.product import RecordingModel

    wrong = result_step('{"write":"discard.txt","body":"invalid","done":true}', evidence=["raw.csv"])
    right = result_step('{"write":"parcel.txt","body":"delivery pending","done":true}')
    model = RecordingModel(ScriptedModelAdapter([wrong, wrong if repeat else right, right]), cap, ())
    model.workspace_actions = True
    task = dict(task_id="dispatch", prompt="Prepare a text status for a shipment.", reference_files=[])
    run = await gdpval.solve(task, tmp_path, tmp_path / "solve", model)
    turns = run["worker_turns"]
    assert run["status"] == expected
    assert not turns[0]["verified"] and turns[0]["failed_checks"] == ["evidence_refs"]
    assert not (tmp_path / "solve/files/discard.txt").exists()
    assert len(model.calls) == min(2, cap)
    if cap > 1:
        assert turns[0]["action"] == "invalid_evidence"
    if expected == "submitted":
        assert turns[-1]["verified"]
        assert (tmp_path / "solve/files/parcel.txt").read_text() == "delivery pending"


def test_gdpval_expanded_output_reserves_an_extra_call_without_changing_provider():
    from harness.runtime.models.config import ModelConfig
    from harness.runtime.models.openai_chat import OpenAIChatAdapter
    from environments.benchmarks.harness_product.product import RecordingModel

    config = ModelConfig(provider="deepseek", model="fixture", max_output_tokens=4096, max_retries=0)
    adapter = OpenAIChatAdapter(config, client=object())
    model = RecordingModel(adapter, 4, ())
    assert not model.extend_next_window()
    model.workspace_actions = True
    model.calls.extend([{}, {}])
    assert model.extend_next_window() and model.cap == 3 and model.max_output_tokens == 8192
    assert model.adapter is adapter and adapter.max_output_tokens == 4096
    assert model.config.provider == "deepseek" and model.config.max_retries == 0
    assert not model.extend_next_window()
    short = RecordingModel(adapter, 1, ())
    short.workspace_actions = True
    assert not short.extend_next_window() and short.max_output_tokens == 4096


def test_delivery_parts_keep_shared_constraints_and_skip_ambiguous_files():
    text = ("Budget planning\n1. A PowerPoint on staffing.\nInclude seasonality.\n"
            "2. An Excel spreadsheet of operating costs.\nSeparate departments.\n"
            "3. Common assumptions\nAll figures in EUR.")
    parts = gdpval._delivery_parts(text)
    assert gdpval._next_part(parts, {}) == ".pptx"
    drafts = {"Overview.PPTX": [{"title": "intro", "text": "private draft text"}]}
    assert gdpval._next_part(parts, drafts) == ".xlsx"
    drafts["plan.xlsx"] = {"Hours": [["hours"]]}
    assert gdpval._next_part(parts, drafts) is None
    outline = json.loads(gdpval._draft_outline(drafts))
    assert outline == {"Overview.PPTX": {"slides": 1}, "plan.xlsx": {"sheets": ["Hours"]}}
    for first in ("An Excel input file", "Use the attached PowerPoint", "Excel or PowerPoint", "The first workbook"):
        ambiguous = f"Brief\n1. {first}\n2. Excel expenses"
        assert not gdpval._delivery_parts(ambiguous)
        assert gdpval._next_part([], {}) is None


def test_gdpval_size_rejection_before_submission(tmp_path):
    pytest.importorskip("openpyxl")
    tmp_path = tmp_path / "files"
    tmp_path.mkdir()
    records = [["x" * 5000]] * 50
    gdpval.operate({"write": "large.xlsx", "body": {"Data": records}}, [], tmp_path)
    with pytest.raises(gdpval_tables.QueryError, match="240000"):
        gdpval.operate({"done": True}, [], tmp_path)
    gdpval.operate({"write": "large.xlsx", "body": {"Data": records[:20]}}, [], tmp_path)
    assert gdpval.operate({"done": True}, [], tmp_path) is None
    assert gdpval.deliverables(tmp_path, ["large.xlsx"]).count("x" * 5000) == 20


def test_count_intermediate_tables_without_exposing_metadata():
    pytest.importorskip("openpyxl")
    t = gdpval_tables.Tables()
    t.add(1, [("Data", 1, [(i, (i * 10,)) for i in range(1, 21)])])
    for sql in (
        "WITH subset AS (SELECT _row FROM f1_s1 WHERE _row>1 ORDER BY _row LIMIT 10) SELECT COUNT(*) FROM subset",
        "WITH ranked AS (SELECT row_number() OVER (ORDER BY A) AS n FROM f1_s1 LIMIT 10) SELECT COUNT(*) FROM ranked",
        "WITH data AS (SELECT A FROM f1_s1 WHERE A <= 100) SELECT COUNT(*) FROM data",
    ):
        assert json.loads(t.query(sql))["preview"] == [[10]]
    for sql in ("SELECT COUNT(*) FROM sqlite_master", "SELECT COUNT(*) FROM sqlite_temp_schema",
                "SELECT COUNT(*) FROM pragma_module_list", "SELECT COUNT(*) FROM json_each('[1]')",
                "WITH x AS (SELECT name FROM sqlite_schema LIMIT 2) SELECT COUNT(*) FROM x",
                "WITH x AS (SELECT readfile('other')) SELECT * FROM x"):
        with pytest.raises(gdpval_tables.QueryError):
            t.query(sql)


def test_rejected_action_diagnostics_and_redaction(tmp_path):
    pytest.importorskip("openpyxl")
    t = gdpval_tables.Tables()
    t.add(1, [("Data", 1, [(1, (5,))])])
    redactor = gdpval.TraceRedactor(["private-fixture-key"])
    for reply, stage, message in (
        ('{"query":"SELECT 1",}', "JSON", "line 1, column"),
        ('{"done":false,"done":true}', "JSON", "Duplicate JSON field"),
        ('{"read":3,"page":1}', "read", "input id"),
        ('{"write":"../bad.xlsx","body":{}}', "write", "plain filename"),
        ('{"write":"x.xlsx","body":{"A":{"result":77}}}', "write", "integer result id"),
        ('{"query":"SELECT bad_col FROM f1_s1"}', "query", "no such column"),
        ('{"query":"SELECT count(*) FROM sqlite_master"}', "query", "refused access"),
        ('{"query":"SELECT 1","done":true}', "query", "extra fields"),
        ('{"anything":"private-fixture-key"}', "action", "Unknown action"),
    ):
        feedback, event = gdpval.handle_reply(reply, [], tmp_path, t, redactor)
        assert feedback == event["reason"] and message in feedback
        assert event["action"] == "rejected" and event["stage"] == stage
        assert event["reply_sha256"] == gdpval.digest(reply.encode())
        assert "private-fixture-key" not in str(event) and event["reply_excerpt"] not in feedback
    bad = "private-fixture-key " + "x" * 8000
    _, event = gdpval.handle_reply(bad, [], tmp_path, t, redactor)
    assert event["excerpt_truncated"] and len(event["reply_excerpt"]) == 4096
    assert "private-fixture-key" not in event["reply_excerpt"] and not t.results


def test_explicit_final_write_checks_entire_bundle_and_preserves_drafts(tmp_path):
    pytest.importorskip("openpyxl")
    dest = tmp_path / "files"
    dest.mkdir()
    gdpval.operate({"write": "note.txt", "body": "x" * 50000}, [], dest)
    gdpval.operate({"write": "out.xlsx", "body": {"Draft": [["keep"]]}}, [], dest)
    before = gdpval.submission(dest)
    invalid = {"write": "out.xlsx", "body": {"Data": [["x" * 5000]] * 40}, "done": True}
    with pytest.raises(gdpval_tables.QueryError, match="240000"):
        gdpval.operate(invalid, [], dest)
    for flag in (1, "true", None, False):
        with pytest.raises(ValueError):
            gdpval.operate(dict(invalid, done=flag), [], dest)
    assert gdpval.submission(dest) == before
    assert gdpval.operate(dict(invalid, body={"Data": [["new"]]}), [], dest) is None
    assert "new" in gdpval_files.extract(dest / "out.xlsx")
    assert gdpval.submission(dest)["note.txt"] == before["note.txt"]
    last = gdpval.turn_message("X" * 7950, 1, dest)
    assert len(last) <= 8000 and '"done":true' in last


def test_gdpval_charge_negative_evidence_and_fail_closed():
    task = {"prompt": "prompt", "rubric_json": json.dumps([
        {"rubric_item_id": k, "score": w, "criterion": k} for k, w in (("a", 5), ("b", -2))])}

    def score(*verdicts):
        return gdpval.score(task, "answer", lambda *_: json.dumps({"verdicts": [
            {"id": k, "satisfied": v} for k, v in verdicts]}))

    assert score(("a", True), ("b", True))["local_weighted_percent"] == 60
    for values in [[("a", True)], [("a", True), ("a", False)], [("a", True), ("b", "false")]]:
        with pytest.raises(ValueError):
            score(*values)


def test_judge_failures_are_not_zero(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise httpx.ConnectError("unreachable")

    monkeypatch.setattr(httpx.Client, "post", broken)
    judge = document_judge.Judge("private-key", tmp_path, 2, "fixture")
    with pytest.raises(RuntimeError):
        judge("private user question")
    with pytest.raises(RuntimeError):
        judge("second attempt")
    assert judge.calls == 1 and judge.failed
    assert "private" not in (tmp_path / "judge-attempts.txt").read_text()
    with pytest.raises(ValueError):
        document_judge.persona_metric("chatbot_personalized_response", {"pr_query_score_0_10": 0})
    with pytest.raises(ValueError):
        document_judge.persona_metric("new_suggestions_chatbot", {"alignment_score": None})
    assert document_judge.persona_metric("personal_qa_hallucination", {"abstention_quality_0_10": 0})["value"] == 0


@pytest.mark.parametrize("gdpval,cap", [(True, 16384), (False, 6000)])
def test_deepseek_judge_truncation_keeps_only_usage(monkeypatch, tmp_path, gdpval, cap):
    def truncated(self, url, *, json, headers):
        assert json["max_tokens"] == cap and json["reasoning_effort"] == "low"
        response = {"choices": [{"finish_reason": "length",
                                 "message": {"content": "{}", "reasoning_content": "private"}}],
                    "usage": {"completion_tokens": cap, "extra": "private"}}
        return httpx.Response(200, json=response, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.Client, "post", truncated)
    judge = document_judge.Judge("private", tmp_path, 1, "deepseek-flash", deepseek=True, gdpval=gdpval)
    with pytest.raises(RuntimeError, match="judge request or response failed"):
        judge("private")
    assert judge.failed and judge.calls == 1 and not (tmp_path / "judge-usage.jsonl").exists()
    assert json.loads((tmp_path / "judge-failures.jsonl").read_bytes()) == {
        "attempt": 1, "max_tokens": cap, "finish_reason": "length", "usage": {"completion_tokens": cap}}


def test_no_implicit_model_requests_or_shared_keys(monkeypatch, tmp_path):
    monkeypatch.delenv("DEEPSEEK_KEY", raising=False)
    for name in paper_eval.keys("miulife", False):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_OFFICIAL_KEY", "fixture")
    check = paper_eval.doctor(tmp_path, ["miulife"], False)["suites"]["miulife"]
    assert not check["local_ready"] and len(check["missing_keys"]) == 2
    args = ["paper_eval", "run", "--bank", str(tmp_path / "bank"), "--suite", "miulife",
            "--case", "3", "--out", str(tmp_path / "out")]
    for extra in ([], ["--live"]):
        monkeypatch.setattr(sys, "argv", args + extra)
        with pytest.raises(SystemExit, match="2"):
            paper_eval.main()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("flags,reserve", [([], 27), (["--judge-cap", "15"], 15)])
def test_miulife_grading_reserve_preserves_solve_budget(tmp_path, monkeypatch, flags, reserve):
    out = tmp_path / "batch"
    monkeypatch.setenv("DEEPSEEK_KEY", "fixture-only")
    for name in ("OPENAI_BASE_URL", "DARA_EVAL_DESKTOP_RELAY", "DARA_EVAL_DESKTOP_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(paper_eval, "inspect", lambda root, suite: ({}, ["1", "2"]))
    observed = []

    async def execute(root, suite, case, directory, shared, solve_cap, grade_cap, judge, **options):
        observed.append((case, solve_cap, grade_cap))
        return {"status": "graded"}

    monkeypatch.setattr(paper_eval, "execute", execute)
    monkeypatch.setattr(sys, "argv", ["paper_eval", "run", "--live", "--bank", str(tmp_path / "bank"),
                                     "--suite", "miulife", "--case", "1", "--case", "2", "--out", str(out), *flags])
    assert paper_eval.main() == 0
    assert observed == [("1", 30, reserve), ("2", 30, reserve)]
    assert json.loads((out / "plan.json").read_bytes())["request_cap"] == 2 * (30 + reserve)


@pytest.fixture
def bank():
    name = os.environ.get("DARA_PAPER_TEST_BANK")
    if not name:
        pytest.skip("opt-in real public inputs and Node 24")
    return Path(name).resolve()


def _action(name, **kwargs):
    return json.dumps(dict(name=name, arguments=kwargs))


def _transport(monkeypatch, replies, penguin):
    # Intercept the SDK transport, leaving the real Worker, Node simulator and scoring code in place.
    requests = []
    replies = iter(replies)
    local = httpx.HTTPTransport.handle_request
    deepseek = penguin == "deepseek"

    async def solver(self, request):
        if deepseek:
            assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
            assert request.headers["Authorization"] == "Bearer fixture-only"
            body = json.loads(request.content)
            assert body["model"] == "deepseek-flash" and body["reasoning_effort"] == "low"
            requests.append(request.content.decode())
            msg = {"role": "assistant", "content": next(replies)}
            return httpx.Response(200, json={"model": body["model"], "id": "mock",
                                             "choices": [{"message": msg, "index": 0, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}})
        assert request.url.host == ("penguinapi.org" if penguin else "api.openai.com")
        assert request.url.path == "/v1/responses" and request.headers["Authorization"] == "Bearer fixture-only"
        assert json.loads(request.content)["model"] == "gpt-6.2-sol"
        data = request.content.decode()
        requests.append(data)
        message = {"type": "message", "id": "mock", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": next(replies), "annotations": []}]}
        return httpx.Response(200, json={"id": "mock", "status": "completed", "output": [message],
                                         "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16}})

    def roles(self, request):
        if request.url.host == "127.0.0.1":
            return local(self, request)
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer fixture-only"
        if deepseek:
            assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
            assert body["model"] == "deepseek-flash" and body["reasoning_effort"] == "low"
            assert body["response_format"]["type"] == "json_object"
            messages = body["messages"]
        elif penguin:
            assert str(request.url) == "https://penguinapi.org/v1/responses"
            assert body["model"] == "gpt-6.2-sol" and body["reasoning"]["effort"] == "low"
            messages = [{"content": body["instructions"]}, *body["input"]]
        else:
            assert request.url.host == "api.openai.com" and request.url.path == "/v1/chat/completions"
            messages = body["messages"]
        prompt = messages[-1]["content"]
        if deepseek:
            assert body["max_tokens"] == (16384 if "RUBRIC ITEMS:" in prompt else 6000)
        if "RUBRIC ITEMS:" in prompt:
            raw = prompt.split("DELIVERABLE FILES AND CONTENTS:\n", 1)[1].split("\n\nRUBRIC ITEMS:", 1)[0]
            assert len(raw) > 60000
            content = json.loads(raw)[0]["content"]
            assert "1517\t1516\t" in content and "Sheet: Summary\n1\trecords\tlast_row\n2\t1516\t1517" in content
            data = {"verdicts": [{"id": k, "satisfied": False} for k in re.findall(r"^- id=([^ ]+) ", prompt, re.M)]}
        elif "评测裁判" in messages[0]["content"]:
            data = {"answer": False, "quote": ""}
        else:
            data = {"type": "answer", "say": "回环答复", "asked": [], "amounts": [], "objects": False}
        if penguin and not deepseek:
            text = {"type": "output_text", "text": json.dumps(data)}
            return httpx.Response(200, json={"model": body["model"], "output": [{"type": "message", "content": [text]}],
                                             "status": "completed"})
        return httpx.Response(200, json={"model": body["model"], "choices": [{"message": {"content": json.dumps(data)},
                                                      "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", solver)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", roles)
    return requests


@pytest.mark.parametrize("submit", [False, True])
def test_last_call_only_submits_explicitly(tmp_path, monkeypatch, bank, submit):
    for name in ("OPENAI_BASE_URL", "DARA_EVAL_DESKTOP_RELAY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_PENGUINE_KEY", "fixture-only")
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "CODEX_PENGUINE_KEY")
    action = {"write": "fixture.xlsx", "body": {"Rows": {"result": 2}, "Summary": {"result": 1}}}
    if submit:
        action["done"] = True
    requests = _transport(monkeypatch, [
        '{"query":"SELECT count(*) AS records,max(_row) AS last_row FROM f1_s1 WHERE _row>1"}',
        '{"query":"SELECT A,B,C,D,E,F,G,H FROM f1_s1 WHERE _row>1 ORDER BY _row"}',
        json.dumps(action)], True)
    out = tmp_path / "mock-only"
    case = "83d10b06-26d1-4636-a32c-23f92c57f30b"
    monkeypatch.setattr(sys, "argv", ["paper_eval", "run", "--bank", str(bank), "--suite", "gdpval",
                                     "--case", case, "--out", str(out), "--live", "--penguin", "--solve-cap", "3"])
    assert paper_eval.main() == (0 if submit else 2)
    result = json.loads((out / "0001/result.json").read_bytes())
    run = json.loads((out / "0001/solve/run.json").read_bytes())
    assert len(requests) == result["calls"]["agent"] == 3
    assert "Remaining model calls: 1 (including this one)" in requests[-1]
    assert "Drafts alone are not submitted" in requests[-1]
    assert run["worker_turns"][-1]["submitted"] is submit
    if submit:
        assert result["status"] == "graded" and result["calls"]["judge"] == 2
        assert run["status"] == "submitted" and "fixture.xlsx" in run["files"]
    else:
        assert result["status"] == "incomplete" and result["score"] is None and result["calls"]["judge"] == 0
        assert result["stop_reason"] == "call_limit_without_submission"
        assert "files" not in run and "fixture.xlsx" in run["drafts"]
        assert not (out / "0001/grade").exists()


@pytest.mark.parametrize("penguin", [False, True, "deepseek"])
@pytest.mark.parametrize("suite,case,replies", [
    ("gdpval", "83d10b06-26d1-4636-a32c-23f92c57f30b",
     ['{"sheets":1}', '{"query":"SELECT count(*) AS records,max(_row) AS last_row FROM f1_s1 WHERE _row>1"}',
      '{"query":"SELECT A,B,C,D,E,F,G,H FROM f1_s1 WHERE _row>1 ORDER BY _row"}',
      '{"write":"fixture.xlsx","body":{"Rows":{"result":2},"Summary":{"result":1}}}', '{"done":true}']),
    ("personamem-v3", "1/1:0002:1_c1e_chatbot_ask_1775319490_chatbot",
     ["A generic development response for exercising the independent scorer."]),
    ("miulife", "3", [_action("say", text="请问您是否有其他要求？"), _action("phone.get_location"),
                      _action("done", summary="未完成用车安排。")]),
])
def test_dara_cli_offline(tmp_path, monkeypatch, bank, suite, case, replies, penguin):
    deepseek = penguin == "deepseek"
    monkeypatch.setenv("DEEPSEEK_KEY", "fixture-only" if deepseek else "wrong-account")
    for name in ("OPENAI_BASE_URL", "DARA_EVAL_DESKTOP_RELAY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_OFFICIAL_KEY", "wrong-account" if penguin else "fixture-only")
    monkeypatch.setenv("CODEX_PENGUINE_KEY", "fixture-only" if penguin is True else "wrong-account")
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "OPENAI_OFFICIAL_KEY")
    if deepseek and suite == "miulife":
        # The first done after a new read asks the workspace solver to check delivery.
        replies = [*replies, _action("done", summary="未完成用车安排。")]
    requests = _transport(monkeypatch, replies, penguin)
    if suite == "personamem-v3":
        if penguin:
            case = "37/37:0009:485429"
        # The isolated scorer starts a new Python. Supply a transport fixture there too.
        run = subprocess.run
        bootstrap = tmp_path / "mock.py"
        bootstrap.write_text("""
import sys, runpy, httpx, json, re, os
from pathlib import Path
penguin = os.getenv("DARA_EVAL_JUDGE_PROVIDER") == "penguin"
deepseek = os.getenv("DARA_EVAL_JUDGE_PROVIDER") == "deepseek"
def respond(self, request):
    if deepseek:
        assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash" and body["reasoning_effort"] == "low"
        fields = re.findall(r'"([a-z][a-z_]{2,60})"\\s*:', body["messages"][-1]["content"])
        data = {k: False if k.endswith("_violated") else 1 for k in fields}
        return httpx.Response(200, json={"model":body["model"],"choices":[{"message":{"content":json.dumps(data)},"finish_reason":"stop"}]})
    if penguin:
        assert str(request.url) == "https://penguinapi.org/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "gpt-6.2-sol" and body["reasoning"]["effort"] == "low"
        fields = re.findall(r'"([a-z][a-z_]{2,60})"\\s*:', body["input"][-1]["content"])
        data = {k: False if k.endswith("_violated") else 1 for k in fields}
        text = {"type":"output_text", "text":json.dumps(data)}
        return httpx.Response(200, json={"model":body["model"],"status":"completed","output":[{"type":"message","content":[text]}]})
    assert request.url.host == "api.openai.com"
    message = {"content": '{"alignment_score": 1, "reasoning": "fixture"}'}
    return httpx.Response(200, json={"model":json.loads(request.content)["model"],"choices":[{"message":message,"finish_reason":"stop"}]})
httpx.HTTPTransport.handle_request = respond
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
runpy.run_path(sys.argv[0], run_name="__main__")
""", encoding="utf-8")

        def intercepted(command, **kwargs):
            if isinstance(command, list) and str(Path(document_judge.__file__).resolve()) in command:
                assert kwargs["env"]["DARA_EVAL_JUDGE_KEY"] == "fixture-only"
                assert "OPENAI_OFFICIAL_KEY" not in kwargs["env"]
                command.insert(command.index(str(Path(document_judge.__file__).resolve())), str(bootstrap))
            return run(command, **kwargs)
        monkeypatch.setattr(subprocess, "run", intercepted)
    out = tmp_path / "mock-only"
    monkeypatch.setattr(sys, "argv", ["paper_eval", "run", "--bank", str(bank), "--suite", suite,
                                     "--case", case, "--out", str(out), "--live",
                                     *([] if deepseek else ["--penguin" if penguin else "--shared-official-key"])])
    assert paper_eval.main() == 0
    result = json.loads((out / "0001/result.json").read_bytes())
    assert result["status"] == "graded" and result["calls"]["judge"] > 0
    if deepseek:
        assert result["model"] == result["judge_model"] == "deepseek-flash"
        assert result["requested_release"] == "deepseek-4.1-flash-1214"
        assert result.get("judge_max_tokens") == (16384 if suite == "gdpval" else None)
        for raw in requests:
            body = json.loads(raw)
            if suite == "personamem-v3":
                assert result["solver_response"] == "dialogue_tools"
                assert "tool_choice" not in body and "response_format" not in body
                assert any("read_fact" in t["function"]["name"] for t in body["tools"])
            else:
                assert result["solver_response"] == "workspace_submit"
                assert "tool_choice" not in body and "response_format" not in body
                assert [t["function"]["name"] for t in body["tools"]] == ["submit_result"]
                if suite == "miulife":
                    prompt, *context = [m["content"] for m in body["messages"] if m["role"] == "user"]
                    assert prompt and "JSON" not in prompt and "Dara context" not in prompt
                    assert any(c.startswith("Dara context (workspace_observation):") and "JSON" in c for c in context)
                else:
                    assert suite == "gdpval"
                    assert "JSON" in next(m["content"] for m in body["messages"] if m["role"] == "system")
                assert body["max_tokens"] <= 4096
    assert len(requests) == len(replies) == result["calls"]["agent"]
    for text in requests:
        assert all(secret not in text for secret in (
            "fixture-only", "wrong-account", "rubric_item_id", "rubric_json", "deliverable_files/", "reference_files/",
            "expected_behavior", "groundtruth_preference", "inferior_response", "judge_prompt",
            "车型不挑，能赶上就行", "评测裁判", "你在扮演一个正在用私人助理"))
    if suite == "personamem-v3":
        uid, query = case.split("/")
        source = bank / "official/personamem-v3/backend" / uid / "test.json"
        question, = [r["user_query"] for r in json.loads(source.read_bytes()) if r["query_id"] == query]
        for raw in requests:
            messages = json.loads(raw)["messages" if deepseek else "input"]
            assert next(m["content"] for m in messages if m["role"] == "user") == question
    if suite == "miulife":
        assert result["calls"]["user"] == 3
        if deepseek:
            run = json.loads((out / "0001/solve/run.json").read_bytes())
            assert run["actions"] == ["say", "phone.get_location", "done", "done"]
            assert run["worker_turns"][2]["delivery_check"]
    if suite == "gdpval":
        rubric = json.loads(gdpval.rows(bank / "official/gdpval", grading=True)[case]["rubric_json"])
        assert all(item["rubric_item_id"] not in text for item in rubric for text in requests)
        assert case not in requests[0] and "Population v2.xlsx" in requests[0]
        folder = out / "0001/solve"
        turns = json.loads((folder / "run.json").read_bytes())["worker_turns"]
        assert [t["action"] for t in turns] == ["sheets", "query", "query", "write", "done"]
        assert turns[2]["response"]["rows"] == 1516 and turns[2]["response"]["preview_truncated"]
        assert turns[3]["sheet_rows"] == {"Rows": 1517, "Summary": 2}
        assert "f1_s1" in requests[1] and "1516" in requests[2] and "preview_truncated" in requests[3]
        assert "Saved fixture.xlsx" in requests[-1]
        from openpyxl import load_workbook
        root = bank / "official/gdpval"
        task = gdpval.rows(root)[case]
        field = "messages" if deepseek else "input"
        briefs = [next(m["content"] for m in json.loads(r)[field] if m["role"] == "user") for r in requests]
        assert all(task["prompt"] == brief for brief in briefs)
        src = load_workbook(root / task["reference_files"][0], read_only=True)
        written = load_workbook(folder / "files/fixture.xlsx", read_only=True)
        try:
            assert list(src.active.values)[1:] == list(written["Rows"].values)[1:]
        finally:
            src.close()
            written.close()
        (folder / "files/fixture.xlsx").write_bytes(b"tampered")
        with pytest.raises(ValueError, match="unbound"):
            gdpval.grade(bank / "official/gdpval", case, folder, None)
