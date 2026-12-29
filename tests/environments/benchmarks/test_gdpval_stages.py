"""Small workspace steps for multi-file and multi-stage workbooks."""
import json

import pytest

from environments.benchmarks.harness_product import gdpval, gdpval_tables


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["edit", "confirm", "limit"])
async def test_optional_figure_check_preserves_report_and_call_cap(tmp_path, finish):
    from environments.benchmarks.harness_product.product import RecordingModel
    from harness.runtime.models import ScriptedModelAdapter, result_step

    xl = pytest.importorskip("openpyxl")
    source = "reference_files/dispatch.xlsx"
    raw = {"Fees": [["Route", "Charge"], ["Express", 15.8], ["Economy", 2.7]]}
    (tmp_path / source).parent.mkdir()
    (tmp_path / source).write_bytes(gdpval.formats.render("dispatch.xlsx", raw))
    task = dict(task_id="freight", prompt="Make an Excel summary of freight charges.", reference_files=[source])
    notes = [["Freight"], ["Express is $15.80, or 85.4% of the total amount."]]
    initial = {"write": "Fees.xlsx", "body": {"Routes": {"result": 1}, "Text": notes}, "done": True}
    sequence = [{"query": "SELECT A AS Route,B AS Cost FROM f1_s1 WHERE _row>1"}, initial]
    if finish == "confirm":
        sequence.append({"done": True})
    if finish == "edit":
        sequence.append({"write": "Fees.xlsx", "replace_sheets": True,
                         "body": {"Text": [["Freight"], ["Express costs $15.80."]]}, "done": True})
    agent = ScriptedModelAdapter([result_step(json.dumps(a)) for a in sequence])
    model = RecordingModel(agent, len(sequence), ())
    model.workspace_actions = True
    run = await gdpval.solve(task, tmp_path, tmp_path / "work", model)
    assert run["status"] == "submitted" and len(agent.calls) == len(sequence)
    if finish != "limit":
        assert run["worker_turns"][1]["review_figures"] and not run["worker_turns"][1]["submitted"]
        last = str(agent.calls[-1].messages)
        assert "Text!R2C1" in last and "85.4%" in last and "replace_sheets" in last
        assert task["prompt"] == agent.calls[-1].goal
    wb = xl.load_workbook(tmp_path / "work/files/Fees.xlsx")
    assert list(wb["Routes"].values) == [("Route", "Cost"), ("Express", 15.8), ("Economy", 2.7)]
    assert ("85.4%" in wb["Text"]["A2"].value) == (finish != "edit")


@pytest.mark.parametrize("totals", [[], ["B", "C"]])
def test_authored_grand_total_stays_outside_filters_and_is_not_added_twice(tmp_path, totals):
    from openpyxl import load_workbook

    rows = [["Route", "Parcels", "Fees", "Share"], ["Air", 3, 10.7, .3], ["Sea", 7, 14.2, .7],
            ["TOTAL (all routes)", 10, 24.9, 1]]
    spec = {"rows": rows, "totals": totals, "formats": {"C": "currency", "D": "percent"}}
    output = tmp_path / "Cargo.xlsx"
    output.write_bytes(gdpval.formats.render(output.name, {"Trips": spec}))
    sheet = load_workbook(output).active
    assert sheet.max_row == 4 and list(sheet.values) == list(map(tuple, rows))
    assert sheet["A4"].font.bold and sheet["C4"].number_format.startswith('"$"')
    proof = gdpval.formats.workbook_evidence(output)[0]["tables"][0]
    assert proof["ref"] == proof["filter"] == "A1:D3"
    assert proof["columns"]["C"]["numeric_sum"] == "24.9"


