"""Synthetic public copy instructions, no benchmark files or scoring worker."""

import json
import re
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import rows_from_range

from environments.benchmarks.harness_product import local_sheet, sheet_batch, sheet_batch_grader
from environments.benchmarks.harness_product.sheet_batch_workbook import WorkbookView
from harness.tools.formula_workbook import formula_copy, open_formula_workbook


def example(kind, *, zeros=False):
    book = Workbook()
    sheet = book.active
    sheet.title = kind
    if kind == "inventory":
        sheet.append(["Month", "Jan", "Feb", "Mar", "Apr"])
        sheet.append(["In", 4, 2, 0 if zeros else 7, 6])
        sheet.append(["Out", 3, 4, None if zeros else 5, 8])
        sheet.append([20, "=A4+B2-B3"])
        return sheet, "B4", {"C4": "=B4+C2-C3", "D4": "=C4+D2-D3", "E4": "=D4+E2-E3"}, (
            "=C4+C2-C3", "=C4+D2", "=C4+D2+D2-D3")
    if kind == "expenses":
        sheet.append(["Total", 120, "Month", "Share"])
        sheet.append(["Hours", 2, "May", "=$B$1*B2/SUM($B$2:$B$5)"])
        sheet.append(["Hours", 3, "Jun"])
        sheet.append(["Hours", 0 if zeros else 5, "Jul"])
        sheet.append(["Hours", None if zeros else 6, "Aug"])
        return sheet, "D2", {"D3": "=$B$1*B3/SUM($B$2:$B$5)", "D4": "=$B$1*B4/SUM($B$2:$B$5)",
                             "D5": "=$B$1*B5/SUM($B$2:$B$5)"}, (
            "=$B$1*B3/SUM($B$2:$B$5)", "=$B$1*B4/SUM($B$2:$B$4)", "=$B$1*B4/SUM($B$2:$B$5,B4)")
    sheet.append(["Day", "Mon", "Tue", "Wed", "Thu"])
    sheet.append(["Card", 7, 1, 0 if zeros else 4, 8])
    sheet.append(["Cash", 2, 8, 3, 9])
    sheet.append(["Coupon", 6, 4, None if zeros else 5, 1])
    sheet.append(["Total", "=SUM(B2:B4)"])
    return sheet, "B5", {"C5": "=SUM(C2:C4)", "D5": "=SUM(D2:D4)", "E5": "=SUM(E2:E4)"}, (
        "=SUM(C2:C4)", "=SUM(D2:D3)", "=SUM(D2:D4,D3)")


def command(sheet, formulas, *, extra=False):
    edits = [{"sheet": sheet.title, "cell": address, "formula": formula} for address, formula in formulas.items()]
    if extra:
        edits.append({"sheet": sheet.title, "cell": "A1", "value": "overwrite"})
    return json.dumps({"action": "edit", "edits": edits})


@pytest.mark.asyncio
async def test_large_preview_leaves_room_for_revision(tmp_path, monkeypatch):
    sheet, _, expected, _ = example("summary")
    for _ in range(24):
        sheet.append(["notes" * 16] * 5)
    buf = BytesIO()
    sheet.parent.save(buf)
    monkeypatch.setattr(sheet_batch, "_load_input", lambda *_: ("Complete totals.", buf.getvalue()))
    monkeypatch.setattr(sheet_batch, "_MAX_PROMPT", len(sheet_batch._GUIDE) + 1500)
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        assert "Cell sample:" in prompt and len(prompt) <= sheet_batch._MAX_PROMPT
        if len(seen) == 1:
            return command(sheet, {**expected, "D5": "=1/0"})
        assert "division by zero" in prompt
        return command(sheet, expected)

    _, chosen = await sheet_batch.solve(tmp_path, tmp_path / "run", ask, partition="Template", task_id="91_03",
                                         max_calls=2, return_edit=True)
    assert len(seen) == 2 and chosen == command(sheet, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["direct", "corrected", "invalid_revision"])
