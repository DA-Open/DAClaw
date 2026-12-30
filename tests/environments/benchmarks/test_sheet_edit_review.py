import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from environments.benchmarks.harness_product import (
    demo,
    local_sheet,
    product,
    sheet_batch,
    trial,
)
from harness.runtime.models import result_step


@pytest.fixture
def solve(tmp_path, monkeypatch):
    async def run(ask, *, iterate=False):
        book = Workbook()
        book.calculation.iterate = iterate
        sheet = book.active
        sheet.title = "Ledger"
        sheet.append([2, 3])
        sheet.append([4, 5])
        book.create_sheet("O'Brien")["A1"] = 9
        raw = BytesIO()
        book.save(raw)
        folder = tmp_path / "spreadsheet"
        folder.mkdir()
        task = "Template/98_09"
        (folder / "local-tasks.json").write_text(json.dumps([task]))
        archive = folder / "verified.zip"
        base = "spreadsheetbench-v2-verified/Template/"
        with ZipFile(archive, "w") as bundle:
            bundle.writestr(base + "dataset.json", json.dumps([{
                "id": "98_09", "instruction": "Complete the ledger.", "spreadsheet_path": "ledger.xlsx",
            }]))
            bundle.writestr(base + "ledger.xlsx", raw.getvalue())
        monkeypatch.setattr(sheet_batch, "ARCHIVE", sha256(archive.read_bytes()).hexdigest())
        out = tmp_path / "out"
        out.mkdir()
        return await local_sheet.solve(tmp_path, out, ask, task)
    return run


def draft(formula, other="=A1+B1"):
    return json.dumps({"action": "edit", "edits": [
        {"sheet": "O'Brien", "cell": "C3", "formula": other},
        {"sheet": "Ledger", "cell": "C3", "formula": formula},
    ]})


@pytest.mark.asyncio
@pytest.mark.parametrize(("bad", "reason"), [
    ("=SUM($C$1:$C$3)", "circular"),
    ("='leDger'!C3+1", "circular"),
    ("=SUMIFS(B1:B2,A1:A3,1)", "size"),
    ("=VLOOKUP(2,A1:B2,3,FALSE)", "column"),
    ("=ROUND(A1)", "arguments"),
    ("=A1/0", "division by zero"),
    ("=HLOOKUP(2,A1:B2,4)", "row"),
    ("=COUNTIFS(A1:A2,1,B1:B3,2)", "size"),
    ("=#REF!+1", "#REF!"),
    ("='PRIVATE-OUTSIDE'!A1", "visible"),
    ("=SUM(A2:A1)", "ordered"),
])
async def test_correct_bad_edit_before_writing(solve, tmp_path, bad, reason):
    seen = []
    fixed = draft("=SUM(A1:B2)")

    async def ask(prompt):
        seen.append(prompt)
        assert not list((tmp_path / "out").iterdir())
        if len(seen) == 1:
            return draft(bad)
        assert reason in prompt and "C3 on visible sheet 1" in prompt and "edit 2" in prompt
        assert "resend" in prompt and "PRIVATE-" not in prompt
        assert "Cell sample:" in prompt and len(prompt) <= 8000
        return fixed

    path = await solve(ask)
    assert len(seen) == 2
    assert path.with_name("host-edit.json").read_text() == fixed
    assert json.loads(path.with_suffix(".json").read_text())["calls"] == 2
    book = load_workbook(path)
    assert book["Ledger"]["C3"].value == "=SUM(A1:B2)"
    assert book["O'Brien"]["C3"].value == "=A1+B1"


@pytest.mark.asyncio
async def test_worker_can_repair_cross_sheet_loop(solve, monkeypatch, tmp_path):
    seen = []

    def scripted(case):
        def respond(ctx):
            prompt = next(m["content"] for m in ctx.messages if m["role"] == "user")
            seen.append(prompt)
            if len(seen) == 1:
                return result_step(draft("='O''Brien'!$C$3+1", "=SUM(Ledger!C1:C3)"))
            assert "circular" in prompt and "resend" in prompt
            return result_step(draft("='O''Brien'!$C$3+1"))
        return [respond]

    async def offline(case, step, *, max_calls, retries, url, **kwargs):
        return await product.run_case(case, step, max_calls=max_calls, retries=retries, url=url,
                                      model_name="scripted", formal_gpt=False)

    monkeypatch.setattr(trial, "run_case", offline)
    monkeypatch.setattr(demo, "text_steps", scripted)
    turns = trial.ProductTurns(tmp_path / "out")
    path = await solve(turns.ask)
    assert len(seen) == 2
    assert load_workbook(path)["O'Brien"]["C3"].value == "=A1+B1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("formula", "iterate"), [
    ("=SUM('O''Brien'!C1:C3)", False),
    ("=IFERROR(VLOOKUP(2,A1:B2,3,FALSE),0)", False),
    ("=IF(A1>0,B1,C3)", False),
    ("=ROW(C3)", False),
    ("=IFERROR(A1/0,0)", False),
    ("=ROUND(A1,2)+1", False),
    ("=SUMIF(A1:A2,2,B1)", False),
    ("=SUMIFS(B1:B2,A1:A2,1)", False),
    ("=VLOOKUP(2,A1:B2,2,FALSE)", False),
    ("=A40+B40", False),
    ("=(C3+1)/2", True),
])
async def test_valid_first_draft_needs_no_retry(solve, formula, iterate):
    async def ask(prompt):
        assert "Calls left including this call: 2" in prompt
        return draft(formula)

    path = await solve(ask, iterate=iterate)
    assert load_workbook(path)["Ledger"]["C3"].value == formula
    assert json.loads(path.with_suffix(".json").read_text())["calls"] == 1


@pytest.mark.asyncio
async def test_full_batch_with_large_sparse_ranges(solve):
    edits = [{"sheet": "Ledger", "cell": f"{column}{row}", "formula": "=SUM(Q1:Q400000)"}
             for column in "CDEFGH" for row in range(1, 31)]

    async def ask(prompt):
        assert "Calls left including this call: 2" in prompt
        return json.dumps({"action": "edit", "edits": edits})

    path = await solve(ask)
    assert load_workbook(path)["Ledger"]["H30"].value == "=SUM(Q1:Q400000)"


@pytest.mark.asyncio
async def test_warning_cannot_block_intentional_error_on_last_turn(solve):
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        return draft("=1/0")

    path = await solve(ask)
    assert len(seen) == 2 and "division by zero" in seen[1]
    assert load_workbook(path)["Ledger"]["C3"].value == "=1/0"


@pytest.mark.asyncio
async def test_hard_reference_error_still_exhausts_budget(solve, tmp_path):
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        return draft("=XFE1")

    with pytest.raises(ValueError, match="call budget"):
        await solve(ask)
    assert len(seen) == 2 and "Excel bounds" in seen[1]
    assert not list((tmp_path / "out").iterdir())
