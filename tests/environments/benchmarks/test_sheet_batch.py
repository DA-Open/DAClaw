"""Exercise the general Verified task boundary without live inference."""
from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
import pytest

from environments.benchmarks.harness_product import sheet_batch as batch
from environments.benchmarks.harness_product.sheet_batch_grader import _submission
from environments.benchmarks.harness_product.sheet_batch_workbook import WorkbookView


@pytest.fixture
def archive(tmp_path, monkeypatch):
    book = Workbook()
    sheet = book.active
    sheet.title = "Revenue"
    sheet["A1"] = "Forecast"
    sheet["B2"] = 25
    sheet["B2"].number_format = "0.00"
    sheet["B2"].font = Font(bold=True)
    sheet["C2"] = "=B2+1"
    sheet["B3"].number_format = "0.000"
    sheet.merge_cells("A4:B4")
    assumptions = book.create_sheet("Price inputs")
    assumptions["A1"] = 3
    book.create_sheet("Hidden metadata").sheet_state = "hidden"
    raw = BytesIO()
    book.save(raw)
    cached = BytesIO()
    with ZipFile(raw) as original, ZipFile(cached, "w") as copy:
        for part in original.infolist():
            payload = original.read(part)
            if part.filename == "xl/worksheets/sheet1.xml":
                payload = payload.replace(b"<f>B2+1</f><v></v>", b"<f>B2+1</f><v>26</v>")
            copy.writestr(part, payload)
    data = cached.getvalue()
    root = tmp_path / "root"
    path = root / "spreadsheet" / "verified.zip"
    path.parent.mkdir(parents=True)
    with ZipFile(path, "w") as suite:
        for partition in batch.PARTITIONS:
            folder = f"spreadsheetbench-v2-verified/{partition}/"
            metadata = [{"id": "96_01", "instruction": "Update the forecast from workbook inputs.",
                         "spreadsheet_path": "fixture.xlsx", "golden_response_path": "PRIVATE-KEY.xlsx",
                         "answer_position": "'ANSWER-SENTINEL'!P3"}]
            suite.writestr(folder + "dataset.json", json.dumps(metadata))
            suite.writestr(folder + "fixture.xlsx", data)
    monkeypatch.setattr(batch, "ARCHIVE", sha256(path.read_bytes()).hexdigest())
    return root, data


def test_catalogue_is_generic_and_integrity_checked(archive, monkeypatch):
    root, _ = archive
    assert batch.list_tasks(root) == {partition: ["96_01"] for partition in batch.PARTITIONS}
    assert batch.list_tasks(root, "Financial_Model") == {"Financial_Model": ["96_01"]}
    with pytest.raises(ValueError, match="partition"):
        batch.list_tasks(root, "../Template")
    monkeypatch.setattr(batch, "ARCHIVE", "0" * 64)
    with pytest.raises(ValueError, match="SHA256"):
        batch.list_tasks(root)


@pytest.mark.asyncio
async def test_model_reads_on_demand_and_submission_preserves_workbook(archive, tmp_path):
    root, raw = archive
    prompts = []
    replies = iter([
        {"action": "find", "sheet": "Revenue", "range": "A1:C10", "text": "forecast"},
        {"action": "read", "sheet": "Revenue", "range": "B2:C3", "memory": "Cross-sheet input"},
        {"action": "edit", "edits": [
            {"sheet": "Revenue", "cell": "C3", "formula": "='Price inputs'!A1*B2",
             "style_from": {"sheet": "Revenue", "cell": "B2"}},
            {"sheet": "Revenue", "cell": "C5", "value": "Forecast output"},
        ]},
    ])

    async def ask(prompt):
        prompts.append(prompt)
        return json.dumps(next(replies))

    out = tmp_path / "out"
    output = await batch.solve(root, out, ask, partition="Financial_Model", task_id="96_01")
    assert len(prompts) == 3
    assert '"cell":"A1","value":"Forecast"' in prompts[1]
    assert '"cell":"B3","value":null,"format":"0.000"' in prompts[2]
    assert '"cell":"B2","value":25' in prompts[2]
    assert '"cached_value":26' in prompts[2]
    for prompt in prompts:
        assert "ANSWER-SENTINEL" not in prompt and "PRIVATE-KEY" not in prompt and "Hidden metadata" not in prompt
        assert len(prompt) <= 8_000
    assert '"cell":"B2","value":25' not in prompts[0]
    with ZipFile(BytesIO(raw)) as original, ZipFile(output) as edited:
        assert original.namelist() == edited.namelist()
        assert [name for name in original.namelist() if original.read(name) != edited.read(name)] == [
            "xl/worksheets/sheet1.xml",
        ]
    book = load_workbook(output)
    sheet = book["Revenue"]
    assert sheet["C2"].value == "=B2+1"
    assert sheet["C3"].value == "='Price inputs'!A1*B2"
    assert sheet["C3"].number_format == "0.00" and sheet["C3"].font.bold
    assert sheet["C5"].value == "Forecast output" and sheet.max_row == 5
    assert {str(cell_range) for cell_range in sheet.merged_cells.ranges} == {"A4:B4"}
    manifest, payload = _submission(out)
    assert manifest["input_sha256"] == sha256(raw).hexdigest()
    assert manifest["calls"] == 3 and payload == output.read_bytes()
    with pytest.raises(FileExistsError):
        await batch.solve(root, out, ask, partition="Financial_Model", task_id="96_01")
    output.write_bytes(payload + b"changed")
    with pytest.raises(ValueError, match="changed after"):
        _submission(out)


@pytest.mark.asyncio
async def test_bad_formula_uses_only_bounded_correction_and_cannot_write_output(archive, tmp_path):
    root, _ = archive
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        return json.dumps({"action": "edit", "edits": [
            {"sheet": "Revenue", "cell": "B2", "formula": '=WEBSERVICE("DATA-NEVER-ECHO")'},
        ]})

    out = tmp_path / "out"
    with pytest.raises(ValueError, match="model call budget"):
        await batch.solve(root, out, ask, partition="Debugging", task_id="96_01", max_calls=2)
    assert len(prompts) == 2 and "unsupported function" in prompts[1] and "DATA-NEVER-ECHO" not in prompts[1]
    assert not out.exists()


@pytest.mark.parametrize("edit", [
    {"sheet": "Revenue", "cell": "B4", "value": 2},
    {"sheet": "Revenue", "cell": "XFD1048576", "value": 2},
    {"sheet": "Revenue", "cell": "B2", "formula": "=SUM([outside.xlsx]Sheet1!A1)"},
    {"sheet": "Revenue", "cell": "B2", "formula": "='Hidden metadata'!A1"},
    {"sheet": "Revenue", "cell": "B2", "formula": "=SUM(A1:XFD1048576)"},
    {"sheet": "Hidden metadata", "cell": "A1", "value": 2},
])
def test_edit_rejects_unsafe_cells_or_formulas(archive, edit):
    _, raw = archive
    view = WorkbookView(raw)
    try:
        with pytest.raises(ValueError):
            view.patched([edit])
        with pytest.raises(ValueError, match="at most 180"):
            view.query("Revenue", "A1:C100")
    finally:
        view.close()


def test_external_workbook_link_rejected_before_loading(archive):
    _, raw = archive
    content = BytesIO(raw)
    with ZipFile(content, "a") as payload:
        payload.writestr("xl/externalLinks/externalLink1.xml", b"<externalLink/>")
    with pytest.raises(ValueError, match="external workbook"):
        WorkbookView(content.getvalue())
