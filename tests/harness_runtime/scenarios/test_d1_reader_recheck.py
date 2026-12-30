"""Regression cases for explicit delimited headers and irregular workbook replay."""
import pytest
from openpyxl import Workbook

from harness.contracts import ToolStatus
from harness.tools import workbook
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source

from ..unit.test_data_connector import call, session
from .test_short_source_names import replay_lease


@pytest.mark.parametrize("kind,sep", [("csv", ","), ("tsv", "\t")])
def test_explicit_header_text_and_numeric_labels(tmp_path, kind, sep):
    path = tmp_path / f"values.{kind}"
    for enc in ("utf-8-sig", "gb18030"):
        path.write_bytes("名称,地点\r\n甲,深圳\r\n乙,北京\r\n".replace(",", sep).encode(enc))
        meta = register_source(path, kind + "_text", "places", [], None)
        assert [col["name"] for col in meta["columns"]] == ["名称", "地点"]
        with open_readonly([ReadonlySource(path, kind, "places", meta["tables"])]) as con:
            assert con.execute("SELECT * FROM places ORDER BY 2 DESC").fetchall() == [("甲", "深圳"), ("乙", "北京")]
    path.write_bytes("2023,2024\n1,2\n3,4\n".replace(",", sep).encode())
    assert register_source(path, kind, "years", [], None)["row_count"] == 3
    meta = register_source(path, kind + "_text", "years", [], None)
    assert [col["name"] for col in meta["columns"]] == ["2023", "2024"]
    assert meta["row_count"] == 2


@pytest.mark.parametrize("first", ["", ",地点", "名称,名称", "名称, ,地点", "名称, ", "Name,name"])
def test_text_header_never_skips_or_invents_labels(tmp_path, first):
    path = tmp_path / "places.csv"
    for enc in ("utf-8", "gb18030"):
        path.write_bytes((first + "\n甲,深圳\n乙,北京\n").encode(enc))
        with pytest.raises(ValueError):
            register_source(path, "csv_text", "places", [], None)


