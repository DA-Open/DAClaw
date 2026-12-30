"""Offline layout controls. The solver receives only a generated public workbook."""

import json
import re

import pytest
from openpyxl import Workbook
from test_sheet_period_review import reply, stage, submit

from environments.benchmarks.harness_product import sheet_batch


def template(layout, formula_row):
    sheet = Workbook().active
    sheet.title = "Plan"
    if layout == "sparse":
        sheet["C7"] = "Net"
        for col, label in enumerate(["Jan", "Feb", "Mar", "Apr"], 4):
            sheet.cell(7, col, label)
        sheet["C9"], sheet["C11"] = "North", "South"
        sheet["D9"], sheet["D11"] = 0, 6
        rows, boundary, last = (10, 12), "E", "G"
    else:
        sheet.append(["Period", "Q1", "Q2", "Q3", "Q4"])
        sheet.append(["Fixed charge", 0, 1, 2, 3])
        sheet.append(["Lane one", 7])
        sheet.append([])
        sheet.append(["Lane two", 12])
        rows, boundary, last = (4, 6), "C", "E"
    for row in rows:
        prev = "D" if boundary == "E" else "B"
        cell = sheet[f"{boundary}{row}"]
        cell.value = f"={prev}{row-1}+1"
        if row != formula_row:
            cell.data_type = "s"  # text can have the same displayed spelling as a formula
        if layout == "formatted":
            sheet[f"{last}{row}"].number_format = "#,##0.00"
    return sheet, boundary, last


def read_grid(prompt):
    header = re.search(r"Row map ([A-Z]+):([A-Z]+) ", prompt)
    if not header:
        return {}
    grid = {}
    first, last = (ord(c) for c in header.groups())
    for row, pattern in re.findall(r"^(\d+) ([vf.]+)$", prompt, flags=re.MULTILINE):
        assert len(pattern) == last - first + 1
        for col, value in enumerate(pattern, first):
            grid[f"{chr(col)}{row}"] = value
    return grid


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["sparse", "periods", "formatted"])
@pytest.mark.parametrize("local", [False, True])
async def test_same_values_different_cell_types(tmp_path, monkeypatch, layout, local):
    rows = (10, 12) if layout == "sparse" else (4, 6)
    transcripts = []
    scores = []
    for active in rows:
        folder = tmp_path / str(active)
        folder.mkdir()
        sheet, boundary, last = template(layout, active)
        task = ("Change only the first series' opening entry to 13." if local else
                "Continue the active series by adding one per period. Leave literal examples untouched.")
        source = stage(folder, monkeypatch, sheet, task)
        prompts = []

        async def ask(prompt, prompts=prompts, sheet=sheet, boundary=boundary, last=last):
            prompts.append(prompt)
            assert len(prompt) <= 8000
            if len(prompts) == 1:
                return json.dumps({"action": "read", "sheet": "Plan", "range": f"{boundary}{rows[0]}:{boundary}{rows[1]}"})
            if local:
                return reply(sheet, {f"{chr(ord(boundary)-1)}{rows[0]-1}": 13})
            grid = read_grid(prompt)
            # Fixed tie-break if the two public observations are indistinguishable.
            row = next((r for r in rows if grid.get(f"{boundary}{r}") == "f"), rows[0])
            edits = {f"{chr(c)}{row}": f"={chr(c-1)}{row}+1" for c in range(ord(boundary)+1, ord(last)+1)}
            return reply(sheet, edits)

        actual, _, calls = await submit(folder, source, ask)
        assert calls == 2
        transcripts.append(prompts)
        before = chr(ord(boundary) - 1)
        if local:
            targets = {f"{before}{rows[0]-1}": 13}
        else:
            targets = {f"{chr(col)}{active}": f"={chr(col-1)}{active}+1"
                       for col in range(ord(boundary)+1, ord(last)+1)}
        correct = sum(actual[k].value == value for k, value in targets.items())
        changed = sum((actual[c.coordinate].value, actual[c.coordinate].data_type) != (c.value, c.data_type)
                      for row in sheet for c in row if c.coordinate not in targets)
        scores.append((correct, changed, calls, sum(map(len, prompts))))
    distinct = [transcripts[0][turn] != transcripts[1][turn] for turn in range(2)]
    print("LAYOUT", layout, "local" if local else "block", *map(int, distinct), *map(sum, zip(*scores)))
    assert all(c == (1 if local else 2) and delta == 0 for c, delta, _, _ in scores)
    assert all(distinct)
    for prompts, active in zip(transcripts, rows):
        for prompt in prompts:
            grid = read_grid(prompt)
            for row in rows:
                assert grid[f"{boundary}{row}"] == ("f" if row == active else "v")
                assert grid[f"{last}{row}"] == "."


