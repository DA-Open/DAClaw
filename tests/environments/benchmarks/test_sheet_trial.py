"""Exercise the model-visible and grading boundaries using synthetic workbooks."""
from hashlib import sha256
from io import BytesIO
import json
import os
from unittest.mock import MagicMock

from openpyxl import Workbook, load_workbook
import pytest

from environments.benchmarks.harness_product import sheet_trial, sheet_trial_grader


@pytest.fixture
def trial(tmp_path, monkeypatch):
    instruction = "Complete the fixture workbook from the given assumptions."
    root, out = tmp_path / "data", tmp_path / "out"
    (root / "spreadsheet").mkdir(parents=True)
    out.mkdir()
    descriptor = {"instruction": instruction, "answer_position": "B13-PRIVATE",
                  "golden_response_path": "HIDDEN-REFERENCE.xlsx"}
    (root / "spreadsheet" / "case.json").write_text(json.dumps(descriptor), encoding="utf-8")
    book = Workbook()
    sheet = book.active
    sheet.title = "PPA"
    sheet["C2"] = "Fixture assumption"
    sheet["D2"] = 6
    sheet["C4"] = "Fixture output"
    sheet["E5"].number_format = "0.00"
    sheet.merge_cells("C6:D6")
    content = BytesIO()
    book.save(content)
    raw = content.getvalue()
    monkeypatch.setattr(sheet_trial, "_INSTRUCTION_HASH", sha256(instruction.encode()).hexdigest())
    monkeypatch.setattr(sheet_trial.workbook, "original", lambda _: raw)
    return root, out, raw


@pytest.mark.asyncio
async def test_only_workbook_evidence_reaches_model_and_edits_preserve_input(trial):
    root, out, raw = trial
    history = []

    async def ask(prompt):
        history.append(prompt)
        if len(history) == 1:
            return '{"edits":{"D4":"=WEBSERVICE(\"https://example.com/\")"}}'
        return '{"edits":{"D4":"=SUM(D2:E2)"}}'

    output = await sheet_trial.solve(root, out, ask)
    assert output == out / "submission.xlsx" and output.is_absolute()
    assert len(history) == 2
    for prompt in history:
        assert "Complete the fixture workbook" in prompt and "D2=6" in prompt
        assert "B13-PRIVATE" not in prompt and "HIDDEN-REFERENCE" not in prompt
        assert "WEBSERVICE" not in prompt and len(prompt) <= 8_000
    assert "previous reply was invalid" in history[1]
    original = load_workbook(BytesIO(raw)).active
    result = load_workbook(output).active
    assert result["D2"].value == original["D2"].value
    assert result["D4"].value == "=SUM(D2:E2)"
    assert result.merged_cells.ranges == original.merged_cells.ranges
    assert result["E5"].number_format == original["E5"].number_format


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    '{"edits":{"D2":"=D2+1"}}',
    '{"edits":{"E7":"=D2+1"}}',
    '{"edits":{"D6":"=D2+1"}}',
    '{"edits":{"D4":"=External!D2"}}',
    '{"edits":{"D4":"=SUM([outside.xlsx]PPA!D2)"}}',
    '{"edits":{"D4":"=SUM(D2:D999)"}}',
    '{"edits":{"D4":"=1+2"}}',
    '{"edits":{"D4":"=D2","d4":"=D2+1"}}',
])
async def test_invalid_edits_are_retried_once_and_never_written(trial, reply):
    root, out, _ = trial
    count = 0

    async def ask(_):
        nonlocal count
        count += 1
        return reply

    with pytest.raises(ValueError, match="did not supply valid"):
        await sheet_trial.solve(root, out, ask)
    assert count == 2
    assert not (out / "submission.xlsx").exists()


@pytest.mark.asyncio
async def test_prompt_budget_fails_closed_without_truncating_or_calling(trial, monkeypatch):
    root, out, _ = trial
    monkeypatch.setattr(sheet_trial, "_PROMPT_LIMIT", 30)

    async def ask(_):
        pytest.fail("over-budget prompts must never reach the model")

    with pytest.raises(ValueError, match="exceeds the prompt budget"):
        await sheet_trial.solve(root, out, ask)
    assert not (out / "submission.xlsx").exists()


def test_scoring_wrapper_passes_submission_to_separate_runner_unchanged(trial, monkeypatch):
    root, out, raw = trial
    submission = out / "submission.xlsx"
    submission.write_bytes(raw)

    def run(directory, mode, candidate):
        assert directory == root and mode == "submission" and candidate == submission
        return {"passed": False, "judge": "mock grader"}

    monkeypatch.setattr(sheet_trial_grader, "_run_grader", run)
    assert sheet_trial.grade(root, out) == {"passed": False, "judge": "mock grader"}
    assert submission.read_bytes() == raw


@pytest.mark.asyncio
async def test_protected_book_never_reaches_model(trial, monkeypatch):
    root, out, raw = trial
    book = load_workbook(BytesIO(raw))
    book.security.lockStructure = True
    protected = BytesIO()
    book.save(protected)
    monkeypatch.setattr(sheet_trial.workbook, "original", lambda _: protected.getvalue())

    async def ask(_):
        pytest.fail("protected workbook sent to model")

    with pytest.raises(ValueError, match="保护"):
        await sheet_trial.solve(root, out, ask)
    assert not (out / "submission.xlsx").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX session ownership")
@pytest.mark.parametrize("managed, leader", [(False, True), (True, False), (True, True)])
def test_grader_session_ownership(monkeypatch, tmp_path, managed, leader):
    monkeypatch.setenv("DARA_EVAL_MANAGED_GRADE", str(int(managed)))
    monkeypatch.setattr(os, "getsid", lambda pid: os.getpid() if leader else os.getpid() + 1)
    launch = MagicMock()
    process = launch.return_value.__enter__.return_value
    process.communicate.return_value = (b'{"ok": true}', None)
    process.returncode = 0
    monkeypatch.setattr(sheet_trial_grader.subprocess, "Popen", launch)
    assert sheet_trial_grader._invoke(["judge"], tmp_path, {}, None) == {"ok": True}
    owned = managed and leader
    assert launch.call_args.kwargs["start_new_session"] is not owned
    process.communicate.assert_called_once_with(timeout=None if owned else sheet_trial_grader._TIMEOUT)
