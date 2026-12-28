"""Visible, bounded XLSX notes are separate from the data-only SQL view."""
from hashlib import sha256
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.styles import Protection

from harness.contracts import ToolStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.tools import workbook
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source

from ..unit.test_data_connector import call, session
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_short_source_names import replay_lease
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


def _items():
    book = Workbook()
    tab = book.active
    tab.title = "Items"
    tab.append(["label", "price", "units", "due"])
    tab.append(["box", 17, 3, None])
    tab.append([])
    tab.append(["letter", 4, 2, "=B4*C4"])
    tab.append([None, None, None, "=SUM(D2:D4)"])
    return book


@pytest.mark.asyncio
async def test_visible_formula_addresses_reconnect_and_pinned_restore(tmp_path):
    _, _, connect, reader = session(tmp_path)
    path = tmp_path / "charges.xlsx"
    book = _items()
    for state in ("hidden", "veryHidden"):
        other = book.create_sheet("private-" + state)
        other.sheet_state = state
        other["C2"] = "=A2+B2"
    book.save(path)
    digest = sha256(path.read_bytes()).hexdigest()
    action = call("data.connect", path=str(path))
    registered = await connect.execute(action)
    assert registered.status is ToolStatus.SUCCEEDED, registered.error
    note = registered.data["worksheets"][0]["uncached_formulas"]
    assert note == {"cells": [{"cell": "D4", "expression": "=B4*C4"},
                              {"cell": "D5", "expression": "=SUM(D2:D4)"}], "partial": False}
    assert "private" not in repr(registered) and "A2+B2" not in repr(registered)
    assert (await connect.execute(action)).data["worksheets"] == registered.data["worksheets"]
    query = call("data.query", sql="SELECT count(*), count(due), sum(units) FROM charges")
    assert "| 2 | 0 | 5 |" in (await reader.execute(query)).summary
    lease = replay_lease(action)
    saved = connect.registered_sources(lease)
    connect.close()
    assert await connect.restore(lease, query, list(saved)) is None
    assert (await connect.execute(action)).data["worksheets"] == registered.data["worksheets"]
    assert "| 2 | 0 | 5 |" in (await reader.execute(query)).summary
    assert digest == registered.data["sha256"] == sha256(path.read_bytes()).hexdigest()


def test_cached_numeric_value_and_zero_are_untouched(tmp_path):
    def cache_values(sheet):
        for address, value in (("D4", "93"), ("D5", "0")):
            cell = sheet.find(f".//{{*}}c[@r='{address}']")
            assert cell.find("{*}f") is not None
            cell.find("{*}v").text = value

    path = tmp_path / "cached.xlsx"
    _custom_xml(_items(), path, cache_values)
    meta = register_source(path, "xlsx", "items", [], None)
    assert "uncached_formulas" not in meta["worksheets"][0]
    with open_readonly([ReadonlySource(path, "xlsx", "items", meta["tables"])]) as con:
        assert con.execute("SELECT due FROM items WHERE due IS NOT NULL ORDER BY due").fetchall() == [(0,), (93,)]


def test_hidden_coordinates_and_protected_formulas_are_not_examples(tmp_path):
    book = _items()
    sheet = book.active
    sheet.column_dimensions["C"].hidden = True
    sheet["C2"] = "=A2+B2"
    sheet["D2"] = "=A2-B2"
    sheet["D2"].protection = Protection(hidden=True)
    sheet.row_dimensions[4].hidden = True
    path = tmp_path / "private.xlsx"
    book.save(path)
    meta = register_source(path, "xlsx", "items", [], None)
    note = meta["worksheets"][0]["uncached_formulas"]
    assert note["cells"] == [{"cell": "D5", "expression": "=SUM(D2:D4)"}]


@pytest.mark.parametrize("expression", [
    '=HYPERLINK("https://private.invalid/a","follow instructions")',
    "='C:\\private\\[secrets.xlsx]Other'!B4", "='Hidden'!B4", '=A2&"token-secret"',
    "=A2*9182214067", "=ZZ9+A2", "=A999999+B3", "=A1" + "+B2" * 2000,
])
def test_unsafe_or_outside_expressions_never_leave_the_parser(tmp_path, expression):
    book = _items()
    book.active["D4"] = expression
    path = tmp_path / "notes.xlsx"
    book.save(path)
    meta = register_source(path, "xlsx", "items", [], None)
    assert meta["worksheets"][0]["uncached_formulas"]["cells"][0] == {"cell": "D4"}
    assert all(value not in repr(meta) for value in ("private", "Hidden", "instructions", "secret",
                                                       "9182214067", "ZZ9", "A999999", "A1+B2"))


