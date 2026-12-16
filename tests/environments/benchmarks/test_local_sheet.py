"""A dynamic sheet trial retains its task and trusted scorer across processes."""
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
import pytest

from environments.benchmarks.harness_product import batch_data, local_sheet, sheet_batch


def workbook(number):
    book = Workbook()
    book.active.title = "Visible"
    book.active["A1"] = number
    book.active["A2"].number_format = "0.00"
    handle = BytesIO()
    book.save(handle)
    return handle.getvalue()


@pytest.fixture
def batch(tmp_path, monkeypatch):
    root = tmp_path / "bank"
    folder = root / "spreadsheet"
    folder.mkdir(parents=True)
    first, second = workbook(11), workbook(23)
    archive = folder / "verified.zip"
    base = "spreadsheetbench-v2-verified/Template/"
    rows = [
        {"id": "91_01", "instruction": "Use the first input only.",
         "spreadsheet_path": "first.xlsx", "golden_response_path": "PRIVATE-GOLD.xlsx"},
        {"id": "91_02", "instruction": "Use the second input only.",
         "spreadsheet_path": "second.xlsx", "golden_response_path": "PRIVATE-GOLD.xlsx"},
    ]
    with ZipFile(archive, "w") as bundle:
        bundle.writestr(base + "dataset.json", json.dumps(rows))
        bundle.writestr(base + "first.xlsx", first)
        bundle.writestr(base + "second.xlsx", second)
        bundle.writestr(base + "PRIVATE-GOLD.xlsx", first)
    monkeypatch.setattr(sheet_batch, "ARCHIVE", sha256(archive.read_bytes()).hexdigest())
    admin = tmp_path / "admin-scorer"
    trusted = b"raise AssertionError('prepare must not execute scorer code')\n"
    (admin / "evaluation").mkdir(parents=True)
    (admin / "evaluation/evaluation.py").write_bytes(trusted)
    (admin / "evaluation/unknown_helper.py").write_text("raise AssertionError()", encoding="utf-8")
    monkeypatch.setenv("DARA_EVAL_SHEET_GRADER", str(admin))
    monkeypatch.setattr(local_sheet, "_SOURCE", {"evaluation/evaluation.py": sha256(trusted).hexdigest()})
    return root, admin, second