def test_labeled_last_customer_is_not_a_total_without_reconciliation(tmp_path):
    from openpyxl import load_workbook

    rows = [["Name", "Value"], ["B", 12], ["C", 23], ["Total", 13]]
    out = tmp_path / "Clients.xlsx"
    out.write_bytes(gdpval.formats.render(out.name, {"Clients": {"rows": rows, "totals": ["B"]}}))
    ws = load_workbook(out).active
    assert ws["B5"].value == 48 and ws.tables["Data_1"].ref == "A1:B4"


def test_text_page_coordinates_and_text_sums_are_grounded_in_the_visible_file(tmp_path):
    tables = gdpval_tables.Tables()
    rows = [(1, [None, "Plan"]), (3, [None, "Route", "Mass", "Quantity"]),
            (4, [None, "Air", 42, "4"]), (5, [None, "Road", 8, "2"])]
    tables.add(1, [("Costs", 4, rows), ("Other", 1, [(1, ["Unseen"])])])
    files = [("Log.xlsx", "Sheet: Costs\n1\t\tPlan\n3\t\tRoute\tMass\tQuantity\n4\t\tAir\t42\t4\n")]
    tables.remember_page(1, files[0][1][:28])
    assert not tables.samples
    gdpval.operate({"read": 1, "page": 1}, files, tmp_path, tables)
    view = gdpval.turn_message("ready", 4, tmp_path, tables=tables, drafts={})
    assert '"B":"Route"' in view and '"C":"Mass"' in view and "Unseen" not in view
    sql = "SELECT SUM(B), SUM(C), SUM(D) FROM f1_s1 WHERE _row>3"
    reply, _ = gdpval.handle_reply(json.dumps({"query": sql}), files, tmp_path, tables, gdpval.TraceRedactor(()))
    assert json.loads(reply)["preview"] == [[0.0, 50, 6]]
    assert "text-only source f1_s1.B" in tables.aggregate_context(1200)
    assert tables.text_sums(sql) == ["f1_s1.B"]
    assert not tables.text_sums("SELECT SUM(C) FROM f1_s1 JOIN f1_s2 USING (_row)")


def test_final_summary_keeps_available_values_without_showing_unseen_rows(tmp_path):
    tables = gdpval_tables.Tables()
    rows = [(i, [i, 100 + i]) for i in range(1, 34)]
    tables.add(1, [("Stock", 2, rows)])
    for sql in ["SELECT SUM(B) AS Units FROM f1_s1 WHERE A<4",
                "SELECT A, SUM(B) AS Quantity FROM f1_s1 GROUP BY A",
                "SELECT A, AVG(B) AS Typical FROM f1_s1 WHERE A>30 GROUP BY A"]:
        gdpval.handle_reply(json.dumps({"query": sql}), [], tmp_path, tables, gdpval.TraceRedactor(()))
    msg = gdpval.turn_message("ok", 2, tmp_path, tables=tables, drafts={})
    assert '"result":1' in msg and '"first":[306]' in msg and '"last":[33,133.0]' in msg
    assert '"result":2' not in msg and "executed_sql" not in msg
    assert not tables.export_context(8)
    for left, drafts in [(4, {}), (1, {"Done.xlsx": {"Output": {"result": 1}}})]:
        view = gdpval.turn_message("ok", left, tmp_path, tables=tables, drafts=drafts)
        assert "executed_sql" in view and "Saved aggregate" not in view


def test_closing_workbook_uses_short_multi_sheet_example_and_deduplicates_latest_result(tmp_path):
    tables = gdpval_tables.Tables()
    tables.add(1, [("Lots", 1, [(1, [9]), (2, [4])])])
    for sql in ("SELECT SUM(A) AS Received FROM f1_s1", "SELECT MIN(A) AS Smallest FROM f1_s1"):
        reply, event = gdpval.handle_reply(json.dumps({"query": sql}), [], tmp_path, tables, gdpval.TraceRedactor(()))
    key = event["response"]["result"]
    prompt = gdpval.followup("List", [], reply, tables, workspace_actions=False, visible_result=key)
    view = gdpval.turn_message(prompt, 1, tmp_path, drafts={}, tables=tables, final_result=key,
                               sheet_step=gdpval._sheet_draft(tables, 1))
    assert view.count("Smallest") == 1 and '"first":[13]' in view and '"Notes":' in view
    assert "executed_sql" not in view and "later SQL" not in view and '"done":true' in view
    assert "Save the first usable table" in gdpval._sheet_draft(tables, 4)
    assert not list(tmp_path.glob("*.xlsx"))


