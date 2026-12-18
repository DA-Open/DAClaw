"""The managed desktop owns inputs, the consent and the execution slot."""
import asyncio
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product.batch_index import TaskIndex
from harness.contracts import Actor, HarnessError
from harness.evaluation_profile import FORMAL_MODEL
from harness.research_scores import archive_name, published_scores
from scripts.harness import desktop_evaluations as local

OWNER = Actor(scope_id="test", actor_id="runner")
OTHER = Actor(scope_id="test", actor_id="other")
SUITE = "agenticdatabench"
DATA = b"sealed input"
PIN = sha256(DATA).hexdigest()


class Models:
    profile = {"base_url": "https://api.openai.com/v1", "model": FORMAL_MODEL, "api_key": "never-export"}

    async def get(self, actor):
        assert actor == OWNER
        return self.profile


@pytest.fixture
def materials(tmp_path, monkeypatch):
    data = tmp_path / "题库" / "official" / SUITE
    data.mkdir(parents=True)
    (data / "source.zip").write_bytes(DATA)
    for item in ("a", "b", "c"):
        (data / (item + ".csv")).write_text(item)
    index = TaskIndex("development", ("a", "b", "c"), 5, ("source.zip",),
                      {"a": ("a.csv",), "b": ("b.csv",), "c": ("c.csv",)}, {"source.zip": PIN})

    def discover(suite, folder):
        assert suite == SUITE and folder == data
        return index

    monkeypatch.setattr(local, "discover", discover)
    monkeypatch.setattr(local.FormalEvaluationRunner, "_csv_grader", lambda self: {})
    return data


def new(tmp_path, owner=OWNER, models=None):
    return local.DesktopEvaluations(owner, tmp_path / "state", models or Models(), features=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["sheet", "datascibench"])
async def test_mac_desktop_keeps_configured_but_unsupported_scores_pending(tmp_path, monkeypatch, suite):
    from environments.benchmarks.harness_product import isolated_datasci, local_sheet, sheet_batch_grader
    from harness import research_evaluation_formal as formal

    for module in (local_sheet, sheet_batch_grader, formal):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    for module in (sheet_batch_grader, isolated_datasci, formal):
        monkeypatch.setattr(module, "os", SimpleNamespace(name="posix", access=os.access, X_OK=os.X_OK,
                                                         fstat=os.fstat, environ={}))
    folder = tmp_path / ("spreadsheet" if suite == "sheet" else suite)
    folder.mkdir()
    (folder / "source.zip").write_bytes(DATA)
    office = tmp_path / "soffice"
    office.touch(mode=0o700)
    lab = new(tmp_path)
    lab.runner.environ = {
        "DARA_EVAL_SHEET_GRADER": str(folder), "DARA_EVAL_SOFFICE": str(office),
        "DARA_EVAL_DATASCI_RUNTIME": "wsl-ubuntu-docker",
    }
    task = "Template/01_01" if suite == "sheet" else "bcb1089"
    index = TaskIndex("test", (task,), 1, ("source.zip",), pins={"source.zip": PIN})
    monkeypatch.setattr(local, "discover", lambda *_: index)
    monkeypatch.setattr(lab, "_index", lambda *_: (local.Directory.open(folder), index))
    board = await lab.board(desktop=True)
    card = next(card for card in board["benchmarks"] if card["suite"] == suite)
    assert card["kind"] == "pending" and "reason" not in card
    assert lab._inspect(suite, "synthetic")["kind"] == "pending"
    plan = lab._prepare(suite, "synthetic", None, 0, 1, "account", "fixture")
    assert plan.public["kind"] == "pending" and plan.dependencies == {}

    monkeypatch.setattr(local.Selection, "snapshot", lambda *args, **kwargs: {"source.zip": PIN})

    async def submitted(selected_suite, case, root, output, dependencies, key_at_dispatch, *, features):
        assert selected_suite == suite and dependencies == {}
        return "completed", None, dict(task=case, model_calls=1, submission_sha256=PIN,
                                        grading="ungraded", denominator=0)

    monkeypatch.setattr(lab.runner, "run_selected", submitted)
    plan = await lab.command("prepare", suite=suite, dataset_ref="synthetic", offset=0, count=1)
    row = await lab.command("start", plan_id=plan["plan_id"], confirm_paid=True)
    await lab.wait()
    score = json.loads((lab.outputs / row["id"] / "score.json").read_bytes())
    assert (score["kind"], score["status"], score["submitted"], score["graded"]) == ("pending", "completed", 1, 0)
    assert local.verify_receipts(lab.state / (row["id"] + ".json"))
    restored, = (await new(tmp_path).board(desktop=False))["results"]
    assert restored["kind"] == "pending" and restored["submitted"] == 1


