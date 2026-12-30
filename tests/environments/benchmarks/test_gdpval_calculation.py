"""A repeated-row draft must survive publication, recalculation and a later revision."""
from io import BytesIO
import json

import pytest

from environments.benchmarks.harness_product import gdpval as g

xl = pytest.importorskip("openpyxl")
pytest.importorskip("formulas")


def test_literal_counter_repetition_is_visible_without_changing_the_author_values(tmp_path):
    tables = g.gdpval_tables.Tables()
    rows = [["Week", "Period_ID", "Cases", "Net"], [8, 1, 0, 8], [9, 2, 1, "=A3-C3"]]
    action = {"write": "Shipping.xlsx", "body": {"Log": {"rows": rows, "fill_to": 7}}}
    notice = g.operate(action, [], tmp_path, tables)
    assert "A3:A7" in notice and "B3:B7" in notice and "C3:C7" not in notice
    assert '"replace_sheets":true' in notice
    path = tmp_path / "Shipping.xlsx"
    assert list(tables.calculated[path]["Log"][-1]) == [9, 2, 1, 8]
    rows[-1][:2] = ["=A2+1", "=B2+1"]
    notice = g.operate(action, [], tmp_path, tables)
    assert "Repeated steps" not in notice
    assert list(tables.calculated[path]["Log"][-1]) == [13, 6, 1, 12]


def test_flat_computed_counter_can_be_fixed_in_place_and_recached(tmp_path):
    tables, drafts = g.gdpval_tables.Tables(), {}
    sheet = {"rows": [["Step", "Year", "Units", "Label"], ["=0", "=2030+A2", "=12-A2",
                      '=IF(ROW()=2,"ROW()","Packed")']], "fill_to": 6}
    file = "Logistics.xlsx"

    def send(data):
        return g.handle_reply(json.dumps({"write": file, **data}), [], tmp_path, tables,
                              g.TraceRedactor(()), drafts=drafts)

    text, event = send({"body": {"History": [["Note"], ["retain"]], "Plan": sheet}})
    assert event["action"] == "write" and "A2:A6" in text and "B2:B6" in text
    assert '"edit_formulas"' in text
    path = tmp_path / file
    raw = path.read_bytes()
    old = json.dumps(drafts)
    for bad in [{"Plan": {"A3": "=ROW()-2"}}, {"Plan": {"A2": "=ROW()+[X]Plan!A2"}},
                {"Plan": {"A2": "=ROW()+A2"}}, {"Plan": {"A1": "=1"}}, {"Plan": {"A2": 1}},
                {"History": {"A2": "=1"}}, {"Missing": {"A2": "=1"}}]:
        _, event = send({"edit_formulas": bad})
        assert event["action"] == "rejected" and path.read_bytes() == raw and json.dumps(drafts) == old
    text, event = send({"edit_formulas": {"Plan": {"A2": "=ROW()-2"}}})
    assert event["action"] == "write" and not event["submitted"] and "Repeated steps" not in text
    values = xl.load_workbook(path, data_only=True)
    assert values["History"]["A2"].value == "retain"
    assert list(values["Plan"].values)[1:] == [(j, 2030+j, 12-j, "Packed" if j else "ROW()") for j in range(5)]
    formulas = xl.load_workbook(path)
    assert formulas["Plan"]["A6"].value == "=ROW()-2" and formulas["Plan"]["C6"].value == "=12-A6"
    assert sheet["rows"][1][0] == "=0" and drafts[file]["Plan"]["rows"][1][0] == "=ROW()-2"


def test_operating_windows_follow_actual_cached_values_and_omit_gaps(tmp_path):
    source = {"Launch": {"rows": [["Week", "Receiving", "Dispatch", "Inspection"],
                                  ["=ROW( )-1", "=IF(A2<=4,9,0)", "=IF(A2>=4,7,0)", "=IF(A2=3,0,1)"]],
                         "fill_to": 8}}
    tables = g.gdpval_tables.Tables()
    note = g.operate({"write": "Stock.xlsx", "body": source}, [], tmp_path, tables)
    cells = tables.calculated[tmp_path / "Stock.xlsx"]["Launch"]
    assert g._period_spans(cells) == {"Week": {"1–4": ["Receiving"], "4–7": ["Dispatch"]}}
    assert "Contiguous nonzero" in note and "4–7" in note
    assert xl.load_workbook(tmp_path / "Stock.xlsx").active["A2"].value == "=ROW( )-1"
    assert not g._period_spans([cells[0], cells[1], cells[1], *cells[3:]])
    assert not g._period_spans([("ID", *cells[0][1:]), *cells[1:]])


