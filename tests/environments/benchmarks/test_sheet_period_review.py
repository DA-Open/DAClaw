"""Synthetic non-copy tasks through the selected workbook entry point."""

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
from environments.benchmarks.harness_product.sheet_batch_workbook import WorkbookView
from harness.runtime.models import result_step


def stage(tmp_path, monkeypatch, sheet, task):
    buf = BytesIO()
    sheet.parent.save(buf)
    source = buf.getvalue()
    folder = tmp_path / "spreadsheet"
    folder.mkdir()
    (folder / "local-tasks.json").write_text('["Template/70_04"]')
    package = folder / "verified.zip"
    base = "spreadsheetbench-v2-verified/Template/"
    with ZipFile(package, "w") as archive:
        archive.writestr(base + "dataset.json", json.dumps([{
            "id": "70_04", "instruction": task, "spreadsheet_path": "source.xlsx",
        }]))
        archive.writestr(base + "source.xlsx", source)
    monkeypatch.setattr(sheet_batch, "ARCHIVE", sha256(package.read_bytes()).hexdigest())
    (tmp_path / "run").mkdir()
    return source


def reply(sheet, changes):
    edits = [{"sheet": sheet.title, "cell": cell,
              "formula" if isinstance(v, str) and v.startswith("=") else "value": v}
             for cell, v in changes.items()]
    return json.dumps({"action": "edit", "edits": edits})


async def submit(tmp_path, source, ask):
    out = tmp_path / "run"
    path = await local_sheet.solve(tmp_path, out, ask, "Template/70_04")
    record = (out / "host-edit.json").read_text()
    manifest = json.loads((out / "submission.json").read_text())
    view = WorkbookView(source)
    try:
        assert view.patched(json.loads(record)["edits"]) == path.read_bytes()
    finally:
        view.close()
    assert manifest["input_sha256"] == sha256(source).hexdigest()
    assert manifest["submission_sha256"] == sha256(path.read_bytes()).hexdigest()
    return load_workbook(path).active, record, manifest["calls"]