def _mixed(path):
    book = Workbook()
    book.active.title = "Overview"
    book.active.append(["total"])
    book.active.append([9])
    detail = book.create_sheet("Detail")
    detail.append(["key"])
    detail.append(["A"])
    detail.append([])
    detail.append(["B", 9])
    book.save(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
async def test_incomplete_workbook_does_not_claim_grid_success(tmp_path, restore):
    _, _, connect, reader = session(tmp_path)
    path = tmp_path / "book.xlsx"
    _mixed(path)
    action = call("data.connect", path=str(path))
    lease = replay_lease(action)
    query = call("data.query", sql="SELECT total FROM book")
    first = await connect.execute(action)
    assert first.data["tables"] == {"sheet:Overview": "book"}
    saved = connect.registered_sources(lease)
    if restore:
        connect.close()
        assert await connect.restore(lease, query, list(saved)) is None
    retry = await connect.execute(call("data.connect", path=str(path), xlsx_grid=True))
    assert retry.status is ToolStatus.FAILED and "xlsx_grid" in retry.error.message
    assert connect.registered_sources(lease) == saved
    assert "| 9 |" in (await reader.execute(query)).summary


@pytest.mark.asyncio
@pytest.mark.parametrize("regular", [False, True])
async def test_explicit_grid_and_equivalent_regular_reconnect(tmp_path, regular):
    _, _, connect, _ = session(tmp_path)
    path = tmp_path / "sheet.xlsx"
    if regular:
        book = Workbook()
        book.active.append(["name"])
        book.active.append(["item"])
        book.save(path)
    else:
        _mixed(path)
    action = call("data.connect", path=str(path), xlsx_grid=not regular)
    first = await connect.execute(action)
    assert first.status is ToolStatus.SUCCEEDED
    lease = replay_lease(action)
    saved = connect.registered_sources(lease)
    connect.close()
    assert await connect.restore(lease, call("data.query", sql="SELECT 1"), list(saved)) is None
    for flags in ({}, {"xlsx_grid": True}):
        retry = await connect.execute(call("data.connect", path=str(path), **flags))
        assert retry.data["tables"] == first.data["tables"]
    if not regular:
        assert "grid:Detail" in first.data["tables"]
        bad = await connect.execute(call("data.connect", path=str(path), xlsx_grid=False))
        assert bad.status is ToolStatus.FAILED


@pytest.mark.asyncio
async def test_retry_same_grid_request_with_an_empty_sheet(tmp_path):
    _, _, connect, _ = session(tmp_path)
    path = tmp_path / "empty-sheet.xlsx"
    book = Workbook()
    book.active.append(["units"])
    book.active.append([13])
    book.create_sheet("Empty")
    book.save(path)
    action = call("data.connect", path=str(path), xlsx_grid=True)
    first = await connect.execute(action)
    assert first.status is ToolStatus.SUCCEEDED and len(first.data["tables"]) == 1
    lease = replay_lease(action)
    saved = connect.registered_sources(lease)
    for restore in (False, True):
        if restore:
            connect.close()
            assert await connect.restore(lease, call("data.query", sql="SELECT 1"), list(saved)) is None
        retry = await connect.execute(action)
        assert retry.status is ToolStatus.SUCCEEDED, retry.error
        assert retry.data["tables"] == first.data["tables"]
        assert connect.registered_sources(lease) == saved


@pytest.mark.asyncio
async def test_grid_opt_in_survives_replay_when_optional_retry_is_listed_first(tmp_path):
    from dataclasses import replace

    _, _, connect, _ = session(tmp_path)
    path = tmp_path / "empty-tab.xlsx"
    b = Workbook()
    b.active.append(["units"])
    b.active.append([3])
    b.create_sheet("Empty")
    b.save(path)
    action = call("data.connect", path=str(path), xlsx_grid=True)
    first = await connect.execute(action)
    retry = await connect.execute(call("data.connect", path=str(path)))
    assert first.status is retry.status is ToolStatus.SUCCEEDED
    assert first.data["tables"] == retry.data["tables"]
    lease = replay_lease(action)
    original, = connect.registered_sources(lease)
    omitted = replace(original, grid_requested=False)
    restore_call = call("data.query", sql="SELECT 1")
    for records in ([original, omitted], [omitted, original], [omitted]):
        connect.close()
        assert await connect.restore(lease, restore_call, records) is None
        again = await connect.execute(action)
        if original in records:
            assert again.status is ToolStatus.SUCCEEDED
            assert again.data["tables"] == first.data["tables"]
            assert connect.registered_sources(lease) == (original,)
        else:
            assert again.status is ToolStatus.FAILED and "xlsx_grid" in again.error.message


def test_switch_layout_only_reads_one_worksheet_stream(tmp_path, monkeypatch):
    path = tmp_path / "late.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["identifier"])
    for i in range(1000):
        sheet.append([str(i)])
    sheet.append(["open", 42])
    sheet.append(["closed", 0])
    book.save(path)
    with workbook._visible_sheets(path) as visible:
        reader = type(visible[0])
    reads = []
    original = reader.values

    def values(sheet):
        reads.append(sheet.title)
        return original.__get__(sheet)

    monkeypatch.setattr(reader, "values", property(values))
    tables, _ = workbook.excel_tables(path, grid_fallback=True)
    assert reads == ["Sheet"]
    assert tables["Sheet"].num_rows == 1003
    assert tables["Sheet"]["B"].slice(1001).to_pylist() == ["42", "0"]


@pytest.mark.parametrize("limit", ["text_bytes", "scan_slots"])
def test_late_grid_fallback_spends_each_slot_once(tmp_path, monkeypatch, limit):
    path = tmp_path / "mixed.xlsx"
    _mixed(path)
    # Overview consumes 5 bytes. Detail adds key,A,B,9 = 6 bytes and 1+1+1+2 scan slots.
    exact = {"text_bytes": 11, "scan_slots": 5}[limit]
    original = workbook._Budget
    for allowance in (exact, exact - 1):
        monkeypatch.setattr(workbook, "_Budget", lambda: original(**{limit: allowance}))
        sheets, _ = workbook.excel_tables(path, grid_fallback=True)
        if allowance == exact:
            assert not isinstance(sheets["Detail"], str), sheets["Detail"]
            pinned, _ = workbook.excel_tables(path, ["Overview", "Detail"], grid_titles=["Detail"])
            assert sheets["Detail"].equals(pinned["Detail"])
            assert sheets["Detail"].to_pydict() == {"_row": [1, 2, 3, 4], "A": ["key", "A", None, "B"],
                                                     "B": [None, None, None, "9"]}
        else:
            assert "limit" in sheets["Detail"]