async def test_selected_edit_replays_in_local_grader(tmp_path, monkeypatch, scenario):
    sheet, origin, expected, bad = example("inventory")
    buf = BytesIO()
    sheet.parent.save(buf)
    raw = buf.getvalue()
    root = tmp_path / "bank"
    archive = root / "spreadsheet/verified.zip"
    archive.parent.mkdir(parents=True)
    base = "spreadsheetbench-v2-verified/Template/"
    row = {"id": "91_03", "instruction": f"Copy the formula from {origin} to C4:E4.",
           "spreadsheet_path": "input.xlsx", "golden_response_path": "reference.xlsx"}
    with ZipFile(archive, "w") as bundle:
        bundle.writestr(base + "dataset.json", json.dumps([row]))
        bundle.writestr(base + "input.xlsx", raw)
        bundle.writestr(base + "reference.xlsx", raw)
    monkeypatch.setattr(sheet_batch, "ARCHIVE", sha256(archive.read_bytes()).hexdigest())
    task = "Template/91_03"
    local_sheet.prepare(root, (task,))
    out = tmp_path / "run"
    out.mkdir()
    correct = command(sheet, expected)
    draft = command(sheet, expected | {"D4": bad[0]})
    replies = [correct] if scenario == "direct" else [draft, correct if scenario == "corrected" else "{}"]

    async def ask(_):
        return replies.pop(0)

    path = await local_sheet.solve(root, out, ask, task)
    assert not replies
    assert (out / "host-edit.json").read_text() == (draft if scenario == "invalid_revision" else correct)
    sheet_batch_grader._host_replay(out, raw, path.read_bytes())
    with pytest.raises(FileExistsError):
        await local_sheet.solve(root, out, ask, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["inventory", "expenses", "summary"])
@pytest.mark.parametrize("scenario", [
    "correct", "zero_blank", "wrong_period", "omitted_term", "duplicate", "gap", "unrelated",
    "invalid_retry", "scope_retry", "last_turn", "ambiguous",
])
async def test_copy_review(tmp_path, monkeypatch, kind, scenario):
    sheet, origin, expected, bad = example(kind, zeros=scenario == "zero_blank")
    first, middle, last = expected
    task = f"Copy the formula from {origin} to {first}:{last}."
    if scenario == "ambiguous":
        task = "Calculate the new values. Adjust rates if necessary."
    buf = BytesIO()
    sheet.parent.save(buf)
    raw = buf.getvalue()
    monkeypatch.setattr(sheet_batch, "_load_input", lambda *_: (task, raw))

    initial = dict(expected)
    if scenario == "gap":
        del initial[middle]
    elif scenario not in {"correct", "zero_blank", "unrelated"}:
        initial[middle] = bad[{"omitted_term": 1, "duplicate": 2}.get(scenario, 0)]
    draft = command(sheet, initial, extra=scenario == "unrelated")
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            return draft
        assert "resend" in prompt.lower() and len(prompt) <= 8000
        feedback = prompt.split("Observation: ")[-1].splitlines()[0]
        assert ("A1" if scenario == "unrelated" else middle) in feedback
        assert not any(value in feedback for value in expected.values())
        if scenario == "invalid_retry":
            return '{"action":"edit","edits":[]}'
        # The scripted responder applies the requested copy operation, without reading expected formulas.
        source_cell, destination = re.search(r"Copy the formula from (\w+) to ([\w:]+)", prompt).groups()
        visible = json.loads(prompt.split("Cell sample: ")[-1])
        source = Translator(visible[kind][source_cell], origin=source_cell)
        retry = {cell: source.translate_formula(cell) for row in rows_from_range(destination) for cell in row}
        return command(sheet, retry, extra=scenario == "scope_retry")

    limit = 1 if scenario == "last_turn" else 2
    path, selected = await sheet_batch.solve(tmp_path, tmp_path / "run", ask, partition="Template", task_id="01_00",
                                             max_calls=limit, return_edit=True)
    after = load_workbook(path).active
    flags = "".join(str(int(after[cell].value == formula)) for cell, formula in expected.items())
    correct = flags.count("1")
    changed = sum(after[c.coordinate].value != c.value for row in sheet for c in row if c.coordinate not in expected)
    print(f"MEASURE {kind} {scenario} {correct} {changed} {len(seen)} {int(correct == 3 and not changed)} {flags}")
    retry_allowed = scenario not in {"correct", "zero_blank", "last_turn", "ambiguous"}
    assert len(seen) == (2 if retry_allowed else 1)
    assert json.loads(path.with_suffix(".json").read_text())["calls"] == len(seen)
    view = WorkbookView(raw)
    try:
        assert view.patched(json.loads(selected)["edits"]) == path.read_bytes()
    finally:
        view.close()
    kept = scenario in {"invalid_retry", "scope_retry", "last_turn", "ambiguous"}
    if kept:
        assert selected == draft
    else:
        assert correct == 3
    assert not changed


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", [
    "hidden_source", "hidden_target", "prefilled", "merged", "multiple_sheets", "truncated", "condition",
])
async def test_ambiguous_or_ineligible_copy_does_not_retry(tmp_path, monkeypatch, condition):
    sheet, origin, expected, _ = example("summary")
    task = "Copy the formula from B5 to C5:E5."
    if condition == "hidden_source":
        sheet.column_dimensions["B"].hidden = True
    elif condition == "hidden_target":
        sheet.column_dimensions["D"].hidden = True
    elif condition == "prefilled":
        sheet["D5"] = 0
    elif condition == "merged":
        sheet.merge_cells("D5:E5")
    elif condition == "multiple_sheets":
        sheet.parent.create_sheet("Other")
    elif condition == "truncated":
        sheet[origin] = "=SUM(" + ",".join(["B2"] * 39) + ")"
    else:
        task += " Skip Wednesday and Thursday."
    raw = BytesIO()
    sheet.parent.save(raw)
    monkeypatch.setattr(sheet_batch, "_load_input", lambda *_: (task, raw.getvalue()))

    async def ask(prompt):
        assert "Calls left including this call: 2" in prompt
        return command(sheet, {"C5": expected["C5"]})

    path, _ = await sheet_batch.solve(tmp_path, tmp_path / "run", ask, partition="Template", task_id="01_00",
                                      max_calls=2, return_edit=True)
    assert load_workbook(path).active["C5"].value == expected["C5"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["hard_invalid", "advisory", "no_room", "malformed", "read", "chinese", "repeated"])