def test_overlap_and_initial_snapshot_survive_an_intervening_query(tmp_path):
    rows = [["Week", "Stock Begin", "Stock End", "Receipt", "Shipment"],
            ["=ROW()-2", 80, "=B2*1.1", "=IF(A2<=2,2,0)", "=IF(A2>=2,10,0)"]]
    source = {"Movement": {"rows": rows, "fill_to": 7}}
    tables = g.gdpval_tables.Tables()
    reply = g.operate({"write": "Supply.xlsx", "body": source}, [], tmp_path, tables)
    assert "Stock Begin=80" in reply and "Stock End=88" in reply
    prior = g.operate({"query": "SELECT * FROM draft_1_s1 LIMIT 2"}, [], tmp_path, tables)
    for msg in (prior, reply):
        out = g.turn_message(msg, 2, tmp_path, tables=tables, drafts={"Supply.xlsx": source},
                             parts=((".xlsx", "", ""), (".pptx", "", "")))
        assert out.count("Contiguous nonzero spans") == 1
        assert "0–2" in out and "2–5" in out and "Stock End=88" in out
        assert len(out) <= 8000
    before = tables.calculated[tmp_path / "Supply.xlsx"]["Movement"]
    fixed = [before[0], [0, 80, 80, 2, 0], *before[2:]]
    assert "valuation date" not in g._schedule_note({"Movement": fixed})


def test_calculation_can_reuse_its_explicit_draft_dependencies_without_an_append_flag(tmp_path):
    dest = tmp_path / "files"
    dest.mkdir()
    drafts, tables = {}, g.gdpval_tables.Tables()
    name = "Scheduling.xlsx"

    def send(book, **options):
        data = {"write": name, "body": book, **options}
        return g.handle_reply(json.dumps(data), [], dest, tables, g.TraceRedactor(()), drafts=drafts)

    first = {"Unit rates": [["Rate"], [2]], "Loads": [["Volume"], [5]]}
    assert send(first)[1]["action"] == "write"
    source = {"Totals": {"rows": [["Week", "Cost"], ["=ROW()-1", "='Unit rates'!$A$2*Loads!$A$2*A2"]],
                         "fill_to": 5}}
    path = dest / name
    saved = path.read_bytes()
    for bad, options in ((source, {"append": False}),
                         ({"Totals": {"rows": [["Cost"], ["=Missing!A2"]], "fill_to": 4}}, {}),
                         ({"Totals": {"rows": [["Cost"], ["=Loads!$A$2"]], "fill_to": 4}}, {})):
        assert send(bad, **options)[1]["action"] == "rejected"
        assert path.read_bytes() == saved and drafts[name] == first
    text, event = send(source, done=True)
    assert text is None and event["submitted"] and event["appended"]
    workbook = xl.load_workbook(path, data_only=True)
    assert workbook.sheetnames == ["Unit rates", "Loads", "Totals"]
    assert workbook["Totals"]["B5"].value == 40
    assert drafts[name] == first | source


def test_ordinary_replacement_does_not_retain_unreferenced_sheets(tmp_path):
    drafts, tables = {}, g.gdpval_tables.Tables()
    for sheet in ("Old", "New"):
        request = {"write": "Schedule.xlsx", "body": {sheet: [["Summary"], ["Old!A1"]]}}
        assert g.handle_reply(json.dumps(request), [], tmp_path, tables,
                              g.TraceRedactor(()), drafts=drafts)[1]["action"] == "write"
    assert list(drafts["Schedule.xlsx"]) == ["New"]


def _report():
    return {
        "Rates table": [["threshold", "rate"], [1, 2], [2, 3], [3, 5]],
        "Items": {
            "rows": [["Day", "Stock", "Unit cost", "Margin"], [1, 100, 2, 50],
                     ["=A2+1", "=B2-$C$2", "=VLOOKUP(MIN(A3,3),'Rates table'!$A$2:$B$4,2,FALSE)",
                      "=ROUND(B3*C3*25%,2)"]],
            "fill_to": 32, "formats": {"C": "currency"}, "totals": ["D"],
        },
        "Report": [["Shipments", "=Items!A32"], ["Revenue", "=Items!D33"]],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [8, 10])
