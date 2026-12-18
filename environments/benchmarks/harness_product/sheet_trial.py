"""Formula-only solver for the pinned SpreadsheetBench 2 Verified workbook."""
from hashlib import sha256
import json
from pathlib import Path

from harness.tools.formula_workbook import MAX_PROMPT_CHARS, formula_copy, open_formula_workbook, sheet_prompt

from . import workbook

_INSTRUCTION_HASH = "8fb4512ba3c49f66bbf45171b5e7b790da4e6a22eb7e99cc1bcacd7ea98a1b5e"
_PROMPT_LIMIT = MAX_PROMPT_CHARS
_MAX_ATTEMPTS = 2


async def solve(root: Path, out: Path, ask) -> Path:
    """Pass the verified instruction plus a worksheet projection to the provided model."""
    root, out = root.resolve(strict=True), out.resolve(strict=True)
    destination = out / "submission.xlsx"
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("submission.xlsx already exists")
    raw = workbook.original(root)
    descriptor = json.loads((root / "spreadsheet" / "case.json").read_text(encoding="utf-8-sig"))
    instruction = descriptor.get("instruction")
    if not isinstance(instruction, str) or sha256(instruction.encode()).hexdigest() != _INSTRUCTION_HASH:
        raise ValueError("the trusted instruction changed")
    book = open_formula_workbook(raw)
    if book.sheetnames != ["PPA"]:
        raise ValueError("the trusted workbook layout changed")
    sheet = book.active
    base, feedback = sheet_prompt(sheet, instruction), ""
    for _ in range(_MAX_ATTEMPTS):
        prompt = base + feedback
        if len(prompt) > _PROMPT_LIMIT:
            raise ValueError("the complete worksheet projection exceeds the prompt budget")
        reply = await ask(prompt)
        try:
            content = formula_copy(book, reply)
        except ValueError as exc:
            feedback = "\nThe previous reply was invalid: " + str(exc) + ". Return corrected JSON only."
        else:
            with destination.open("xb") as target:
                target.write(content)
            return destination
    raise ValueError("the model did not supply valid formula edits")


def grade(root: Path, out: Path) -> dict:
    """Call only from the independent grading process."""
    from .sheet_trial_grader import grade_submission

    return grade_submission(root, out)