def test_desktop_runtime_exposes_only_supported_grader_options(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import isolated_datasci, local_sheet, sheet_batch_grader

    lab = new(tmp_path)
    system = tmp_path / "System32"
    system.mkdir()
    launcher = system / "wsl.exe"
    launcher.touch()
    office = tmp_path / "soffice.com"
    office.touch()
    library = tmp_path / "libs"
    library.mkdir()
    lab.runner.environ = {
        "SYSTEMROOT": str(tmp_path), "DARA_EVAL_DATASCI_RUNTIME": "wsl-ubuntu-docker",
        "DARA_EVAL_SOFFICE": str(office), "DARA_EVAL_LO_LIBRARY_PATH": str(library),
        "DARA_EVAL_SHEET_GRADER": str(tmp_path),
    }
    monkeypatch.setattr(local_sheet, "_grader_sources", lambda *args, **kwargs: {})
    for module in (local_sheet, sheet_batch_grader):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(sheet_batch_grader, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(isolated_datasci, "os", SimpleNamespace(name="nt"))
    assert lab._dependencies("sheet") == ({"DARA_EVAL_SOFFICE": str(office)}, None)
    assert lab._dependencies("datascibench") == ({"DARA_EVAL_DATASCI_RUNTIME": "wsl-ubuntu-docker"}, None)
    launcher.unlink()
    assert lab._dependencies("datascibench") == ({}, None)

    office = tmp_path / "soffice"
    office.touch(mode=0o700)
    lab.runner.environ["DARA_EVAL_SOFFICE"] = str(office)
    for module in (local_sheet, sheet_batch_grader):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(sheet_batch_grader, "os", SimpleNamespace(name="posix", access=os.access, X_OK=os.X_OK))
    monkeypatch.setattr(isolated_datasci, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(sheet_batch_grader, "shutil", SimpleNamespace(which=lambda command, **_: "/bin/" + command))
    assert lab._dependencies("sheet") == ({}, None)
    office.with_name("python").touch(mode=0o700)
    launcher.touch()
    assert lab._dependencies("sheet") == ({"DARA_EVAL_SOFFICE": str(office),
                                          "DARA_EVAL_LO_LIBRARY_PATH": str(library)}, None)
    assert lab._dependencies("datascibench") == ({}, None)
    monkeypatch.setattr(sheet_batch_grader, "shutil", SimpleNamespace(which=lambda *a, **kw: None))
    assert lab._dependencies("sheet") == ({}, None)


@pytest.mark.asyncio
async def test_windows_preparation_checks_the_selected_workbooks(tmp_path, monkeypatch):
    from openpyxl import Workbook

    from environments.benchmarks.harness_product import batch_data, sheet_batch, sheet_batch_grader

    folder = tmp_path / "spreadsheet"
    folder.mkdir()
    plain = BytesIO()
    Workbook().save(plain)
    complex_book = BytesIO(plain.getvalue())
    with ZipFile(complex_book, "a") as archive:
        archive.writestr("xl/drawings/vmlDrawing1.vml", "synthetic annotation")
    package = folder / "verified.zip"
    root_path = "spreadsheetbench-v2-verified/Template/"
    with ZipFile(package, "w") as archive:
        rows = [
            dict(id="01_01", spreadsheet_path="plain.xlsx", golden_response_path="plain.xlsx"),
            dict(id="01_02", spreadsheet_path="plain.xlsx", golden_response_path="plain.xlsx"),
            dict(id="02_04", spreadsheet_path="plain.xlsx", golden_response_path="complex.xlsx"),
            dict(id="02_05", spreadsheet_path="complex.xlsx", golden_response_path="plain.xlsx"),
        ]
        archive.writestr(root_path + "dataset.json", json.dumps(rows))
        archive.writestr(root_path + "plain.xlsx", plain.getvalue())
        archive.writestr(root_path + "complex.xlsx", complex_book.getvalue())
    digest = sha256(package.read_bytes()).hexdigest()
    monkeypatch.setitem(batch_data._PINS["sheet"], "verified.zip", digest)
    index = TaskIndex("Verified", tuple("Template/" + row["id"] for row in rows), 4,
                      ("verified.zip",), pins={"verified.zip": digest})
    lab = new(tmp_path)
    lab.runner.environ = {"DARA_EVAL_SHEET_GRADER": str(tmp_path)}
    monkeypatch.setattr(lab, "_index", lambda *_: (local.Directory.open(folder), index))
    deps = {"DARA_EVAL_SOFFICE": "synthetic-office"}
    monkeypatch.setattr(lab, "_dependencies", lambda *_: (deps, None))
    monkeypatch.setattr(local, "os", SimpleNamespace(name="nt", fsync=os.fsync, replace=os.replace))
    row_reads = []
    read_rows = sheet_batch._rows

    def count_rows(book, partition):
        row_reads.append(partition)
        return read_rows(book, partition)

    monkeypatch.setattr(sheet_batch, "_rows", count_rows)
    for offset, count, kind, options, pending in (
        (0, 2, "task", deps, None), (2, 2, "pending", {}, None), (1, 3, "task", deps, 2),
    ):
        dto = await lab.command("prepare", suite="sheet", dataset_ref="synthetic", offset=offset, count=count)
        plan = lab._get("plan", dto["plan_id"])
        assert plan.public["kind"] == kind and plan.dependencies == options
        assert (plan.sheet_grader is not None) == bool(options)
        assert "known_pending" not in plan.public
        assert ("known_pending" in dto) == (pending is not None)
        assert dto.get("known_pending") == pending
    assert row_reads == ["Template"] * 3

    monkeypatch.setattr(sheet_batch_grader, "runtime_status", lambda *_: {"ready": True})
    monkeypatch.setattr(local.Selection, "snapshot", lambda *args, **kwargs: {"verified.zip": digest})

    async def submit(suite, task, root, output, dependencies, key_at_dispatch, *, features):
        assert dependencies == deps
        graded = task == "Template/01_02"
        return "completed", None, dict(task=task, model_calls=1, submission_sha256=PIN,
                                        grading="passed" if graded else "ungraded", denominator=int(graded))

    monkeypatch.setattr(lab.runner, "run_selected", submit)
    receipt = await lab.command("start", plan_id=dto["plan_id"], confirm_paid=True)
    await lab.wait()
    output = lab.outputs / receipt["id"]
    score = json.loads((output / "score.json").read_bytes())
    assert (score["submitted"], score["graded"], score["passed"]) == (3, 1, 1)
    for path in ("manifest.json", "score.json", "case-000002.json"):
        assert "known_pending" not in (output / path).read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize(("suite", "usual_kind"), [
    ("memoryagentbench", "task"), ("personamem-v3", "component"), ("longmemeval-v2", "component"),
])
async def test_prepare_reports_partial_memory_pending_only(tmp_path, monkeypatch, suite, usual_kind):
    from environments.benchmarks.harness_product import batch_memory_grade

    folder = tmp_path / suite
    folder.mkdir()
    (folder / "source.zip").write_bytes(DATA)
    index = TaskIndex("test", ("a", "b", "c"), 3, ("source.zip",), pins={"source.zip": PIN})
    lab = new(tmp_path)
    monkeypatch.setattr(lab, "_index", lambda *_: (local.Directory.open(folder), index))
    monkeypatch.setattr(lab, "_dependencies", lambda *_: ({}, None))
    checked = []

    def pending_many(actual_suite, ids, actual_folder):
        assert (actual_suite, actual_folder) == (suite, folder)
        checked.append(ids)
        return {task: task in ("a", "b") for task in ids}

    monkeypatch.setattr(batch_memory_grade, "pending_many", pending_many)
    for offset, count, kind, pending in (
        (0, 1, "pending", None), (2, 1, usual_kind, None), (0, 2, "pending", None), (0, 3, usual_kind, 2),
    ):
        dto = await lab.command("prepare", suite=suite, dataset_ref="synthetic", offset=offset, count=count)
        assert dto["kind"] == kind and dto["planned"] == count
        assert ("known_pending" in dto) == (pending is not None)
        assert dto.get("known_pending") == pending
        assert "known_pending" not in lab._get("plan", dto["plan_id"]).public
    assert checked == [("a",), ("c",), ("a", "b"), ("a", "b", "c")]


async def plan(lab, tmp_path, custom=False):
    grant = lab.grant("dataset", str(tmp_path / "题库"))
    assert set(grant) == {"ref", "label"} and grant["label"] == "题库"
    fields = dict(suite=SUITE, dataset_ref=grant["ref"])
    inspected = await lab.command("inspect", **fields)
    assert (inspected["total"], inspected["available"]) == (5, 3)
    kwargs = {}
    if custom:
        base = tmp_path / "reports"
        base.mkdir(exist_ok=True)
        kwargs["output_ref"] = lab.grant("output", str(base))["ref"]
    return await lab.command("prepare", **fields, **kwargs, offset=1, count=2)


@pytest.fixture
def workbook_batch(tmp_path, monkeypatch):
    from openpyxl import Workbook

    from environments.benchmarks.harness_product import batch_data, local_sheet, sheet_batch, sheet_batch_grader

    folder = tmp_path / "spreadsheet"
    folder.mkdir()
    workbook = Workbook()
    workbook.active["A1"] = 2
    raw = BytesIO()
    workbook.save(raw)
    archive = folder / "verified.zip"
    prefix = "spreadsheetbench-v2-verified/Template/"
    with ZipFile(archive, "w") as package:
        package.writestr(prefix + "dataset.json", json.dumps([dict(
            id="91_01", instruction="Use the visible table.", spreadsheet_path="input.xlsx",
            golden_response_path="reference.xlsx")]))
        for name in ("input.xlsx", "reference.xlsx"):
            package.writestr(prefix + name, raw.getvalue())
    digest = sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(sheet_batch, "ARCHIVE", digest)
    monkeypatch.setitem(batch_data._PINS["sheet"], "verified.zip", digest)
    scorer = tmp_path / "trusted-grader"
    source = scorer / "evaluation/evaluation.py"
    source.parent.mkdir(parents=True)
    payload = b"raise AssertionError('offline fixture must never execute')\n"
    source.write_bytes(payload)
    monkeypatch.setattr(local_sheet, "_SOURCE", {"evaluation/evaluation.py": sha256(payload).hexdigest()})
    monkeypatch.setattr(sheet_batch_grader, "runtime_status", lambda *args: {"ready": True})

    lab = new(tmp_path)
    lab.runner.environ = {
        "DARA_EVAL_SHEET_GRADER": str(scorer), "DARA_EVAL_SOFFICE": str(tmp_path / "synthetic-soffice.com"),
    }
    monkeypatch.setenv("DARA_EVAL_SHEET_GRADER", str(scorer))
    index = TaskIndex("Verified", ("Template/91_01",), 1, ("verified.zip",), pins={"verified.zip": digest})
    monkeypatch.setattr(lab, "_index", lambda *_: (local.Directory.open(folder), index))
    return lab, scorer, source


@pytest.mark.asyncio
@pytest.mark.parametrize("became_ready", [False, True])
async def test_pending_workbook_plan_delivers_without_staging_any_grader(workbook_batch, monkeypatch, became_ready):
    from environments.benchmarks.harness_product import local_sheet, sheet_batch

    lab, scorer, _ = workbook_batch
    missing = str(scorer.with_name("missing-grader"))
    lab.runner.environ["DARA_EVAL_SHEET_GRADER"] = missing
    monkeypatch.setenv("DARA_EVAL_SHEET_GRADER", missing)
    plan = await lab.command("prepare", suite="sheet", dataset_ref="fixture", offset=0, count=1)
    assert plan["kind"] == "pending"
    if became_ready:
        lab.runner.environ["DARA_EVAL_SHEET_GRADER"] = str(scorer)
        monkeypatch.setenv("DARA_EVAL_SHEET_GRADER", str(scorer))

    def forbidden(*args, **kwargs):
        pytest.fail("a pending plan must not read or run a scorer")

    monkeypatch.setattr(local_sheet, "_grader_sources", forbidden)
    monkeypatch.setattr(sheet_batch, "grade", forbidden)

    async def submit(suite, task, root, output, dependencies, key_at_dispatch, *, features):
        assert dependencies == {} and not (root / "sheet-grader").exists()
        output.mkdir()

        async def ask(_):
            return '{"action":"edit","edits":[{"sheet":"Sheet","cell":"A2","formula":"=SUM(A1)"}]}'

        artifact = await local_sheet.solve(root, output, ask, task)
        grade = await local_sheet.grade(root, output, task)
        assert grade["graded"] is False and grade["denominator"] == 0
        return "completed", None, dict(task=task, model_calls=1, grading="ungraded", denominator=0,
                                       submission_sha256=sha256(artifact.read_bytes()).hexdigest())

    monkeypatch.setattr(lab.runner, "run_selected", submit)
    row = await lab.command("start", plan_id=plan["plan_id"], confirm_paid=True)
    await lab.wait()
    output = lab.outputs / row["id"]
    assert (output / "case-000001/submission.xlsx").is_file()
    receipt = json.loads((output / "score.json").read_bytes())
    assert (receipt["kind"], receipt["status"], receipt["submitted"], receipt["graded"]) == (
        "pending", "completed", 1, 0)
    assert local.verify_receipts(lab.state / (row["id"] + ".json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "changed", "runtime"])
async def test_planned_workbook_grader_must_still_match_its_pins(workbook_batch, monkeypatch, change):
    from environments.benchmarks.harness_product import sheet_batch_grader

    lab, _, source = workbook_batch
    plan = await lab.command("prepare", suite="sheet", dataset_ref="fixture", offset=0, count=1)
    assert plan["kind"] == "task"
    if change == "missing":
        source.unlink()
        monkeypatch.delenv("DARA_EVAL_SHEET_GRADER")
    elif change == "changed":
        source.write_bytes(b"unverified replacement")
    else:
        monkeypatch.setattr(sheet_batch_grader, "runtime_status", lambda *args: {"ready": False})

    async def forbidden(*args, **kwargs):
        pytest.fail("a planned scorer cannot disappear or change before dispatch")

    monkeypatch.setattr(lab.runner, "run_selected", forbidden)
    row = await lab.command("start", plan_id=plan["plan_id"], confirm_paid=True)
    await lab.wait()
    output = lab.outputs / row["id"]
    failure = json.loads((output / "failure.json").read_bytes())
    assert failure["type"] == ("FileNotFoundError" if change == "missing" else "ValueError")
    receipt = json.loads((output / "score.json").read_bytes())
    assert (receipt["kind"], receipt["status"], receipt["submitted"], receipt["graded"]) == ("task", "failed", 0, 0)


@pytest.mark.asyncio
async def test_scored_workbook_uses_the_confirmed_grader_directory(workbook_batch, monkeypatch):
    lab, scorer, source = workbook_batch
    plan = await lab.command("prepare", suite="sheet", dataset_ref="fixture", offset=0, count=1)
    assert plan["kind"] == "task"
    replacement = str(scorer.with_name("unconfirmed-grader"))
    monkeypatch.setenv("DARA_EVAL_SHEET_GRADER", replacement)
    lab.runner.environ["DARA_EVAL_SHEET_GRADER"] = replacement

    async def submit(suite, task, root, output, dependencies, key_at_dispatch, *, features):
        assert dependencies["DARA_EVAL_SOFFICE"]
        assert (root / "sheet-grader/evaluation/evaluation.py").read_bytes() == source.read_bytes()
        return "completed", None, dict(task=task, model_calls=1, submission_sha256=PIN, grading="passed")

    monkeypatch.setattr(lab.runner, "run_selected", submit)
    row = await lab.command("start", plan_id=plan["plan_id"], confirm_paid=True)
    await lab.wait()
    output = lab.outputs / row["id"]
    receipt = json.loads((output / "score.json").read_bytes())
    assert (receipt["kind"], receipt["status"], receipt["submitted"], receipt["graded"]) == ("task", "completed", 1, 1)
    assert "sheet_grader" not in json.loads((output / "manifest.json").read_bytes())["plan"]


@pytest.mark.asyncio
async def test_plan_pins_recipient_and_range_for_identically_named_models(tmp_path, materials):
    class Accounts:
        async def profiles(self, actor):
            return dict(active_id="a", items=[
                dict(id=name, name=name, model=FORMAL_MODEL, base_url=f"https://{name}.example/v1/private")
                for name in ("a", "b")])

        async def evaluation(self, actor, profile_id):
            assert profile_id == "b"
            return dict(model=FORMAL_MODEL, recipient="b.example", revision="private-binding")

    lab = new(tmp_path, models=Accounts())
    grant = lab.grant("dataset", str(tmp_path / "题库"))
    for offset in (0, 1):
        dto = await lab.command("prepare", suite=SUITE, dataset_ref=grant["ref"], profile_id="b",
                                offset=offset, count=1)
        assert (dto["profile_id"], dto["recipient"], dto["offset"]) == ("b", "b.example", offset)
        assert lab._get("plan", dto["plan_id"]).inputs.ids == (("a", "b")[offset],)
        assert all(value not in json.dumps(dto) for value in ("private", grant["ref"], "a.example"))


@pytest.mark.asyncio
async def test_two_distinct_cases_replay_recovery_and_summary_only(tmp_path, materials, monkeypatch):
    lab = new(tmp_path)
    visited = []

    async def selected(suite, case, root, output, dependencies, key_at_dispatch, *, features):
        assert await key_at_dispatch() == "never-export"
        snapshot = root / "official" / SUITE
        assert (snapshot / "source.zip").read_bytes() == DATA and not (snapshot / "a.csv").exists()
        assert (snapshot / (case + ".csv")).read_text() == case
        visited.append(case)
        output.mkdir()
        (output / "trace.json").write_text("private-trace")
        return "completed", None, dict(task=case, model_calls=2, submission_sha256=PIN,
                                        grading="passed" if case == "b" else "failed")

    monkeypatch.setattr(lab.runner, "run_selected", selected)
    prepared = await plan(lab, tmp_path, custom=True)
    assert prepared["planned"] == 2 and prepared["max_calls"] == 24 and prepared["model_source"] == "account"
    assert prepared["recipient"] == "api.openai.com" and prepared["offset"] == 1
    start = dict(action="start", plan_id=prepared["plan_id"], confirm_paid=True)
    a, b = await asyncio.gather(lab.command(**start), lab.command(**start))
    assert a["id"] == b["id"]
    await lab.wait()
    assert visited == ["b", "c"]
    assert len(list((tmp_path / "reports").rglob("trace.json"))) == 2
    board = await lab.board(desktop=False)
    item, = board["results"]
    assert (item["calls"], item["graded"], item["passed"], item["finished"]) == (4, 2, 1, 2)
    assert set(board) == {"mode", "results"} and "can_reveal" not in item
    assert not any(x in json.dumps(board) for x in ("private-trace", "never-export", "trace.json", "path"))
    assert not any(b"never-export" in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
    state = lab.state / (item["id"] + ".json")
    assert local.verify_receipts(state)
    receipt = next((tmp_path / "reports").rglob("case-000002.json"))
    receipt.write_bytes(receipt.read_bytes() + b" ")
    assert not local.verify_receipts(state)
    assert "receipt_sha256" not in item
    await lab.close()
    reopened = new(tmp_path)
    assert (await reopened.command(**start))["id"] == a["id"]
    assert (await reopened.board(desktop=True))["results"][0]["can_reveal"]
    assert (await new(tmp_path, OTHER).board(desktop=False))["results"] == []
    assert visited == ["b", "c"]
    monkeypatch.setenv("DARA_EVAL_SCORE_DIRECTORY", str(tmp_path))
    archive = tmp_path / archive_name(OWNER)
    row = json.loads(next((tmp_path / "reports").rglob("score.json")).read_bytes())
    doc = {"schema": "dara.scores.v1", "owner": archive.stem, "rows": [row | {"trace": "private-trace"}]}
    archive.write_text(json.dumps(doc))
    assert published_scores(OWNER)[0]["source"] == "imported"
    assert "private-trace" not in json.dumps(published_scores(OWNER))
    (tmp_path / archive_name(OTHER)).write_text(json.dumps(doc))
    assert not published_scores(OTHER)
    doc["rows"][0]["passed"] = 7
    archive.write_text(json.dumps(doc))
    assert not published_scores(OWNER)


@pytest.mark.asyncio
async def test_changed_model_directory_and_untrusted_fields_block_dispatch(tmp_path, materials, monkeypatch):
    models = Models()
    lab = new(tmp_path, models=models)

    async def forbidden(*args, **kwargs):
        pytest.fail("no billable invocation")

    monkeypatch.setattr(lab.runner, "run_selected", forbidden)
    ticket = lab.grant("output", str(tmp_path / "题库"))
    with pytest.raises(HarnessError):
        await lab.command("inspect", suite=SUITE, dataset_ref=ticket["ref"])
    for path in ("relative", str(materials / "source.zip")):
        with pytest.raises((HarnessError, ValueError)):
            lab.grant("dataset", path)
    consent = await plan(lab, tmp_path)
    models.profile = models.profile | {"base_url": "https://not-api.openai.com/v1"}
    with pytest.raises(HarnessError):
        await lab.command("start", plan_id=consent["plan_id"], confirm_paid=True)
    assert (await lab.board(desktop=True))["model_source"] is None
    models.profile = Models.profile
    consent = await plan(lab, tmp_path)
    (materials / "source.zip").write_bytes(b"other")
    with pytest.raises(HarnessError):
        await lab.command("start", plan_id=consent["plan_id"], confirm_paid=True)
    (materials / "source.zip").write_bytes(DATA)
    os.link(materials / "b.csv", tmp_path / "other.csv")
    with pytest.raises(HarnessError):
        await plan(lab, tmp_path)


@pytest.mark.asyncio
async def test_cancel_stops_children_and_does_not_grade_or_repeat(tmp_path, materials, monkeypatch):
    lab = new(tmp_path)
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def block(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(lab.runner, "run_selected", block)
    first = await plan(lab, tmp_path)
    other = await plan(lab, tmp_path)
    opts = dict(action="start", plan_id=first["plan_id"], confirm_paid=True)
    row = await lab.command(**opts)
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(HarnessError):
        await lab.command("start", plan_id=other["plan_id"], confirm_paid=True)
    await lab.command("cancel", id=row["id"])
    await lab.wait()
    assert stopped.is_set()
    cancelled = await lab.command(**opts)
    assert cancelled["status"] == "cancelled" and cancelled["graded"] == 0 and cancelled["calls"] is None
    folder = lab.outputs / row["id"]
    interrupted = json.loads((folder / "case-000001.json").read_bytes())
    assert interrupted == dict(status="cancelled", task="b", result={"task": "b", "model_calls": None})
    assert not (folder / "case-000002.json").exists()
    assert cancelled["finished"] == cancelled["submitted"] == 0
    assert (await lab.board(desktop=True))["active"] is None



@pytest.mark.asyncio
async def test_single_index_per_selection_and_expiring_consent(tmp_path, materials, monkeypatch):
    lab = new(tmp_path)
    original, reads = local.discover, []

    def inspect_once(suite, path):
        reads.append(path)
        return original(suite, path)

    monkeypatch.setattr(local, "discover", inspect_once)
    monkeypatch.setattr(local, "monotonic", lambda: 10)
    prepared = await plan(lab, tmp_path)
    assert reads == [materials]
    monkeypatch.setattr(local, "monotonic", lambda: 311)
    with pytest.raises(HarnessError):
        await lab.command("start", plan_id=prepared["plan_id"], confirm_paid=True)
    grant = lab.grant("dataset", str(materials))
    await lab.command("inspect", suite=SUITE, dataset_ref=grant["ref"])
    materials.rename(materials.with_name("previous"))
    materials.mkdir()
    with pytest.raises(HarnessError):
        await lab.command("prepare", suite=SUITE, dataset_ref=grant["ref"], offset=0, count=1)
    assert not lab.active and not lab.records


@pytest.mark.asyncio
async def test_snapshot_checks_content_not_only_size_and_dates(tmp_path, materials):
    lab = new(tmp_path)
    prepared = await plan(lab, tmp_path)
    selection = lab._get("plan", prepared["plan_id"]).inputs
    path = materials / "c.csv"
    stat = path.stat()
    path.write_text("d")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(ValueError):
        selection.snapshot(tmp_path / "state", local.Event())


@pytest.mark.asyncio
async def test_failed_dispatch_stops_spending_and_interrupted_records_do_not_restart(tmp_path, materials, monkeypatch):
    lab = new(tmp_path)
    called = []

    async def failed(suite, key, *args, **kwargs):
        called.append(key)
        return "failed", "protocol failure", {"task": key, "model_calls": 1}

    monkeypatch.setattr(lab.runner, "run_selected", failed)
    prepared = await plan(lab, tmp_path)
    command = dict(action="start", plan_id=prepared["plan_id"], confirm_paid=True)
    row = await lab.command(**command)
    await lab.wait()
    assert called == ["b"]
    item, = (await lab.board(desktop=False))["results"]
    assert (item["finished"], item["calls"], item["errors"], item["status"]) == (1, 1, 1, "failed")
    state = lab.state / (row["id"] + ".json")
    entry = json.loads(state.read_bytes())
    entry["summary"].update(status="running", extra="internal data", reason="private path")
    state.write_text(json.dumps(entry))
    reopened = new(tmp_path)
    replay = await reopened.command(**command)
    assert replay["status"] == "interrupted" and replay["calls"] is None
    assert "extra" not in replay and not reopened.active and called == ["b"]
    assert "private path" not in json.dumps(await reopened.board(desktop=False))


@pytest.mark.asyncio
async def test_no_duplicate_result_while_scratch_is_being_removed(tmp_path, materials, monkeypatch):
    lab = new(tmp_path)
    cleaning = local.Event()
    finish = local.Event()
    remove = local.TemporaryDirectory.cleanup

    def cleanup(tmp):
        cleaning.set()
        finish.wait(5)
        remove(tmp)

    async def submitted(suite, key, *args, **kwargs):
        return "completed", None, dict(task=key, model_calls=1, submission_sha256=PIN, grading="passed")

    monkeypatch.setattr(local.TemporaryDirectory, "cleanup", cleanup)
    monkeypatch.setattr(lab.runner, "run_selected", submitted)
    prepared = await plan(lab, tmp_path)
    row = await lab.command("start", plan_id=prepared["plan_id"], confirm_paid=True)
    try:
        assert await asyncio.to_thread(cleaning.wait, 5)
        board = await lab.board(desktop=True)
        assert not (board["active"] and board["results"])
        await lab.command("cancel", id=row["id"])
    finally:
        finish.set()
        await lab.wait()
    result, = (await lab.board(desktop=False))["results"]
    assert result["status"] == "completed" and result["graded"] == 2


def test_admin_import_merges_summaries_only_per_account(tmp_path, monkeypatch):
    from scripts.harness.import_evaluation_scores import install

    monkeypatch.setenv("DARA_EVAL_SCORE_DIRECTORY", str(tmp_path))
    now = "2026-12-16T00:00:00+08:00"
    template = dict(id="a" * 32, suite="appworld", model=FORMAL_MODEL, kind="task",
                    status="completed", created_at=now, updated_at=now, split="历史样例",
                    total=None, planned=1, finished=1, submitted=1, graded=1, passed=0,
                    errors=0, calls=2, max_calls=2, prompt="private", trace=["private"])
    reports = tmp_path / "scores.json"
    reports.write_text(json.dumps(template))
    assert install(OWNER, tmp_path, [reports]) == 1
    assert not published_scores(OTHER)
    row, = published_scores(OWNER)
    assert row["max_calls"] == 2 and row["source"] == "imported" and row["passed"] == 0
    archive = tmp_path / archive_name(OWNER)
    assert b"private" not in archive.read_bytes()
    assert install(OWNER, tmp_path, [reports]) == 1
    next_row = template | dict(id="b" * 32, split="dev", total=57, max_calls=24)
    reports.write_text(json.dumps(dict(schema="dara.score_bundle.v1", rows=[template, next_row])))
    assert install(OWNER, tmp_path, [reports]) == 2
    original = archive.read_bytes()
    for bad in (template | {"passed": 1}, next_row | {"split": "local/share"},
                template | {"graded": 2}, next_row | {"max_calls": 2}, {"schema": "dara.scores.v1"}):
        reports.write_text(json.dumps(bad))
        with pytest.raises((ValueError, KeyError)):
            install(OWNER, tmp_path, [reports])
        assert archive.read_bytes() == original


def test_sql_component_failure_does_not_count_as_execution_score():
    from harness.research_assessment import project
    from harness.research_scores import score_fields

    now = "2026-12-16T00:00:00+08:00"
    row = dict(id="a" * 32, suite="spider2", model=FORMAL_MODEL, kind="task",
               status="completed", created_at=now, updated_at=now, split="Lite",
               total=2, planned=2, finished=0, submitted=0, graded=0, passed=0,
               errors=0, calls=0, max_calls=2 * local.describe("spider2")[2])
    for i, outcome in enumerate([dict(passed=False), dict(passed=True, execution_match=True)]):
        base = dict(task=str(i), suite="spider2", submission_sha256=PIN)
        result = dict(**base, model_calls=1)
        project(result, dict(**base, **outcome))
        local._accumulate(row, "completed", result)
    assert row["submitted"] == 2 and row["graded"] == row["passed"] == 1 and row["errors"] == 0
    assert score_fields(row)["sql_compile_failed"] == 1
    for invalid in (True, -1, 2):
        with pytest.raises(ValueError):
            score_fields(dict(row, sql_compile_failed=invalid))


def test_graded_memory_cases_retain_per_metric_denominators():
    from harness.research_assessment import project
    from harness.research_scores import score_fields

    now = "2026-12-16T00:00:00+08:00"
    row = dict(id="a" * 32, suite="memoryagentbench", model=FORMAL_MODEL, kind="task",
               status="completed", created_at=now, updated_at=now, split="官方分区",
               total=25, planned=3, finished=0, submitted=0, graded=0, passed=0,
               errors=0, calls=0, max_calls=60)
    for i, (metric, passed) in enumerate((("exact_match", False), ("substring_exact_match", True), (None, None))):
        base = dict(task=str(i), suite=row["suite"], submission_sha256=PIN)
        result = dict(**base, model_calls=2)
        project(result, dict(**base, metric=metric, passed=passed))
        assert not local._accumulate(row, "completed", result)
    assert row["graded"] == 2 and row["passed"] == 1 and row["submitted"] == 3
    assert score_fields(row)["metrics"] == {
        "exact_match": {"graded": 1, "passed": 0},
        "substring_exact_match": {"graded": 1, "passed": 1},
    }
    for invalid in ({"unknown": dict(graded=2, passed=1)}, {"exact_match": dict(graded=1, passed=1)},
                    {"exact_match": dict(graded=2, passed=True)}, {"exact_match": dict(graded=2, passed=0)},
                    {"exact_match": dict(graded=2, passed=1, trace="bad")}):
        with pytest.raises(ValueError):
            score_fields(row | {"metrics": invalid})