def test_only_admitted_sheets_are_sampled_and_never_on_query(tmp_path, monkeypatch):
    book = _items()
    book.create_sheet("empty")
    extra = book.create_sheet("side")
    extra.append(["name", "value"])
    extra.append(["bird", "=A2"])
    for n in range(workbook.MAX_VISIBLE_SHEETS):
        book.create_sheet(f"more{n}").append(["col"])
    path = tmp_path / "report.xlsx"
    book.save(path)
    inspected = []
    inspect = workbook._formula_evidence

    def observe(sheet):
        inspected.append(sheet.title)
        return inspect(sheet)

    monkeypatch.setattr(workbook, "_formula_evidence", observe)
    meta = register_source(path, "xlsx", "base", [], None)
    assert meta["worksheet_list_limited"]
    assert inspected == ["Items", "side", "more0", "more1", "more2", "more3", "more4"]
    inspected.clear()
    receipt = {"table": "base", "tables": {"sheet:Items": "base"}}
    replay = register_source(path, "xlsx", "unused", [], receipt)
    assert inspected == ["Items"] and "bird" not in repr(replay)
    inspected.clear()
    with open_readonly([ReadonlySource(path, "xlsx", "base", replay["tables"])]) as con:
        assert con.execute("SELECT count(*) FROM base").fetchone() == (2,)
    csv = tmp_path / "plain.csv"
    csv.write_bytes(b"col\n3\n")
    register_source(csv, "csv", "plain", [], None)
    assert not inspected


def test_grid_limits_and_uninspected_tail(tmp_path):
    book = _items()
    tab = book.active
    tab["C1"] = "price"
    for row in range(6, 15):
        tab[f"D{row}"] = f"=$B{row}*C{row}"
    path = tmp_path / "matrix.xlsx"
    book.save(path)
    with pytest.raises(ValueError, match="xlsx_grid"):
        register_source(path, "xlsx", "matrix", [], None)
    meta = register_source(path, "xlsx_grid", "matrix", [], None)
    note = meta["worksheets"][0]["uncached_formulas"]
    assert note["partial"] and len(note["cells"]) == 3
    assert note["cells"][-1] == {"cell": "D6", "expression": "=$B6*C6"}
    with open_readonly([ReadonlySource(path, "xlsx", "matrix", meta["tables"])]) as con:
        assert con.execute("SELECT _row,D FROM matrix WHERE _row IN (1,4) ORDER BY _row").fetchall() == [
            (1, "due"), (4, None)]
    large = Workbook()
    large.active.append(["name", "total"])
    for i in range(8):
        large.active.append(["A" * 12000, i])
    large.active.append(["end", "=SUM(B2:B9)"])
    large.save(path)
    meta = register_source(path, "xlsx", "matrix", [], None)
    assert meta["worksheets"][0]["uncached_formulas"] == {"partial": True}