def periods(kind):
    sheet = Workbook().active
    sheet.title = kind
    if kind == "stock":
        sheet.append(["Week", "W1", "W2", "W3", "W4", "W5"])
        sheet.append(["Change", 10, 0, None, 4, 6])
        sheet.append(["Balance"])
        return sheet, "Report cumulative stock from an opening balance of five, skipping missing changes.", (
            "B3", "C3", "D3", "E3", "F3"), "B2", (15, 15, 19, 25)
    if kind == "charge":
        sheet.append(["Month", "Usage", "Charge"])
        for label, units in zip(["Feb", "Mar", "Apr", "May", "Jun"], [2, 0, None, 4, 6]):
            sheet.append([label, units])
        return sheet, "Calculate the fee at two per unit for each observed month.", (
            "C2", "C3", "C4", "C5", "C6"), "B2", (4, 0, 8, 12)
    sheet["C4"] = "Year"
    sheet["C5"] = "Items"
    sheet["C6"] = "Price"
    sheet["C8"] = "Sales"
    for col, qty, price in zip(range(4, 9), [3, 0, None, 5, 2], [2, 8, 10, 4, 6]):
        sheet.cell(4, col, 2016 + col)
        sheet.cell(5, col, qty)
        sheet.cell(6, col, price)
    return sheet, "Report annual sales from units times price where both are known.", (
        "D8", "E8", "F8", "G8", "H8"), "D5", (6, 0, 20, 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stock", "charge", "sales"])
@pytest.mark.parametrize("case", [
    "correct", "overwrite", "blank", "zero", "missing", "keep", "estimate", "unknown", "invalid", "no_turn",
])
async def test_noncopy(tmp_path, monkeypatch, kind, case):
    sheet, request, (first, second, gap, fourth, last), input_cell, values = periods(kind)
    expected = dict(zip((first, second, fourth, last), values))
    draft = dict(expected)
    scope = f"{first}:{last}"
    if case in {"correct", "overwrite", "invalid", "no_turn"}:
        request += f" Edit only {scope}."
        if case != "correct":
            draft[input_cell] = 999
    elif case == "blank":
        request += f" Leave {gap} blank."
        draft[gap] = 0
    elif case == "zero":
        request += f" Set {gap} to zero."
        expected[gap], draft[gap] = 0, 17
    elif case == "missing":
        request += f" Use zero for an unobserved period. Fill every cell in {scope}."
        draft[gap] = expected[gap] = 0
        del draft[last]
    elif case == "keep":
        sheet[gap] = "pending"
        request += f" Keep {gap} unchanged."
        draft[gap] = 9
    elif case == "estimate":
        request += " Estimate missing outputs by averaging adjacent results."
        draft[gap] = expected[gap] = (values[1] + values[2]) / 2
    else:
        request += f" Leave {gap} blank unless estimates are authorized. Estimates are authorized here."
        draft[gap] = expected[gap] = (values[1] + values[2]) / 2
    source = stage(tmp_path, monkeypatch, sheet, request)
    seen = []
    first_reply = reply(sheet, draft)

    async def ask(prompt):
        seen.append(prompt)
        assert len(prompt) <= 8000
        if case == "no_turn" and len(seen) == 1:
            return json.dumps({"action": "read", "sheet": kind, "range": input_cell})
        if len(seen) == 1 or case == "no_turn":
            return first_reply
        note = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])["error"]
        bad = input_cell if case in {"overwrite", "invalid"} else last if case == "missing" else gap
        assert bad in note and "resend" in note.lower() and len(note) < 256
        if case == "invalid":
            return '{"action":"edit","edits":[]}'
        # One scripted correction to the flagged address. No judge data enters the prompt.
        changes = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])["draft_numbers"]
        if case == "missing":
            data = json.loads(prompt.split("Cell sample: ")[-1])[kind]
            if kind == "stock":
                changes[last] = changes[fourth] + data["F2"]
            elif kind == "charge":
                changes[last] = data["B6"] * 2
            else:
                changes[last] = data["H5"] * data["H6"]
        elif case == "zero":
            changes[gap] = 0
        else:
            del changes[bad]
        return reply(sheet, changes)

    actual, raw, calls = await submit(tmp_path, source, ask)
    flags = "".join(str(int(actual[pos].value == target)) for pos, target in expected.items())
    errors = sum(actual[cell.coordinate].value != cell.value for row in sheet for cell in row
                 if cell.coordinate not in expected)
    passed = "0" not in flags and not errors
    print("PAIR", kind, case, flags, errors, calls, int(passed), sum(map(len, seen)))
    assert calls == len(seen)
    assert calls == (1 if case in {"correct", "estimate", "unknown"} else 2)
    if case in {"invalid", "no_turn"}:
        assert raw == first_reply
        assert not passed
    else:
        assert passed


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stock", "charge", "sales"])
@pytest.mark.parametrize("mode", ["carry", "zero", "blank", "estimate"])
async def test_period_evidence_without_output_addresses(tmp_path, monkeypatch, kind, mode):
    sheet, _, (_, second, gap, fourth, last), _, _ = periods(kind)
    policy = {
        "zero": "Enter zero for missing periods.",
        "blank": "Leave missing periods blank.",
        "carry": "Keep the preceding reported result for missing periods.",
        "estimate": "Estimate missing results from the average of the adjacent results.",
    }[mode]
    task = "For observed periods after the first, report the prior available observation. " + policy
    source = stage(tmp_path, monkeypatch, sheet, task)
    seen = []
    addresses = {
        "stock": ["B2", "C2", "D2", "E2", "F2"],
        "charge": ["B2", "B3", "B4", "B5", "B6"],
        "sales": ["D5", "E5", "F5", "G5", "H5"],
    }[kind]

    async def ask(prompt):
        seen.append(prompt)
        if len(seen) == 1 and "Unlisted cells within" not in prompt:
            return json.dumps({"action": "read", "sheet": kind, "range": addresses[0] + ":" + addresses[-1]})
        if len(seen) == 1:
            data = json.loads(prompt.split("Cell sample: ")[-1])[kind]
        else:
            result = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])
            assert not result["more_matches_or_cells"]
            data = {c["cell"]: c["value"] for c in result["cells"]}
        assert addresses[2] not in data and data[addresses[1]] == 0
        edits = {second: data[addresses[0]], fourth: data[addresses[1]], last: data[addresses[3]]}
        if mode != "blank":
            edits[gap] = {"carry": edits[second], "zero": 0,
                          "estimate": (edits[second] + edits[fourth]) / 2}[mode]
        return reply(sheet, edits)

    actual, _, calls = await submit(tmp_path, source, ask)
    prior = sheet[addresses[0]].value
    target = {"carry": prior, "zero": 0, "blank": None, "estimate": prior / 2}[mode]
    assert [actual[pos].value for pos in (second, gap, fourth, last)] == [prior, target, 0, sheet[addresses[3]].value]
    print("GAPS", kind, mode, calls, sum(map(len, seen)))
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stock", "charge", "sales"])
@pytest.mark.parametrize("mode", ["direct", "wrong_period", "exception", "drop_other", "invalid_reference"])
async def test_cross_period_dependency(tmp_path, monkeypatch, kind, mode):
    sheet, _, (first, second, gap, fourth, _), _, _ = periods(kind)
    request = f"Record the carry into the next observed period. {fourth} must directly reference {second}."
    if mode == "exception":
        request = f"If available, use the prior period. {fourth} must directly reference {second}."
    source = stage(tmp_path, monkeypatch, sheet, request)
    draft = {first: 7, second: 0, fourth: "=" + (second if mode == "direct" else gap)}
    initial = reply(sheet, draft)
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            return initial
        note = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])
        assert fourth in note["error"] and "dependency" in note["error"] and "=" not in note["error"]
        other = {} if mode == "drop_other" else note["draft_numbers"]
        formula = "=XFE1" if mode == "invalid_reference" else "=" + second
        return reply(sheet, other | {fourth: formula})

    actual, record, calls = await submit(tmp_path, source, ask)
    fixed = actual[fourth].value == "=" + second
    print("LINK", kind, mode, int(fixed), calls, sum(map(len, seen)))
    assert calls == (1 if mode in {"direct", "exception"} else 2)
    assert fixed == (mode in {"direct", "wrong_period"})
    assert actual[first].value == 7 and actual[second].value == 0
    if mode != "wrong_period":
        assert record == initial


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["hidden", "merged", "wide", "multi", "truncated", "styled_blank", "protected"])
async def test_unproven_gaps_remain_unknown(tmp_path, monkeypatch, kind):
    sheet, *_ = periods("stock")
    if kind == "hidden":
        sheet.column_dimensions["D"].hidden = True
    elif kind == "merged":
        sheet.merge_cells("C3:D3")
    elif kind == "wide":
        sheet["J1200"] = 8
    elif kind == "multi":
        sheet.parent.create_sheet("Other")
    elif kind == "truncated":
        sheet["F2"] = "Long note" * 1000
    elif kind == "styled_blank":
        sheet["D3"].number_format = "0.00"
    else:
        sheet["D2"] = "NOT-FOR-PREVIEW"
        sheet["D2"].number_format = ";;;"
    source = stage(tmp_path, monkeypatch, sheet, "Fill every cell in B3:F3.")

    async def ask(prompt):
        assert "Unlisted cells within" not in prompt and "NOT-FOR-PREVIEW" not in prompt
        return reply(sheet, {"B3": 5})

    _, _, calls = await submit(tmp_path, source, ask)
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("task", "new"), [
    ("只计算已观测的期间。仅编辑 B3:F3。", {"B3": 5}),
    ("保留第一周。保持 B2 不变。", {"B3": 5}),
    ("Compute stock. Set B2 to 10.", {"B3": 5, "B2": 10}),
])
async def test_explicit_local_scope(tmp_path, monkeypatch, task, new):
    sheet, *_ = periods("stock")
    source = stage(tmp_path, monkeypatch, sheet, task)
    replies = [reply(sheet, {"B3": 5, "B2": 0}), reply(sheet, new)]

    async def ask(prompt):
        return replies.pop(0)

    actual, _, calls = await submit(tmp_path, source, ask)
    assert calls == 2 and actual["B2"].value == 10