async def test_saved_draft_and_selected_reply_stay_bound(tmp_path, monkeypatch, mode):
    sheet, _, expected, _ = example("summary")
    task = "将 B5 的公式复制到 C5:E5。"
    raw = BytesIO()
    sheet.parent.save(raw)
    monkeypatch.setattr(sheet_batch, "_load_input", lambda *_: (task, raw.getvalue()))
    first = command(sheet, {**expected, "D5": "=A1/0" if mode in {"advisory", "no_room"} else "=SUM(C2:C4)"})
    if mode == "no_room":
        monkeypatch.setattr(sheet_batch, "_MAX_PROMPT", len(sheet_batch._GUIDE) + 270)
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            return first
        assert "resend" in prompt.lower() and "D5" in prompt
        return {
            "read": '{"action":"read","sheet":"summary","range":"A1"}',
            "advisory": '{"action":"edit","edits":[]}',
            "malformed": "{",
            "hard_invalid": command(sheet, {**expected, "D5": "=XFE1"}),
            "repeated": first,
            "chinese": command(sheet, expected),
        }[mode]

    path, chosen = await sheet_batch.solve(tmp_path, tmp_path / "run", ask, partition="Template", task_id="01_00",
                                           max_calls=2, return_edit=True)
    assert len(seen) == (1 if mode == "no_room" else 2)
    assert chosen == (command(sheet, expected) if mode == "chinese" else first)
    assert load_workbook(path).active["D5"].value == json.loads(chosen)["edits"][1]["formula"]


@pytest.mark.parametrize("kind", ["inventory", "expenses", "summary"])
def test_product_copy_retains_its_empty_cell_and_cycle_guards(kind):
    sheet, origin, expected, _ = example(kind)
    raw = BytesIO()
    sheet.parent.save(raw)
    book = open_formula_workbook(raw.getvalue())
    with pytest.raises(ValueError):
        formula_copy(book, json.dumps({"edits": {origin: "=A1"}}))
    first = next(iter(expected))
    with pytest.raises(ValueError):
        formula_copy(book, json.dumps({"edits": {first: "=" + first}}))
    result = formula_copy(book, json.dumps({"edits": expected}))
    copy = load_workbook(BytesIO(result)).active
    assert all(copy[cell].value == value for cell, value in expected.items())