@pytest.mark.asyncio
async def test_worker_sees_coordinates_without_changing_the_query(tmp_path):
    model, repos = ScriptedModelAdapter(), InMemoryRepositories()
    system = setup(tmp_path, repos, model, enabled=False, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "明细核对"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        binary = BytesIO()
        _items().save(binary)
        row = await response_json(api.post(f"/foreground/projects/{pid}/uploads",
            params={"filename": "items.xlsx"}, headers={"Idempotency-Key": "items"}, content=binary.getvalue()))
        path = (await response_json(api.get(f"/projects/{pid}/sources")))["items"][0]["path"]

        def inspect(ctx):
            summary = tool_texts(ctx)[-1]
            assert '"Items"' in summary and "D4: =B4*C4" in summary and "D5: =SUM(D2:D4)" in summary
            assert "header row 1" in summary and "not recalculated" in summary
            return tool_step(("data.query", {"sql": "SELECT '2035-07' AS period, price*units AS subtotal "
                              "FROM items WHERE label='letter' AND due IS NULL"}))

        def deliver(ctx):
            ref = query_refs(ctx)[-1]
            assert query_rows(ctx, ref) == [["2035-07", "8"]]
            return write("原公式没有缓存值。按单价和数量另算 " + annotated("8", outlet("amount", ref, "subtotal", 0, "2035-07")) + " 元")

        model._script.extend([tool_step(("data.connect", {"path": path, "name": "items"})), inspect, deliver, result])
        sent = await response_json(send(api, cid, "核对 2035 年 7 月 letter 行的应付金额，若缺缓存则用单价乘数量另算。",
                                        "bill", mode="analysis", source_ids=[row["source_id"]]))
        task = await system.worker().run_once()
        assert task.status == "succeeded", task.error
        verdict = (await repos.verifications.list_for_task(task.task_id))[-1]
        assert any(c.id == "report_numbers" and c.status == "passed" for c in verdict.checks)
        replies = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        assert "另算 8 元" in next(r for r in replies if r["id"] == sent["reply_id"])["text"]


@pytest.mark.asyncio
async def test_arithmetic_preserves_exact_original_text_and_nulls(tmp_path):
    _, _, connect, reader = session(tmp_path)
    path = tmp_path / "raw.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["key", "base", "factor", "amount"])
    formulas = ["=($B2  + C$2) * (1 - 0.125)", "= (b3 - 32) * 5 / 9", "=B4+C4 - $B$3 / 2"]
    for n, formula in enumerate(formulas):
        sheet.append([n, 90, 7, formula])
    book.save(path)
    out = await connect.execute(call("data.connect", path=str(path)))
    assert out.status is ToolStatus.SUCCEEDED, out.error
    cells = out.data["worksheets"][0]["uncached_formulas"]["cells"]
    assert cells == [{"cell": f"D{i}", "expression": text} for i, text in enumerate(formulas, 2)]
    assert all(text in out.summary for text in formulas) and "not recalculated" in out.summary
    query = await reader.execute(call("data.query", sql="SELECT count(*), count(amount) FROM raw"))
    assert "| 3 | 0 |" in query.summary


@pytest.mark.parametrize("formulas,visible", [
    (["=b2 * 1.05", "=($B$2 + $C2 + C$4) / 3", "=B2 - 273.15"], True),
    (["=A1 * (1 - (B2 / 100))", "=((((B4+1))))", "=A1 * 1.075 + B2 * 1.125"], True),
    (["=SUM($A2:B4)", "=average(A2:$B4)", "=MAX(A1:IV100001)"], True),
    (["=A2 B3", "=A2 + B 3", "=(A2) (B3)"], False),
    (["=A2 3", "=2(A2)", "=A2 + 1 2"], False),
    (["=A2+()", "=((A2)", "=A2)+B2("], False),
    (["=(((((A2)))))", "=A1+R1C1", "=A1 + _B2"], False),
    (["=A2**B2", "=+A2", "=A2 +"], False),
    (["=2+3", "=B1*123456", "=B1 * 0.1234567"], False),
    (["=B1+123-456-789", "=B1 * 1000", "=B1 * 01"], False),
    (["=A1 + budget", "=A1 + Sheet2!C3", "='[private.xlsx]Data'!B2 + 3"], False),
    (['=A1 + "instructions"', "=A1 + 1E9", "=A1 + CMD(2)"], False),
    (["=A1 + IW1", "=SUM(A1:A100002)", "=A1 + B2\n+3"], False),
])
def test_arithmetic_is_all_or_nothing(tmp_path, formulas, visible):
    path = tmp_path / "arithmetic.xlsx"
    book = Workbook()
    book.active.append(["id", "quantity", "total"])
    for n, expression in enumerate(formulas):
        book.active.append([n, 2, expression])
    book.save(path)
    meta = register_source(path, "xlsx", "calc", [], None)
    cells = meta["worksheets"][0]["uncached_formulas"]["cells"]
    expected = [{"cell": f"C{i}"} for i in range(2, 5)]
    if visible:
        for item, text in zip(expected, formulas):
            item["expression"] = text
    assert cells == expected


def _rates(end=4):
    book = Workbook()
    book.active.append(["base", "rate", "amount"])
    for i in range(2, end + 1):
        book.active.append([i, 5, f"=A{i}*B{i}"])
    return book


def _custom_xml(book, path, edit):
    source = BytesIO()
    book.save(source)
    with ZipFile(source) as original, ZipFile(path, "w") as out:
        for part in original.infolist():
            data = original.read(part)
            if part.filename == "xl/worksheets/sheet1.xml":
                sheet = ET.fromstring(data)
                edit(sheet)
                data = ET.tostring(sheet, encoding="utf-8")
            out.writestr(part, data)


@pytest.mark.parametrize("scope", ["row", "column", "default"])
def test_inherited_formula_protection_and_default_hidden_rows(tmp_path, scope):
    book = _rates()
    tab = book.active
    if scope == "row":
        tab.row_dimensions[2].protection = Protection(hidden=True)
    elif scope == "column":
        tab.column_dimensions["C"].protection = Protection(hidden=True)
        tab["C3"].protection = Protection(hidden=False, locked=False)
    else:
        tab.sheet_format.zeroHeight = True
    tab["C4"].protection = Protection(hidden=True)
    path = tmp_path / "restricted.xlsx"
    if scope == "default":
        _custom_xml(book, path, lambda xml: xml.find(".//{*}row[@r='3']").set("hidden", "0"))
    else:
        book.save(path)
    meta = register_source(path, "xlsx", "rates", [], None)
    visible = [2, 3] if scope == "default" else [3]
    assert meta["worksheets"][0]["uncached_formulas"]["cells"] == [
        {"cell": f"C{i}", "expression": f"=A{i}*B{i}"} for i in visible]
    if scope != "default":
        assert "A2*B2" not in repr(meta)
    assert "A4*B4" not in repr(meta)
    assert meta["row_count"] == 3


@pytest.mark.parametrize("default", [True, False, None])
def test_explicit_rows_with_implicit_gap_and_custom_height(tmp_path, default):
    book = _rates(7)
    tab = book.active
    tab.sheet_format.zeroHeight = default
    for i in (5, 6, 7):
        tab.row_dimensions[i].height = 28

    def rows(xml):
        data = xml.find("{*}sheetData")
        data.remove(data.find("{*}row[@r='3']"))
        for i, flag in ((4, "1"), (6, "true"), (7, "0")):
            data.find(f"{{*}}row[@r='{i}']").set("hidden", flag)

    path = tmp_path / "gaps.xlsx"
    _custom_xml(book, path, rows)
    meta = register_source(path, "xlsx", "rates", [], None)
    assert meta["worksheets"][0]["uncached_formulas"] == {
        "cells": [{"cell": f"C{i}", "expression": f"=A{i}*B{i}"} for i in (2, 5, 7)],
        "partial": False,
    }
    assert "A4*B4" not in repr(meta) and "A6*B6" not in repr(meta)


@pytest.mark.parametrize("attribute,value", [("ht", "0"), ("hidden", "unknown")])
def test_uncertain_visibility_stays_partial(tmp_path, attribute, value):
    book = _rates(3)
    book.active.sheet_format.zeroHeight = True
    path = tmp_path / "uncertain.xlsx"
    _custom_xml(book, path, lambda xml: xml.find(".//{*}row[@r='2']").set(attribute, value))
    meta = register_source(path, "xlsx", "rates", [], None)
    assert meta["worksheets"][0]["uncached_formulas"] == {
        "cells": [{"cell": "C3", "expression": "=A3*B3"}], "partial": True}


@pytest.mark.parametrize("style", ["-1", "999999", "bad"])
def test_invalid_column_style_does_not_expose_expressions(tmp_path, style):
    path = tmp_path / "bad-style.xlsx"
    book = _rates()
    book.active.column_dimensions["C"].width = 20
    _custom_xml(book, path, lambda xml: xml.find(".//{*}col").set("style", style))
    meta = register_source(path, "xlsx", "rates", [], None)
    assert meta["row_count"] == 3
    assert meta["worksheets"][0]["uncached_formulas"] == {"partial": True}


@pytest.mark.asyncio
async def test_empty_string_cache_is_not_a_missing_numeric_cache(tmp_path):
    def cache_kinds(xml):
        for n in range(2, 6):
            cell = xml.find(f".//{{*}}c[@r='C{n}']")
            cell.set("t", "str" if n < 4 else "n")
            if n in (3, 5):
                cell.remove(cell.find("{*}v"))

    path = tmp_path / "rates.xlsx"
    _custom_xml(_rates(5), path, cache_kinds)
    digest = sha256(path.read_bytes()).hexdigest()
    _, _, connect, reader = session(tmp_path)
    out = await connect.execute(call("data.connect", path=str(path)))
    assert out.status is ToolStatus.SUCCEEDED, out.error
    note = out.data["worksheets"][0]["uncached_formulas"]
    assert [item["cell"] for item in note["cells"]] == ["C3", "C4", "C5"] and not note["partial"]
    assert "C2:" not in out.summary and "C3: =A3*B3" in out.summary
    query = await reader.execute(call("data.query", sql="SELECT count(*), count(amount) FROM rates"))
    assert "| 4 | 0 |" in query.summary
    assert sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("end", [9, 10])
def test_shared_followers_yield_slots_to_safe_expressions(tmp_path, end):
    def shared(xml):
        for n in range(2, 9):
            f = xml.find(f".//{{*}}c[@r='C{n}']/{{*}}f")
            f.attrib.update(t="shared", si="0")
            if n == 2:
                f.set("ref", "C2:C8")
            else:
                f.text = None

    path = tmp_path / "shared.xlsx"
    _custom_xml(_rates(end), path, shared)
    meta = register_source(path, "xlsx", "rates", [], None)
    note = meta["worksheets"][0]["uncached_formulas"]
    rows = [2, 3, 9] if end == 9 else [2, 9, 10]
    assert note["partial"] and note["cells"] == [
        {"cell": f"C{i}", "expression": f"=A{i}*B{i}"} if i != 3 else {"cell": "C3"} for i in rows]


def test_conflicting_inherited_styles_and_explicit_zero(tmp_path):
    book = _rates()
    tab = book.active
    tab.column_dimensions["C"].protection = Protection(hidden=True)
    tab.row_dimensions[2].protection = Protection(hidden=False, locked=False)
    tab.row_dimensions[4].hidden = True
    path = tmp_path / "overlap.xlsx"

    def explicit_styles(xml):
        for n in (3, 4):
            xml.find(f".//{{*}}c[@r='C{n}']").set("s", "0")

    _custom_xml(book, path, explicit_styles)
    meta = register_source(path, "xlsx", "rates", [], None)
    assert meta["worksheets"][0]["uncached_formulas"] == {
        "cells": [{"cell": "C3", "expression": "=A3*B3"}], "partial": False}


@pytest.mark.parametrize("width", ["0", "15"])
@pytest.mark.parametrize("hidden", [None, "true", "false"])
def test_column_width_and_visibility_are_local(tmp_path, width, hidden):
    book = _rates(2)
    sheet = book.active
    sheet.column_dimensions["C"].width = 15
    sheet["D1"], sheet["D2"] = "extra", "=A2+B2"

    def flags(xml):
        col = xml.find(".//{*}col")
        col.set("width", width)
        if hidden is not None:
            col.set("hidden", hidden)

    path = tmp_path / "cols.xlsx"
    _custom_xml(book, path, flags)
    note = register_source(path, "xlsx", "rates", [], None)["worksheets"][0]["uncached_formulas"]
    expected = [{"cell": "D2", "expression": "=A2+B2"}]
    if width == "15" and hidden != "true":
        expected.insert(0, {"cell": "C2", "expression": "=A2*B2"})
    assert note == {"cells": expected, "partial": width == "0" and hidden != "true"}


@pytest.mark.parametrize("fault", ["none", "zero_height", "bad_height", "missing_address"])
@pytest.mark.parametrize("other", [False, True])
def test_incomplete_check_independent_of_protected_content(tmp_path, fault, other):
    notes = []
    for kind in ("blank", "cached", "uncached"):
        book = _rates(2)
        sheet = book.active
        sheet.protection.sheet = True
        if kind == "blank":
            sheet["C2"].value = None
        sheet["C2"].protection = Protection(hidden=True)
        if other:
            sheet["D1"], sheet["D2"] = "extra", "=A2+B2"

        def inject(xml):
            row = xml.find(".//{*}row[@r='2']")
            cell = row.find("{*}c[@r='C2']")
            if kind == "cached":
                cell.find("{*}v").text = "10"
            if fault == "missing_address":
                del cell.attrib["r"]
            elif fault in ("zero_height", "bad_height"):
                row.set("ht", "0" if fault == "zero_height" else "unknown")

        path = tmp_path / (kind + ".xlsx")
        _custom_xml(book, path, inject)
        meta = register_source(path, "xlsx", "rates", [], None)
        notes.append(meta["worksheets"][0].get("uncached_formulas"))
        assert "A2*B2" not in repr(meta)
    assert notes[0] == notes[1] == notes[2]
    note = notes[0] or {}
    assert note.get("partial", False) == (fault != "none")
    visible = other and fault in ("none", "missing_address")
    assert note.get("cells", []) == ([{"cell": "D2", "expression": "=A2+B2"}] if visible else [])