async def test_single_repair_after_new_formula_diagnostic_keeps_peer_write(tmp_path, monkeypatch, cap):
    from tests.environments.benchmarks.test_gdpval_bundle import _run_window

    pytest.importorskip("docx")
    source = "reference_files/plan.txt"
    (tmp_path / source).parent.mkdir()
    (tmp_path / source).write_text("A batch contains 20 units. Use 2 per shift.", encoding="utf8")
    prompt = "1. A Word document for dispatch.\n2. An Excel workbook showing inventory by day."
    initial = {"write": "Log.xlsx", "body": {"Batch": [["Units"], [20]]}}
    failed = {"write": "Log.xlsx", "append": True, "body": {"Plan": {"rows": [["Units"], [18]], "fill_to": 4}}}
    valid = dict(failed, body={"Plan": {"rows": [["Units"], [18], ["=A2-2"]], "fill_to": 4}})
    peer = {"write": "Dispatch.docx", "body": "Two units per shift.", "done": True}
    steps = [{"read": 1, "page": 1}, initial, None, failed, None, valid, peer]
    run, limits, views = await _run_window(tmp_path, monkeypatch, prompt, steps, cap,
                                           files=[source], recover_actions=True)
    assert run["worker_turns"][3]["action"] == "rejected" and "Omit fill_to" in views[4]
    if cap == 8:
        assert len(views) == 5 and run["status"] == "incomplete"
    else:
        assert run["worker_turns"][4]["recovery"] == "fill_revision"
        assert limits[5] == 8192 and "Omit fill_to" in views[5]
        assert run["status"] == "submitted" and len(run["files"]) == 2


def test_fill_diagnostic_distinguishes_moving_timeline_from_fixed_input(tmp_path):
    source = {"Rates": [["Type", "Fee"], ["Air", 12], ["Sea", 33], ["Road", 4]],
              "Calendar": [["Week"], [1], [2], [3], [4]]}
    rows = [["Week", "Fee"], [1, 12], ["=Calendar!A3", "=Rates!B2"]]
    request = {"write": "Route.xlsx", "body": {**source, "Schedule": {"rows": rows, "fill_to": 5}}}
    reply, ev = g.handle_reply(json.dumps(request), [], tmp_path, g.gdpval_tables.Tables(),
                               g.TraceRedactor(()), drafts={})
    assert ev["action"] == "write", reply
    request["body"]["Calendar"].append([5])
    request["body"]["Schedule"]["fill_to"] = 6
    reply, ev = g.handle_reply(json.dumps(request), [], tmp_path, g.gdpval_tables.Tables(),
                               g.TraceRedactor(()), drafts={})
    assert ev["action"] == "rejected"
    assert "B6" in reply and "Filling B3" in reply and "B2 -> B3 -> B5" in reply and "Rates" in reply
    assert "Calendar" not in reply
    assert xl.load_workbook(tmp_path / "Route.xlsx")["Schedule"]["B5"].value == "=Rates!B4"
    rows[-1][1] = "=Rates!B$2"
    g.operate(request, [], tmp_path, g.gdpval_tables.Tables())
    assert list(xl.load_workbook(tmp_path / "Route.xlsx", data_only=True)["Schedule"].values)[1:] == [
        (i, 12) for i in range(1, 6)]


def test_negative_crossing_shows_actual_address_and_allows_signed_values(tmp_path):
    tmp_path = tmp_path / "files"
    tmp_path.mkdir()
    stock = {"rows": [["Week", "Units", "Change"], [1, 6, -2],
                      ["=A2+1", "=B2-2", "=-2"]], "fill_to": 7}
    tables = g.gdpval_tables.Tables()
    message = g.operate({"write": "Stores.xlsx", "body": {"Dispatch": stock}}, [], tmp_path, tables)
    assert '"B6": -2' in message and "replace_sheets" in message and "C3" not in message
    assert g.operate({"done": True}, [], tmp_path, tables) is None
    assert xl.load_workbook(tmp_path / "Stores.xlsx", data_only=True)["Dispatch"]["B7"].value == -4


