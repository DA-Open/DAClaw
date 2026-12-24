"""Review counterexamples through the local workbook entry point, with byte replay."""

import json

import pytest
from test_sheet_period_review import periods, reply, stage, submit


@pytest.mark.asyncio
@pytest.mark.parametrize(("draft", "retry"), [
    (0, True), ("=0", True), ('=IF(B2>0,"C2",0)', True), ("=ROUND(B2,0)", True),
    ("=IFERROR($C$2,0)", False), ("=SUM(B2:D2)", False), ("='stock'!C2", False),
])
async def test_direct_reference_is_a_cell_operand(tmp_path, monkeypatch, draft, retry):
    sheet, *_ = periods("stock")
    source = stage(tmp_path, monkeypatch, sheet, "E3 must directly reference C2.")
    replies = [reply(sheet, {"E3": draft}), reply(sheet, {"E3": "=C2"})]

    async def ask(prompt):
        if len(replies) == 1:
            note = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])
            assert "E3" in note["error"] and "dependency" in note["error"]
        return replies.pop(0)

    actual, _, calls = await submit(tmp_path, source, ask)
    assert (calls, actual["E3"].value) == ((2, "=C2") if retry else (1, draft))


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [4, 90])
async def test_feedback_covers_multiple_conflicts_and_stays_bounded(tmp_path, monkeypatch, count):
    sheet, *_ = periods("charge")
    sheet[f"A{count}"] = "last period"
    source = stage(tmp_path, monkeypatch, sheet, f"Fill every cell in C1:C{count}.")
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            return reply(sheet, {"C2": 0})
        message = json.loads(prompt.split("Observation: ")[-1].splitlines()[0])["error"]
        assert len(message) < 256 and "C3" in message and "C4" in message
        if count == 90:
            assert "C4" in message and "88" in message and "more" in message
        return reply(sheet, {f"C{i}": 0 for i in range(2, count + 1)})

    actual, _, calls = await submit(tmp_path, source, ask)
    assert calls == 2 and all(actual[f"C{i}"].value == 0 for i in range(2, count + 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["scope", "formula", "cycle"])
@pytest.mark.parametrize("extra", [True, False])
async def test_fix_cannot_overwrite_unrelated_input(tmp_path, monkeypatch, kind, extra):
    sheet, *_ = periods("stock")
    source = stage(tmp_path, monkeypatch, sheet, "Set C3 to zero." if kind == "scope" else "Compute the results.")
    wrong = {"scope": 4, "formula": "=B2/0", "cycle": "=SUM(C2:C3)"}[kind]
    initial = reply(sheet, {"B3": "=B2+5", "C3": wrong})
    revised = reply(sheet, {"B3": "=B2+5", "C3": 0} | ({"A1": "changed"} if extra else {}))
    attempts = [initial, revised]

    async def ask(prompt):
        return attempts.pop(0)

    actual, record, calls = await submit(tmp_path, source, ask)
    assert calls == 2 and record == (initial if extra else revised)
    assert actual["A1"].value == "Week"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interior", "tail", "byte_limit"])
async def test_partial_sample_is_not_certified(tmp_path, monkeypatch, mode):
    sheet, *_ = periods("sales")
    if mode == "interior":
        sheet.append(list(range(30)))
    elif mode == "tail":
        for i in range(9, 139):
            sheet[f"A{i}"] = i
    else:
        sheet.append(["x" * 80] * 15)
        sheet.append(["y" * 80] * 15)
        sheet.append(["z" * 80] * 15)
    source = stage(tmp_path, monkeypatch, sheet, "Fill every cell in D8:H8.")

    async def ask(prompt):
        assert "Unlisted cells within" not in prompt and "Omitted cells may contain data" in prompt
        return reply(sheet, {"D8": 6})

    _, _, calls = await submit(tmp_path, source, ask)
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["blank_source", "removed_on_retry", "already_present"])
async def test_explicit_link_with_blank_source_or_omitted_edit(tmp_path, monkeypatch, mode):
    sheet, *_ = periods("stock")
    ref = "D2" if mode == "blank_source" else "C2"
    if mode == "already_present":
        sheet["E3"] = "=C2"
    source = stage(tmp_path, monkeypatch, sheet, f"E3 must directly reference {ref}.")
    original = {"B3": 15}
    if mode != "already_present":
        original["E3"] = 0
    first = reply(sheet, original)
    attempts = [first, reply(sheet, {"B3": 15} if mode == "removed_on_retry" else {"B3": 15, "E3": "=" + ref})]

    async def ask(prompt):
        return attempts.pop(0)

    actual, record, calls = await submit(tmp_path, source, ask)
    assert calls == (1 if mode == "already_present" else 2)
    if mode == "removed_on_retry":
        assert record == first and actual["E3"].value == 0
    else:
        assert actual["E3"].value == "=" + ref