def test_aggregate_keeps_its_actual_filter_and_already_seen_labels_only(tmp_path):
    tables = gdpval_tables.Tables()
    rows = [(1, [None, "Summary"]), (3, [None, "Booked", "Settled", "Paid", "Due"]),
            (4, [None, 3, 4, 8, 9]), (5, ["Unseen customer", 5, 6, 4, 7])]
    tables.add(1, [("Costs", 5, rows)])
    sql = "SELECT SUM(D) / SUM(E) AS ratio FROM f1_s1 WHERE B = 3"
    redact = gdpval.TraceRedactor(())
    query = json.dumps({"query": sql})
    feedback, _ = gdpval.handle_reply(query, [], tmp_path, tables, redact)
    assert json.loads(feedback)["preview"] == [[0]]
    assert "Settled" not in tables.aggregate_context(1200)
    tables.describe(1)
    tables.query("SELECT 1 AS check_id")
    view = gdpval.turn_message("ready", 4, tmp_path, tables=tables, drafts={})
    assert sql in view and '"B":"Booked"' in view and '"C":"Settled"' in view and "truncated a fraction" in view
    assert "Unseen customer" not in view and "B = 4" not in view
    assert len(gdpval.turn_message("?" * 7800, 1, tmp_path, tables=tables)) <= 8000
    assert tables.results[1][1] == [0]
    assert tables.aggregate_context(22) == ""
    gdpval.handle_reply('{"query":"SELECT SUM(Z) FROM f1_s1"}', [], tmp_path, tables, redact)
    assert list(tables.aggregates) == [1]


def test_known_rounded_values_and_quoted_source_text_do_not_force_rewrites(tmp_path):
    pytest.importorskip("openpyxl")
    docs = gdpval_tables.Tables()
    quote = "Claimed cost $900 and 60%."
    docs.add(1, [("Source", 3, [(1, [quote, 10.26, .6488])])])
    docs.query("SELECT 50.48 AS price")
    text = {"Notes": [[quote], ["Paid $10.3, charge USD 50.48; service rate 64.9%."], ["=SUM(A1:A2)"]]}
    assert not gdpval_tables.narrative_review("Rates.xlsx", text, docs)
    text["Notes"].append(["Freight cost $130.55, service rate 20.2%."])
    excerpt = gdpval_tables.narrative_review("Rates.xlsx", text, docs)
    assert "Notes!R4C1" in excerpt and "Notes!R1C1" not in excerpt and "Notes!R2C1" not in excerpt
    docs.query("SELECT 130.55, .202")
    assert not gdpval_tables.narrative_review("Rates.xlsx", text, docs)
    drafts = {}
    def issue(data):
        return gdpval.handle_reply(json.dumps(data), [], tmp_path, docs, gdpval.TraceRedactor(()), drafts=drafts)
    initial = {"write": "Truck.xlsx", "body": {"List": [["Carrier"], ["North"]]}}
    assert issue(initial)[1]["action"] == "write"
    original = (tmp_path / "Truck.xlsx").read_bytes()
    for bad in ({"append": True}, {"replace_sheets": 1}, {"body": text}, {"body": {}}, {"write": "No.xlsx"}):
        msg, rejected = issue(dict(initial, replace_sheets=True, done=True) | bad)
        assert rejected["action"] == "rejected" and (tmp_path / "Truck.xlsx").read_bytes() == original