def test_literal_lookup_is_not_a_calculation_or_an_instruction_to_extend(tmp_path):
    lookup = _report()["Rates table"]
    tables, drafts = g.gdpval_tables.Tables(), {}
    target = tmp_path / "Shop.xlsx"

    def send(spec, **extra):
        action = {"write": target.name, "body": spec, **extra}
        return g.handle_reply(json.dumps(action), [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)

    sheet = {"rows": lookup, "fill_to": len(lookup)}
    message, event = send({"Rates table": sheet})
    assert event["action"] == "write", message
    assert not tables.calculated and "Calculated" not in message
    saved = target.read_bytes()
    for invalid in [dict(sheet, fill_to=len(lookup) + 1), dict(sheet, notes=["fee"]), dict(sheet, rows=[[], []])]:
        diagnostic, event = send({"Rates table": invalid})
        assert event["action"] == "rejected" and target.read_bytes() == saved
        if "notes" in invalid:
            assert "notes" in diagnostic
    message, event = send({"Items": _report()["Items"]}, append=True)
    assert set(tables.calculated[target]) == {"Items"}
    book = xl.load_workbook(target, data_only=True)
    assert list(book["Rates table"].values) == list(map(tuple, lookup))
    assert book["Items"]["C32"].value == 5


def test_fill_is_compact_editable_and_visible_to_reader_and_later_query(tmp_path):
    tables, drafts = g.gdpval_tables.Tables(), {}
    tmp_path = tmp_path / "files"
    tmp_path.mkdir()
    request = {"write": "Stock.xlsx", "body": _report()}

    def write(data):
        return g.handle_reply(json.dumps(data), [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)

    msg, saved = write(request)
    assert saved["action"] == "write", msg
    assert json.loads(msg.split("Calculated values: ")[1])["Items"]["last_data_row"] == [31, 40, 5, 50]
    assert saved["sheet_rows"]["Items"] == 32
    assert drafts[request["write"]] == request["body"]
    path = tmp_path / request["write"]
    assert path in tables.calculated
    query = json.loads(tables.query("SELECT A,B,C,D FROM draft_1_s2 WHERE _row=32"))
    assert query["preview"] == [[31, 40, 5, 50]]
    msg, saved = write({"write": path.name, "append": True, "body": {"Audit": {"result": 1}}, "done": True})
    assert msg is None and saved["submitted"]
    raw, values = (xl.load_workbook(path, data_only=v) for v in (False, True))
    assert raw["Items"]["B32"].value == "=B31-$C$2"
    assert raw["Items"]["C32"].number_format.startswith('"$"')
    assert raw["Items"]["D33"].value == "=SUM(D2:D32)"
    assert list(values["Audit"].values)[1] == (31, 40, 5, 50)
    for day in range(1, 32):
        cost = [2, 3, 5][min(day, 3)-1]
        stock = 102 - 2 * day
        assert tuple(c.value for c in values["Items"][day+1]) == (day, stock, cost, stock * cost / 4)
    assert list(values["Report"].values) == [("Shipments", 31), ("Revenue", 2588.5)]
    assert write({"write": path.name, "body": {"Simple": [["Number"], ["=3+2"]]}})[1]["action"] == "write"
    assert path not in tables.calculated
    assert json.loads(tables.query("SELECT A FROM draft_1_s1 WHERE _row=2"))["preview"] == [["=3+2"]]


@pytest.mark.parametrize("expr", ["=B2/0", "=B3+1", "=Z9+1", "=A2:A1048576", "=A2:B2+1", "=[outside.xlsx]Data!A1",
                                  '=WEBSERVICE("https://example.invalid")', '=INDIRECT("A2")', '=A2&A2'])
def test_failed_fill_is_atomic_and_reports_the_coordinate(tmp_path, expr):
    tables, drafts = g.gdpval_tables.Tables(), {}
    name = "Backorders.xlsx"
    for value in ("=B2+1", expr):
        request = {"write": name, "body": {"Schedule": {"rows": [["ID", "Stock"], [1, 3], [2, value]], "fill_to": 5}}}
        feedback, event = g.handle_reply(json.dumps(request), [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)
        if value == "=B2+1":
            assert event["action"] == "write", feedback
            prior = (tmp_path / name).read_bytes()
    assert event["action"] == "rejected" and "B3" in feedback
    assert (tmp_path / name).read_bytes() == prior
    assert drafts[name]["Schedule"]["rows"][-1][-1] == "=B2+1"


@pytest.mark.parametrize("end", [True, 2.5, "4", -1, 2, 9999999])
def test_invalid_fill_bound_cannot_mutate_author_rows(end):
    original = [["V"], [1], ["=A2+1"]]
    with pytest.raises(ValueError):
        g.formats.render("Test.xlsx", {"Work": {"rows": original, "fill_to": end}})
    assert original == [["V"], [1], ["=A2+1"]]


@pytest.mark.parametrize("expr", ["=", "=1=1", '="units"'])
def test_no_empty_formulas_or_text_and_boolean_totals(expr):
    sheet = {"rows": [["A"], [2], [expr]], "fill_to": 3, "totals": ["A"]}
    with pytest.raises(g.formats.calculation.CalculationError):
        g.formats.render("Order.xlsx", {"Batches": sheet})


@pytest.mark.parametrize("source", ["0012", "#N/A", '="0012"'])
def test_ambiguous_text_and_errors_cannot_create_false_numeric_cache(source):
    rows = [["ID", "Amount"], [source, 1], ["NEXT", "=SUM(A2)"]]
    with pytest.raises(g.formats.calculation.CalculationError):
        g.formats.render("Lots.xlsx", {"Samples": {"rows": rows, "fill_to": 3}})


def test_lookup_keys_remain_text_when_another_argument_is_numeric():
    rows = [["ID", "Units", "Charge"], ["0012", 5, "=VLOOKUP(A2,Price!$A$2:$B$3,2,FALSE)*MAX(B2,0)"]]
    body = {"Items": {"rows": rows, "fill_to": 3}, "Price": [["ID", "Rate"], ["0012", 5], ["12", 9]]}
    book = xl.load_workbook(BytesIO(g.formats.render("Stock.xlsx", body)), data_only=True)
    assert list(book["Items"].values)[1:] == [("0012", 5, 25)] * 2


def test_query_data_is_never_reinterpreted_as_an_expression():
    tables = g.gdpval_tables.Tables()
    tables.query("""SELECT '=1/0' AS text, '#DIV/0!' AS label, 8 AS qty""")
    body = {"Orders": {"result": 1}, "Use": {"rows": [["Qty"], ["=Orders!$C$2*2"]], "fill_to": 3}}
    payload = g.formats.render("Batch.xlsx", body, results=tables.results)
    for mode in (False, True):
        book = xl.load_workbook(BytesIO(payload), data_only=mode)
        assert book["Orders"]["A2"].data_type == book["Orders"]["B2"].data_type == "s"
        assert book["Orders"]["A2"].value == "=1/0"
        assert book["Use"]["A3"].value == (16 if mode else "=Orders!$C$2*2")
    with pytest.raises(ValueError):
        g.formats.render("Batch.xlsx", {"Orders": {"result": 1, "fill_to": 3}}, results=tables.results)


@pytest.mark.parametrize("final", [True, False])
def test_fully_blank_calculated_workbook_cannot_be_saved_or_submitted(tmp_path, final):
    path = tmp_path / "files"
    path.mkdir()
    action = {"write": "Test.xlsx", "body": {"Tab": {"rows": [[None], ['=""']], "fill_to": 3}}}
    if final:
        action.update(done=True)
    with pytest.raises(g.formats.calculation.CalculationError, match="no visible values"):
        g.operate(action, [], path, g.gdpval_tables.Tables())
    assert not list(path.iterdir())


def test_calculation_changes_only_the_private_workspace():
    task = {"prompt": "Provide a stock workbook."}
    files = [("Count.txt", "8 bins")]
    original = g.public_task(task, files)
    assert "fill_to" in g.interface(files, calculate=True)
    assert "fill_to" not in g.interface([("Raw.xlsx", "")], calculate=True)
    assert "fill_to" not in original and original == g.public_task(task, files)


@pytest.mark.parametrize(("brief", "wanted"), [
    ("1. A DOCX with weekly meeting dates.\n2. A workbook of product names.", False),
    ("1. A PowerPoint for dispatch.\n2. A workbook showing stock by week.", True),
    ("1. A PDF memo.\n2. A month-by-month spreadsheet of shipments.", True),
])
def test_repeated_workbook_is_scoped_to_the_requested_file(brief, wanted):
    assert g._series_requested(brief, g._delivery_parts(brief)) is wanted


def test_unbalanced_workbook_json_retains_one_unexecuted_draft(tmp_path):
    text = json.dumps({"write": "Items.xlsx", "body": _report()}) + "}"
    feedback, event = g.handle_reply(text, [], tmp_path, g.gdpval_tables.Tables(), g.TraceRedactor(()), drafts={})
    assert "No cells were saved" in feedback and "fill_to" in feedback and "SQLite" not in feedback
    assert event["action"] == "rejected" and event["reply_excerpt"] == text
    assert not (tmp_path / "Items.xlsx").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["standalone", "inline", "export", "repair", "repeat", "copy", "literal"])
async def test_reading_saved_inputs_does_not_settle_failed_sheet(tmp_path, finish):
    from environments.benchmarks.harness_product.product import RecordingModel
    from harness.runtime.models import ScriptedModelAdapter, result_step

    pytest.importorskip("docx")
    request = "1. A Word document for dispatch.\n2. An Excel workbook showing capacity by week."
    source = "reference_files/stock.txt"
    (tmp_path / source).parent.mkdir()
    (tmp_path / source).write_text("Six vehicles per week.", encoding="utf8")
    task = dict(prompt=request, reference_files=[source], task_id="shipping")
    lookup = [["IDs", "Available"], *[[i, 6] for i in range(800)]]
    shared = {"write": "Logs.xlsx", "body": {"Vehicles": [["Field", "Count"], ["Vehicles", 6]], "Log": lookup}}
    calc = {"write": shared["write"], "append": True,
            "body": {"Plan": {"rows": [["Week", "Cumulative"], [1, 6], ["=A2+1", "=B2+Vehicles!$B$2"]],
                              "fill_to": 4}}}
    read = {"read": 1, "page": 1}
    peer = {"write": "Dispatch.docx", "body": "Review capacity weekly.", "done": finish != "standalone"}
    query = {"query": "SELECT 1 AS week, 6 AS total UNION ALL SELECT 2,12 UNION ALL SELECT 3,18"}
    actions = [read, shared, json.dumps(calc)[:-5], query, read, peer]
    if finish in ("repeat", "copy", "literal"):
        if finish == "literal":
            actions[2] = dict(calc, body={"Plan": []})
        name = "Copy.xlsx" if finish == "copy" else shared["write"]
        actions.insert(-1, dict(shared, write=name))
    if finish == "standalone":
        actions.append({"done": True})
    if finish in ("export", "repair"):
        if finish == "export":
            calc["body"]["Plan"] = {"result": 1}
        actions.append(dict(calc, done=True))
    agent = ScriptedModelAdapter([result_step(a if isinstance(a, str) else json.dumps(a)) for a in actions])
    agent.describe_actionless_length = False
    model = RecordingModel(agent, len(actions), ())
    model.workspace_actions = True
    out = tmp_path / "solve"
    run = await g.solve(task, tmp_path, out, model, recover_actions=True)
    for ctx in agent.calls[3:]:
        text, = [m["content"] for m in ctx.messages if m.get("content", "").startswith(
            "Dara context (workspace_observation):")]
        assert "unsaved" in text and "fill_to" in text and '"B2":6' in text
    assert len(agent.calls) == len(actions)
    saved = xl.load_workbook(out / "files/Logs.xlsx", data_only=True)
    if finish in ("standalone", "inline", "repeat", "copy", "literal"):
        assert run["status"] == "incomplete" and run["stop_reason"] == "unsaved_calculation"
        assert "Plan" not in saved and not run["worker_turns"][-1]["submitted"]
    else:
        assert run["status"] == "submitted" and saved["Plan"]["B4"].value == 18
    saved.close()


def test_single_fill_uses_same_validation_and_retains_draft_on_ambiguity(tmp_path):
    dest = tmp_path.resolve()
    tables = g.gdpval_tables.Tables()
    drafts = {}
    def send(a):
        return g.handle_reply(json.dumps(a), [], dest, tables, g.TraceRedactor(()), drafts=drafts)

    name = "Stock.xlsx"
    sheet = [["Day", "Batches"], [0, 5], ["=A2+1", "=B2*2"]]
    msg, event = send({"write": name, "body": {"Usage": sheet, "fill_to": 5}})
    assert event["sheet_rows"] == {"Usage": 5} and "Calculated values" in msg
    assert drafts[name]["Usage"] == {"rows": sheet, "fill_to": 5}
    assert xl.load_workbook(dest / name, data_only=True)["Usage"]["B5"].value == 40
    before = (dest / name).read_bytes()
    for bad, detail in [
            ({"X": sheet, "Y": sheet, "fill_to": 7}, "inside the intended worksheet"),
            ({"X": sheet[:2]+[["=A2+1"]], "fill_to": 7}, "Row 3 has 1"),
            ({"X": sheet[:2]+[["=A2+1","=B3+1"]], "fill_to": 7}, "B3: circular"),
            ({"X": sheet[:2]+[["=A2+1","=C2+1"]], "fill_to": 7}, "7 rows and 2 columns")]:
        hint, event = send({"write": name, "append": True, "body": bad})
        assert event["action"] == "rejected" and detail in hint
        assert (dest / name).read_bytes() == before
    msg, event = send({"append": True, "body": {"X": sheet}})
    assert event["action"] == "rejected" and "exact name" in msg


@pytest.mark.parametrize("expr", [
    '=SUMIF(A2:A3,">0")',
    '=SUMIF(B2:B3,IF(B2=1,1,0),A2:A3)',
    '=SUMIFS(A2:A3,B2:B3,1)',
    '=AVERAGEIF(B2:B3,1,A2:A3)',
    '=AVERAGEIFS(A2:A3,B2:B3,1)',
    '=SUMPRODUCT(B2:B3, (A2:A3))',
])
def test_numeric_text_cannot_inflate_conditional_or_product_totals(expr):
    rows = [["ID", "Flag", "Total"], ["0012", 1, None], ["0034", 1, expr]]
    with pytest.raises(g.formats.calculation.CalculationError, match="numeric text"):
        g.formats.render("Totals.xlsx", {"Orders": {"rows": rows, "fill_to": 3}})


def test_text_codes_are_valid_filters_on_separate_amount_columns():
    rows = [["ID", "Flag", "Units", "By ID", "Selected", "Weighted"],
            ["1200", 1, 7, None, None, None], ["3400", 1, 9, None, None, None],
            ["1200", 0, 5, '=SUMIF(A2:A4,"1200",C2:C4)', '=SUMIFS(C2:C4,A2:A4,"1200",B2:B4,1)',
             '=SUMPRODUCT(B2:B4,C2:C4)']]
    payload = g.formats.render("Totals.xlsx", {"Orders": {"rows": rows, "fill_to": 4}})
    book = xl.load_workbook(BytesIO(payload), data_only=True)
    assert list(book.active.values)[-1] == ("1200", 0, 5, 12, 7, 16)


@pytest.mark.parametrize("flag", ["0", "FALSE"])
def test_exact_range_can_have_unused_tail_without_rewriting_formula(flag):
    body = _report()
    row = body["Items"]["rows"][-1]
    row[2] = row[2].replace("$B$4,2,FALSE", f"$B$64,2,{flag}")
    payload = g.formats.render("Counts.xlsx", body)
    assert xl.load_workbook(BytesIO(payload))["Items"]["C3"].value == row[2]
    cached = xl.load_workbook(BytesIO(payload), data_only=True)
    assert [cached["Items"][f"C{i}"].value for i in (3, 4, 32)] == [3, 5, 5]


@pytest.mark.parametrize("expr", [
    "=VLOOKUP(9,Rate!A2:B50,2,FALSE)",
    "=VLOOKUP(1,Rate!A2:B50,2,TRUE)",
    "=VLOOKUP(1,Rate!A2:B50,3,FALSE)",
    "=VLOOKUP(1,Rate!A2:C50,2,FALSE)",
    "=VLOOKUP(1,Rate!A4:B50,2,FALSE)",
    "=VLOOKUP(1,Rate!A2:B5000,2,FALSE)",
    "=SUM(Rate!B2:B50)",
    "=Rate!B4",
])
def test_padded_lookup_does_not_hide_missing_values_or_overruns(expr):
    body = {"Rate": [["ID", "Price"], [1, 3], [2, 4]], "Order": {"rows": [["Cost"], [expr]], "fill_to": 2}}
    with pytest.raises(g.formats.calculation.CalculationError):
        g.formats.render("Counts.xlsx", body)
