from io import BytesIO
from zipfile import ZipFile

from openpyxl import Workbook
import pytest

from environments.benchmarks.harness_product import sheet_batch_grader
from environments.benchmarks.harness_product.sheet_batch_workbook import WorkbookView


def book(formula=None):
    wb = Workbook()
    wb.active["A1"] = 2
    if formula:
        wb.active["A2"] = formula
    raw = BytesIO()
    wb.save(raw)
    return raw.getvalue()


def foreign_part(raw, name, xml):
    copy = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(copy, "w") as output:
        for part in original.infolist():
            output.writestr(part, original.read(part))
        output.writestr(name, xml)
    return copy.getvalue()


def test_host_book_requires_plain_parts_and_safe_formulas():
    sheet_batch_grader._host_workbook(book("=SUM(A1)"))
    with pytest.raises(ValueError):
        sheet_batch_grader._host_workbook(book('=WEBSERVICE("https://invalid.example/")'))
    for name in ("xl/drawings/vmlDrawing1.vml", "xl/connections.xml", "xl/vbaProject.bin"):
        with pytest.raises(ValueError):
            sheet_batch_grader._host_workbook(foreign_part(book(), name, "<foreign/>"))
    external = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
    <Relationship Type="test/hyperlink" Target="https://invalid.example/" TargetMode="External"/>
    </Relationships>'''
    with pytest.raises(ValueError):
        sheet_batch_grader._host_workbook(foreign_part(book(), "xl/worksheets/_rels/sheet1.xml.rels", external))

    with ZipFile(BytesIO(book()), "r") as original:
        linked = BytesIO()
        with ZipFile(linked, "w") as output:
            for part in original.infolist():
                body = original.read(part)
                if part.filename == "xl/_rels/workbook.xml.rels":
                    body = body.replace(b'Target="/xl/worksheets/sheet1.xml"', b'Target="https://invalid.example/sheet"')
                output.writestr(part, body)
    with pytest.raises(ValueError):
        sheet_batch_grader._host_workbook(linked.getvalue())


def test_host_submission_must_replay_exactly(tmp_path):
    raw = book()
    reply = '{"action":"edit","edits":[{"sheet":"Sheet","cell":"A2","formula":"=SUM(A1)"}]}'
    (tmp_path / "host-edit.json").write_text(reply, encoding="utf-8")
    workbook = WorkbookView(raw)
    try:
        candidate = workbook.patched([{"sheet": "Sheet", "cell": "A2", "formula": "=SUM(A1)"}])
    finally:
        workbook.close()
    sheet_batch_grader._host_replay(tmp_path, raw, candidate)
    with pytest.raises(ValueError):
        sheet_batch_grader._host_replay(tmp_path, raw, book("=SUM(A1)"))
    with pytest.raises(ValueError):
        sheet_batch_grader._host_replay(tmp_path, raw, foreign_part(candidate, "custom.xml", "<x/>"))
    with pytest.raises(FileNotFoundError):
        sheet_batch_grader._host_replay(tmp_path / "other-run", raw, candidate)