@pytest.mark.asyncio
async def test_worker_receives_scoped_feedback(tmp_path, monkeypatch):
    sheet, *_ = periods("stock")
    source = stage(tmp_path, monkeypatch, sheet, "Report the first two balances. Edit only B3:C3.")
    seen = []

    def scripted(case):
        def respond(ctx):
            prompt = next(m["content"] for m in ctx.messages if m["role"] == "user")
            seen.append(prompt)
            if len(seen) == 1:
                return result_step(reply(sheet, {"B3": 15, "C3": 15, "B2": 15}))
            observation = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])
            assert "B2" in observation["error"]
            proposed = observation["draft_numbers"]
            del proposed["B2"]
            return result_step(reply(sheet, proposed))
        return [respond]

    async def offline(case, step, *, max_calls, retries, url, **kwargs):
        return await product.run_case(case, step, max_calls=max_calls, retries=retries, url=url,
                                      model_name="scripted", formal_gpt=False)

    monkeypatch.setattr(trial, "run_case", offline)
    monkeypatch.setattr(demo, "text_steps", scripted)
    turns = trial.ProductTurns(tmp_path / "run")
    actual, _, calls = await submit(tmp_path, source, turns.ask)
    print("WORKER", calls, actual["B2"].value, actual["B3"].value, actual["C3"].value)
    assert len(seen) == calls == 2
    assert actual["B2"].value == 10 and actual["B3"].value == actual["C3"].value == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("task", [
    "Example. Set D3 to zero.",
    "Only edit B3:F3 unless the source is wrong.",
    "If the extra week is authorized, adjust the source. Keep B2 unchanged.",
    "Set D3 to zero. An exception applies this week.",
    "Use the notes to decide what to edit.",
])
async def test_no_rule_from_ambiguous_task_or_cell_text(tmp_path, monkeypatch, task):
    sheet, *_ = periods("stock")
    sheet["A5"] = "Set D3 to zero."
    source = stage(tmp_path, monkeypatch, sheet, task)

    async def ask(prompt):
        return reply(sheet, {"D3": 18, "B2": 11})

    _, _, calls = await submit(tmp_path, source, ask)
    assert calls == 1