@pytest.mark.asyncio
async def test_styled_blank_vs_unsampled_number(tmp_path, monkeypatch):
    seen = []
    for stored in [None, 0]:
        sheet = Workbook().active
        sheet.title = "Forecast"
        sheet["A1"], sheet["Q1"], sheet["U1"] = "Period", "Next", "Last"
        sheet.append([*range(16), stored, 9, 10, 11, 12])
        sheet["Q2"].number_format = "0.00"
        sheet["A3"] = "Adjustment"
        folder = tmp_path / str(stored)
        folder.mkdir()
        source = stage(folder, monkeypatch, sheet, "Set adjustment to 3. If Next is blank, enter 16 there.")

        async def ask(prompt, sheet=sheet):
            seen.append(prompt)
            changes = {"B3": 3}
            if read_grid(prompt).get("Q2") == ".":
                changes["Q2"] = 16
            return reply(sheet, changes)

        actual, _, calls = await submit(folder, source, ask)
        assert calls == 1 and actual["B3"].value == 3
        assert actual["Q2"].number_format == "0.00"
        if stored is None:
            filled = actual["Q2"].value
        else:
            assert actual["Q2"].value == 0
    assert seen[0].split("Cell sample: ")[1] == seen[1].split("Cell sample: ")[1]
    print("NUMERIC", int(seen[0] != seen[1]), filled, actual["Q2"].value)
    assert filled == 16
    assert not read_grid(seen[1]) and "Omitted cells may contain data" in seen[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text", [
    "Set only the fixed charge for Q1 to 5.",
    "Prepare the quarterly projection. Set the Q1 fixed charge to 5.",
])
async def test_no_implicit_fill_or_retry(tmp_path, monkeypatch, request_text):
    sheet, *_ = template("formatted", 6)
    source = stage(tmp_path, monkeypatch, sheet, request_text)

    async def ask(prompt):
        return reply(sheet, {"B2": 5})

    actual, _, calls = await submit(tmp_path, source, ask)
    assert calls == 1
    assert actual["B2"].value == 5
    for row in sheet:
        for cell in row:
            if cell.coordinate != "B2":
                copy = actual[cell.coordinate]
                assert (copy.value, copy.data_type, copy.style_id) == (cell.value, cell.data_type, cell.style_id)


async def observe(tmp_path, monkeypatch, sheet):
    source = stage(tmp_path, monkeypatch, sheet, "Set only the fixed charge for Q1 to 5.")
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        return reply(sheet, {"B2": 5})

    await submit(tmp_path, source, ask)
    return seen[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["hidden", "hidden_blank", "merged", "long", "other", "protected"])
async def test_no_map_when_uncertain(tmp_path, monkeypatch, case):
    sheet, *_ = template("formatted", 4)
    if case == "hidden":
        sheet.row_dimensions[3].hidden = True
        sheet["B3"] = "private"
    elif case == "hidden_blank":
        sheet["E4"].number_format = ";;;"
    elif case == "merged":
        sheet.merge_cells("D4:E4")
    elif case == "long":
        sheet["B3"] = "L" * 5000
    elif case == "other":
        sheet.parent.create_sheet("Other")
    else:
        sheet["B3"] = "private"
        sheet["B3"].number_format = ";;;"
    prompt = await observe(tmp_path, monkeypatch, sheet)
    assert "private" not in prompt and "Row map" not in prompt
    assert "Omitted cells may contain data" in prompt


@pytest.mark.asyncio
async def test_map_never_displaces_original_sample(tmp_path, monkeypatch):
    sheet, *_ = template("periods", 4)
    sheet["X28"] = "Important note " * 9
    wide, tight = tmp_path / "wide", tmp_path / "tight"
    wide.mkdir()
    tight.mkdir()
    full = await observe(wide, monkeypatch, sheet)
    monkeypatch.setattr(sheet_batch, "_MAX_PROMPT", len(full) - 1)
    fallback = await observe(tight, monkeypatch, sheet)
    assert "Row map A:X" in full and "Row map" not in fallback
    assert len(fallback) < len(full) <= 8000
    assert full.split("Cell sample: ")[1] == fallback.split("Cell sample: ")[1]
    assert sheet["X28"].value in fallback