def test_staged_query_reuses_frozen_rows_and_cannot_read_other_cases(tmp_path):
    xl = pytest.importorskip("openpyxl")
    tables = gdpval_tables.Tables()
    # Changing a later query must not resample, reinterpret headers as SQL, or retype ids.
    source = """SELECT '001' AS "order"";DROP TABLE x", random() AS draw, '=2+2' AS draw"""
    row, = json.loads(tables.query(source))["preview"]
    snapshot = json.loads(tables.query("SELECT _row,A,B,C FROM result_1"))
    assert snapshot["preview"] == [[1, *row]]
    assert not tables.sources
    for sql in ("SELECT * FROM result_3", "SELECT * FROM result_1 JOIN sqlite_schema",
                "SELECT * FROM pragma_table_info('result_1')", "WITH x AS (SELECT A FROM result_1) DELETE FROM result_1",
                "SELECT A FROM result_1; UPDATE result_1 SET A=1"):
        with pytest.raises(gdpval_tables.QueryError):
            tables.query(sql)
    with pytest.raises(gdpval_tables.QueryError):
        gdpval_tables.Tables().query("SELECT A FROM result_1")
    assert len(tables.results) == 2
    action = {"write": "lot.xlsx", "body": {"Sample": {"result": 1}}, "done": True}
    delivery = tmp_path / "submission"
    delivery.mkdir()
    assert gdpval.operate(action, [], delivery, tables) is None
    book = xl.load_workbook(delivery / "lot.xlsx")
    try:
        assert book.active["A2"].value == "001"
        assert book.active["C2"].data_type == "s" and book.active["C2"].value == "=2+2"
    finally:
        book.close()


def test_warehouse_projection_uses_all_rows_beyond_preview_and_joins_source():
    pytest.importorskip("openpyxl")
    tables = gdpval_tables.Tables()
    tables.add(1, [("Counts", 2, [(1, ["Bay", "Quantity"]), (2, ["South", 7])])])
    tables.query("SELECT B AS quantity FROM f1_s1 WHERE _row=2")
    frozen = json.loads(tables.query(
        "WITH RECURSIVE lot(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM lot WHERE n<120) "
        "SELECT n AS batch,n*A AS units FROM lot CROSS JOIN result_1"))
    assert frozen["preview_truncated"] and frozen["rows"] == 120
    total = json.loads(tables.query(
        "SELECT s.A, count(*), max(r.B) FROM result_2 AS r CROSS JOIN f1_s1 AS s WHERE s._row=2"))
    assert total["preview"] == [["South", 120, 840]]
    assert "result_1" in gdpval.followup("Plan", [], "Saved.", tables, workspace_actions=True)


def test_sheet_recovery_keeps_other_drafts_and_never_requires_a_guess(tmp_path):
    request = "Logistics\n1. A slide deck with dispatch notes.\n2. A workbook of route costs."
    parts = gdpval._delivery_parts(request)
    drafts = {"Schedules.pptx": [{"title": "Routes", "text": "Private draft content"}]}
    assert gdpval._next_part(parts, {}) == ".pptx"
    assert gdpval._next_part(parts, drafts) == ".xlsx"
    tables = gdpval_tables.Tables()
    first = gdpval.turn_message(request, 9, tmp_path, drafts=drafts, tables=tables)
    assert "submit_result is the file workspace tool" in first and "evidence=[]" in first
    step = gdpval._sheet_step(tables, 5)
    assert "single row" in step and "result_1" in step
    tables.query("SELECT 7 AS units")
    tables.query("SELECT A * 4 AS cases FROM result_1")
    step = gdpval._sheet_step(tables, 4)
    assert '{"result":2}' in step and "result_2" in step and "append" in step
    for left in (1, 2, 4):
        msg = gdpval.turn_message(request, left, tmp_path, tables=tables, drafts=drafts,
                                  recovery=True, sheet_step=gdpval._sheet_step(tables, left))
        assert "No action ran" in msg and "Schedules.pptx" in msg and "Private draft content" not in msg
        assert len(msg) <= 8000
    assert "SELECT" not in gdpval._sheet_step(tables, 1)


