"""Review bindings for selecting and grading DSBench analysis tasks."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile

from openpyxl import Workbook
import pytest

from environments.benchmarks.harness_product import batch_data, native_data, sample_run
from environments.benchmarks.harness_product.native_data_grader import _dsbench_match
from harness.research_benchmarks import SAMPLES


FIRST = "00000034/question5"
SECOND = "00000034/question1"
REVIEWED = (FIRST, SECOND, *(f"00000034/question{n}" for n in range(2, 17) if n != 5))
UNREVIEWED = "00000034/question17"
UNKNOWN = "00000034/question999"


@pytest.fixture
def bank(tmp_path, monkeypatch):
    folder = tmp_path / "official/dsbench"
    folder.mkdir(parents=True)
    workbook = Workbook()
    workbook.active.append(["value"])
    workbook.active.append([42])
    raw = BytesIO()
    workbook.save(raw)
    books = BytesIO()
    questions = [task.split("/")[1] for task in (*REVIEWED, UNREVIEWED)]
    with ZipFile(books, "w") as data:
        data.writestr("data/00000034/introduction.txt", "Public workbook.")
        data.writestr("data/00000034/input.xlsx", raw.getvalue())
        data.writestr("data/00000034/question5.txt", "Count the entries. a. 1 b. 2")
        for question in questions[1:]:
            data.writestr(f"data/00000034/{question}.txt", f"Find the value for {question}. a. 41 b. 42")
    archive = folder / "source.zip"
    with ZipFile(archive, "w") as source:
        source.writestr("upstream/data_analysis/data_old.zip", books.getvalue())
        source.writestr("upstream/data_analysis/data.json", json.dumps(dict(
            id="00000034", name="Synthetic analysis", url="", questions=questions,
            answers=["A", "B"] + ["A"] * (len(questions) - 2))))
        source.writestr("upstream/data_modeling/data.json", b"")
    fingerprint = sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setitem(batch_data._PINS["dsbench"], "source.zip", fingerprint)
    return tmp_path, fingerprint, books.getvalue()


def test_catalog_exposes_only_the_reviewed_questions(bank):
    folder, _, _ = bank
    index = batch_data.discover("dsbench", folder / "official/dsbench")
    assert index.ids == REVIEWED and index.total == 17
    assert UNREVIEWED not in index.ids and UNKNOWN not in index.ids
    assert index.inputs(()) == ()
    for selection in (index.ids[:2], index.ids[7:10], index.ids[-2:], index.ids):
        assert index.inputs(selection) == ("source.zip",)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [SECOND, REVIEWED[8], REVIEWED[-1]])
async def test_reviewed_selection_validates_actual_source_before_solver(bank, monkeypatch, selected):
    from environments.benchmarks.harness_product.native_data_inputs import DS_REVIEWED_INPUTS

    root, fingerprint, revised = bank
    folder = root / "official/dsbench"
    monkeypatch.setattr(native_data, "DS_SOURCE_SHA", fingerprint)
    assert selected in DS_REVIEWED_INPUTS
    _, visible = native_data._solve_inputs(folder, native_data._select(folder, "dsbench", selected))
    monkeypatch.setitem(DS_REVIEWED_INPUTS, selected, sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest())
    seen = []

    async def execute(_args, _root, case, _files):
        seen.append(case.id)
        return {"answer": "candidate", "verified": True, "model_calls": [{}],
                "tool_results": [{"tool": "data.query", "status": "succeeded"}]}

    monkeypatch.setattr(native_data, "_execute", execute)
    spec = replace(SAMPLES["dsbench"], task=selected)
    assert await sample_run.generate("dsbench", root, root / "ok", spec) == (1, True, "product-evidence.json")
    saved = json.loads((root / "ok/visible-input.json").read_bytes())
    assert saved == visible and "answers" not in saved and selected.split("/")[1] in saved["question"]
    for task in (UNREVIEWED, UNKNOWN):
        with pytest.raises(ValueError, match="review"):
            await sample_run.generate("dsbench", root, root / "unreviewed", replace(spec, task=task))

    read = native_data._solve_inputs

    def altered_question(root, case):
        files, current = read(root, case)
        return files, dict(current, question=current["question"] + " Changed question.")

    with monkeypatch.context() as altered:
        altered.setattr(native_data, "_solve_inputs", altered_question)
        with pytest.raises(ValueError, match="question or workbook changed"):
            await sample_run.generate("dsbench", root, root / "altered-question", spec)

    override = folder / "data_analysis/data.zip"
    override.parent.mkdir()
    override.write_bytes(revised)
    with pytest.raises(ValueError, match="archive"):
        await sample_run.generate("dsbench", root, root / "other-package", spec)
    override.unlink()
    with ZipFile(folder / "source.zip", "a") as archive:
        archive.writestr("changed.txt", "Metadata modification with identical visible input")
    with pytest.raises(ValueError, match="source"):
        await sample_run.generate("dsbench", root, root / "changed", spec)
    rejected = batch_data.discover("dsbench", folder)
    assert rejected.ids == () and rejected.inputs(rejected.ids) == ()
    assert seen == [selected]


@pytest.mark.asyncio
async def test_native_score_is_same_case_and_checks_source_pin(bank, monkeypatch):
    root, fingerprint, _ = bank
    monkeypatch.setattr(native_data, "DS_SOURCE_SHA", fingerprint)
    folder = root / "official/dsbench"
    for name, task, passed in (("first", FIRST, False), ("second", SECOND, True)):
        out = root / name
        out.mkdir()
        score = await native_data._score("dsbench", folder, task, "B", out)
        assert score["id"] == task and score["scored"] is True and score["passed"] is passed
    with pytest.raises(ValueError, match="review"):
        await native_data._score("dsbench", folder, UNREVIEWED, "B", root)
    with ZipFile(folder / "source.zip", "a") as archive:
        archive.writestr("changed", "same answers and workbook, different archive")
    out = root / "changed"
    out.mkdir()
    with pytest.raises(RuntimeError, match="independent offline scorer"):
        await native_data._score("dsbench", folder, SECOND, "B", out)
    assert not (out / "score.json").exists()


@pytest.mark.parametrize(("answer", "accepted"), [("42.0", True), ("42.01", False), ("about 42", False)])
def test_numeric_grading_keeps_exact_number_contract(answer, accepted):
    assert _dsbench_match(42, answer, "Find the value.") is accepted