@pytest.mark.asyncio
async def test_second_task_binds_both_turns_and_independent_grade(batch, tmp_path, monkeypatch):
    root, _, second = batch
    case = "Template/91_02"
    local_sheet.prepare(root, (case,))
    assert not (root / "sheet-grader/evaluation/unknown_helper.py").exists()
    out = tmp_path / "run"
    out.mkdir()
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return '{"action":"read","sheet":"Visible","range":"A1:A2"}'
        return '{"action":"edit","edits":[{"sheet":"Visible","cell":"A2","formula":"=SUM(A1)"}]}'

    with pytest.raises(ValueError):
        await local_sheet.solve(root, out, ask, "Template/91_01")
    result = await local_sheet.solve(root, out, ask, case)
    assert result == out / "submission.xlsx" and len(prompts) == 2
    assert all("Use the second input" in p and "PRIVATE-GOLD" not in p for p in prompts)
    assert '"value":23' in prompts[1]
    with result.open("rb") as stream:
        book = load_workbook(stream)
        assert book.active["A1"].value == 23 and book.active["A2"].value == "=SUM(A1)"
        book.close()
    receipt = json.loads((out / "submission.json").read_bytes())
    assert receipt["input_sha256"] == sha256(second).hexdigest()
    assert receipt["partition"] == "Template" and receipt["task_id"] == "91_02" and receipt["calls"] == 2

    values = []

    def grade(sandbox, candidate):
        values.append((sandbox, candidate))
        return dict(graded=True, passed=False, judge=local_sheet._JUDGE, grader_commit=local_sheet._COMMIT,
                    partition="Template", task_id="91_02", submission_sha256=receipt["submission_sha256"])

    monkeypatch.setattr(sheet_batch, "grade", grade)
    seal_path = out / "submission.json"
    raw_seal = seal_path.read_bytes()
    seal_path.write_text(json.dumps(receipt | {"task_id": "91_01"}), encoding="utf-8")
    with pytest.raises(ValueError, match="different sheet task"):
        await local_sheet.grade(root, out, case)
    assert values == []
    seal_path.write_bytes(raw_seal)
    score = await local_sheet.grade(root, out, case)
    assert score["graded"] and not score["passed"] and score["task_id"] == "91_02"
    assert values == [(root, out)]
    def foreign(*args):
        return grade(*args) | {"task_id": "91_01"}

    monkeypatch.setattr(sheet_batch, "grade", foreign)
    with pytest.raises(ValueError, match="different submission"):
        await local_sheet.grade(root, out, case)
    (root / "sheet-grader/evaluation/unknown_helper.py").write_text("raise AssertionError()", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected files"):
        await local_sheet.grade(root, out, case)
    result.write_bytes(result.read_bytes() + b"tampered")
    with pytest.raises(ValueError):
        await local_sheet.grade(root, out, case)
    assert len(values) == 2


def test_prepare_validates_grader_before_staging(batch):
    root, admin, _ = batch
    (admin / "evaluation/evaluation.py").write_bytes(b"foreign grader")
    with pytest.raises(ValueError):
        local_sheet.prepare(root, ("Template/91_02",))
    assert not (root / "sheet-grader").exists()


def test_prepare_on_mac_seals_the_solution_inputs_without_grader(batch, monkeypatch):
    root, admin, _ = batch
    (admin / "evaluation/evaluation.py").write_bytes(b"foreign grader")
    monkeypatch.setattr(local_sheet, "sys", SimpleNamespace(platform="darwin"))
    case = "Template/91_02"
    local_sheet.prepare(root, (case,))
    assert local_sheet._task(root, case) == ("Template", "91_02")
    assert not (root / "sheet-grader").exists()


def test_active_workbook_cannot_be_selected_or_prepared(batch, monkeypatch):
    root, _, second = batch
    hostile = BytesIO(second)
    with ZipFile(hostile, "a") as book:
        book.writestr("xl/externalLinks/externalLink1.xml", "<externalLink/>")
    archive = root / "spreadsheet/verified.zip"
    with ZipFile(archive) as original:
        members = {name: original.read(name) for name in original.namelist()}
    members["spreadsheetbench-v2-verified/Template/second.xlsx"] = hostile.getvalue()
    for partition in ("Debugging", "Financial_Model"):
        members[f"spreadsheetbench-v2-verified/{partition}/dataset.json"] = b"[]"
    with ZipFile(archive, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    pin = sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(sheet_batch, "ARCHIVE", pin)
    monkeypatch.setitem(batch_data._PINS["sheet"], "verified.zip", pin)
    index = batch_data.discover("sheet", archive.parent)
    assert index.total == 2 and index.ids == ("Template/91_01",)
    with pytest.raises(ValueError, match="external workbook"):
        local_sheet.prepare(root, ("Template/91_02",))
    assert not (root / "sheet-grader").exists()


@pytest.mark.asyncio
async def test_no_implicit_parent_grader(batch, tmp_path, monkeypatch):
    root, _, _ = batch
    monkeypatch.delenv("DARA_EVAL_SHEET_GRADER")
    parent_grader = root.parent / "sheet-grader"
    parent_grader.mkdir()
    sentinel = parent_grader / "evaluation.py"
    sentinel.write_bytes(b"raise AssertionError('outside the selected bank')")
    case = "Template/91_02"
    local_sheet.prepare(root, (case,))
    out = tmp_path / "run"
    out.mkdir()

    async def ask(_):
        return '{"action":"edit","edits":[{"sheet":"Visible","cell":"A2","formula":"=SUM(A1)"}]}'

    await local_sheet.solve(root, out, ask, case)
    monkeypatch.setattr(sheet_batch, "grade", lambda *_: pytest.fail("grading without trusted source"))
    score = await local_sheet.grade(root, out, case)
    assert score["graded"] is False and score["passed"] is False and score["judge"] == local_sheet._JUDGE
    assert not (root / "sheet-grader").exists()
