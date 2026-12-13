"""XLSX table names are stable, visible-only, and bounded."""
from datetime import date
from hashlib import sha256

import duckdb
import pytest
from openpyxl import Workbook
from pyarrow.parquet import read_table

from harness.personal.transform_types import ENGINE, key
from harness.tools import workbook
from harness.tools.connectors.data import ReadonlySource, _connected, open_readonly, register_source, run_readonly
from harness.tools.transform_executor import run_transform


def _workbook(tmp_path):
    book = Workbook()
    book.active.title = "总表"
    book.active.append(("id", "amount", "day", "formula"))
    book.active.append(("P1", 67, date(2032, 4, 15), "=3+4"))
    hidden = book.create_sheet("private-hidden", 0)
    hidden.sheet_state = "hidden"
    hidden.append(("sentinel-do-not-display",))
    hidden.append((9000,))
    book.create_sheet("private-very-hidden").sheet_state = "veryHidden"
    for title, value in (("refunds-day", 11), ("refunds day", 12), ("甲", 13), ("乙", 14)):
        sheet = book.create_sheet(title)
        sheet.append(("id", "refund"))
        sheet.append(("P1", value))
    invalid = book.create_sheet("bad headers")
    invalid.append(("Code", "code"))
    wide = book.create_sheet("bad width")
    wide.cell(row=1, column=257, value="outside")
    path = tmp_path / "catalog.xlsx"
    book.save(path)
    return book, path


def test_visible_titles_get_unique_views_and_bad_sheets_preserve_primary(tmp_path):
    _, path = _workbook(tmp_path)
    existing = tmp_path / "external.csv"
    existing.write_bytes(b"v\n1\n")
    catalog = [register_source(existing, "csv", "sales_data", [], None)]
    meta = register_source(path, "xlsx", "Sales", catalog, None)
    assert meta["primary"] == "sales"
    assert meta["row_count"] == 1
    worksheets = {sheet["title"]: sheet for sheet in meta["worksheets"]}
    assert set(worksheets) == {"总表", "refunds-day", "refunds day", "甲", "乙", "bad headers", "bad width"}
    assert len(set(meta["tables"].values())) == 5
    assert "sales_data" not in meta["tables"].values()
    assert worksheets["总表"]["table"] == "sales"
    assert worksheets["refunds-day"]["table"] != worksheets["refunds day"]["table"]
    assert worksheets["甲"]["table"] != worksheets["乙"]["table"]
    assert worksheets["bad headers"]["reason"].startswith("worksheet must have distinct")
    assert worksheets["bad width"]["reason"] == "worksheet exceeds the supported dimensions"
    assert "private-hidden" not in repr(meta) and "sentinel-do-not-display" not in repr(meta)
    alias = worksheets["refunds-day"]["table"]
    with open_readonly([ReadonlySource(path, "xlsx", meta["primary"], meta["tables"])]) as con:
        out = run_readonly(con, f"SELECT amount - refund, CAST(day AS DATE), formula FROM sales JOIN {alias} USING (id)")
        assert out.rows == [(56, date(2032, 4, 15), None)]
        with pytest.raises(duckdb.CatalogException):
            run_readonly(con, 'SELECT * FROM "private-hidden"')


def test_view_limit_and_workspace_cell_budget_do_not_drop_primary(tmp_path, monkeypatch):
    book = Workbook()
    book.active.title = "Main"
    book.active.append(("unit",))
    book.active.append((1,))
    for index in range(workbook.MAX_VISIBLE_SHEETS + 1):
        extra = book.create_sheet(f"More_{index}")
        extra.append(tuple(f"field{column}" + "\t" * 120 + "x" for column in range(4)))
        extra.append((index + 2, 0, 0, 0))
    path = tmp_path / "limit.xlsx"
    book.save(path)
    meta = register_source(path, "xlsx", "main", [], None)
    assert meta["worksheet_list_limited"] and len(meta["worksheets"]) == workbook.MAX_VISIBLE_SHEETS
    assert "More_7" not in repr(meta)
    summary = _connected("main", meta, reused=False).summary
    assert '"More_6" → main_more_6' in summary and "omitted by the workbook limit" in summary
    assert len(summary) < 4000

    original = workbook._Budget
    monkeypatch.setattr(workbook, "_Budget", lambda: original(cells=5))
    bounded = register_source(path, "xlsx", "main", [], None)
    assert len(bounded["tables"]) == 2
    assert all("supported data range" in row["reason"] for row in bounded["worksheets"][2:])
    with open_readonly([ReadonlySource(path, "xlsx", "main", bounded["tables"])]) as con:
        assert run_readonly(con, 'SELECT sum(unit) FROM "main"').rows == [(1,)]


def test_new_single_title_map_and_legacy_alias_are_distinct_on_replay(tmp_path):
    book = Workbook()
    book.active.title = "sales"
    book.active.append(("amount",))
    book.active.append((33,))
    p = tmp_path / "sales.xlsx"
    book.save(p)
    modern = register_source(p, "xlsx", "sales", [], None)
    assert modern["tables"] == {"sheet:sales": "sales"}
    old_map = {"sales": "sales"}
    first = book.create_sheet("replacement", 0)
    first.append(("amount",))
    first.append((98,))
    book.save(p)
    for table_map, expected in ((modern["tables"], 33), (old_map, 98), (None, 98)):
        registered = register_source(p, "xlsx", "unused", [], {"table": "sales", "tables": table_map})
        with open_readonly([ReadonlySource(p, "xlsx", "sales", registered["tables"])]) as con:
            assert run_readonly(con, "SELECT amount FROM sales").rows == [(expected,)]
    book["sales"].sheet_state = "hidden"
    book.save(p)
    with pytest.raises(ValueError, match="previously connected worksheet is unavailable"):
        open_readonly([ReadonlySource(p, "xlsx", "sales", modern["tables"])])


def test_legacy_transform_manifest_replay_keeps_first_visible_sheet_and_pipeline_identity(tmp_path):
    book = Workbook()
    book.active.title = "LegacyMain"
    book.active.append(("amount",))
    book.active.append((33,))
    extra = book.create_sheet("Other")
    extra.append(("amount",))
    extra.append((98,))
    path = tmp_path / "sales.xlsx"
    book.save(path)
    pipeline = {"sources": {"sales": str(path)}, "output_model": "output",
                "models": [{"name": "output", "layer": "fct", "sql": "SELECT amount FROM source('legacy', 'sales')",
                            "parameters": {}}]}
    inputs = {"sales": {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest(), "revision": 1}}
    output = tmp_path / "out.parquet"
    original = run_transform({"pipeline": pipeline, "inputs": inputs, "output_path": str(output)})
    assert original["pipeline_version"] == key([ENGINE, pipeline])
    assert read_table(output).to_pylist() == [{"amount": 33}]
    explicit = pipeline | {"worksheets": {"sales": "Other"}}
    other = tmp_path / "other.parquet"
    revised = run_transform({"pipeline": explicit, "inputs": inputs, "output_path": str(other)})
    assert revised["pipeline_version"] == key([ENGINE, explicit]) != original["pipeline_version"]
    assert read_table(other).to_pylist() == [{"amount": 98}]