def test_named_snapshot_binding_is_local_immutable_and_keeps_worksheet_letters():
    tables = gdpval_tables.Tables()
    source = '''SELECT 12 AS seats, 'North' AS gallery, random() AS sample,
                77 AS "bad"";DROP TABLE result_1;--"'''
    row, = json.loads(tables.query(source))["preview"]
    assert json.loads(tables.query("SELECT gallery, sample, seats FROM result_1"))["preview"] == [
        [row[1], row[2], row[0]]]
    assert json.loads(tables.query("SELECT B,C,_row FROM result_1"))["preview"] == [[row[1], row[2], 1]]
    assert json.loads(tables.query("SELECT * FROM result_1"))["columns"] == ["_row", "A", "B", "C", "D"]
    tables.query("SELECT 'left' AS branch, 'right' AS Branch")
    before = len(tables.results)
    for sql in ("SELECT branch FROM result_5", "SELECT invalid FROM result_1", "SELECT sample FROM result_999",
                "SELECT sample FROM result_1 JOIN result_2", "SELECT sample FROM result_1; DELETE FROM result_1",
                "SELECT seats FROM sqlite_schema", "SELECT sample, readfile('x') FROM result_1"):
        with pytest.raises(gdpval_tables.QueryError):
            tables.query(sql)
    assert len(tables.results) == before
    with pytest.raises(gdpval_tables.QueryError):
        gdpval_tables.Tables().query("SELECT sample FROM result_1")


def test_sheet_coordinates_keep_leading_blanks_and_conflicting_ids_stay_rejected(tmp_path):
    dest = tmp_path / "submission"
    dest.mkdir()
    tables = gdpval_tables.Tables()
    tables.add(1, [("Gallery", 4, [(1, [None, "Plan"]), (3, [None, "City", "Site", "Value"])])])
    def apply(a):
        return gdpval.handle_reply(json.dumps(a), [], dest, tables, gdpval.TraceRedactor(()), drafts={})
    message, event = apply({"read": 1, "sheets": 1})
    assert event["request"] == {"sheets": 1}
    assert json.loads(message)[0]["coordinates"][-1] == {"_row": 3, "B": "City", "C": "Site", "D": "Value"}
    for label in ("input", "id"):
        assert apply({"sheets": 1, label: 1}) == (message, event)
        for wrong in (True, 2, 1.0, "1"):
            hint, rejected = apply({"sheets": 1, label: wrong})
            assert rejected["action"] == "rejected" and '{"sheets":1}' in hint
        assert apply({"sheets": 1, label: 1, "done": True})[1]["action"] == "rejected"
    for bad in ({"read": 1, "sheets": 2}, {"read": 1, "sheets": 1, "page": 1},
                {"read": 1, "sheets": True}, {"read": 1, "sheets": 1, "done": True}):
        assert apply(bad)[1]["action"] == "rejected"
    assert not tables.results and not list(dest.iterdir())


@pytest.mark.parametrize("size", [120, 7950])
@pytest.mark.parametrize("left", [1, 2, 3])
def test_closing_action_keeps_workspace_evidence_distinct_from_saved_files(tmp_path, size, left):
    drafts = {"Routes.pptx": ["Delivery routes"], "Quotes.xlsx": {"West": [["Route"], ["A"]]}}
    brief = "B" * size
    dest = tmp_path / "submission"
    dest.mkdir()
    message = gdpval.turn_message(brief, left, dest, drafts=drafts)
    assert message.startswith(brief) and len(message) <= 8000
    assert "summary" in message and "evidence=[]" in message and '"done":true' in message
    if size == 120:
        assert all(name in message for name in drafts) and "Drafts alone are not submitted" in message
    assert not list(dest.iterdir())
