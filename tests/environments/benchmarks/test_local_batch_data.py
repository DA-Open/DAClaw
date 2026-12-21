"""Select real task IDs and stage only their declared sources."""
from hashlib import sha256
from io import BytesIO
import json
import shutil
import sqlite3
from zipfile import ZipFile

from openpyxl import Workbook
import pytest

from environments.benchmarks.harness_product import batch_data
from environments.benchmarks.harness_product.batch_index import TaskIndex


def test_task_index_only_requests_files_for_a_selection():
    blocked = TaskIndex("dev", (), 1, files=("manifest.json",))
    assert blocked.inputs(blocked.ids) == ()

    index = TaskIndex("dev", ("first", "second"), 2, files=("manifest.json",),
                      by_task={"first": ("first.csv",), "second": ("second.csv", "manifest.json")})
    assert index.inputs(iter(())) == ()
    assert index.inputs(iter(("second",))) == ("manifest.json", "second.csv")
    assert index.inputs(index.ids) == ("manifest.json", "first.csv", "second.csv")


def put(root, relative, data):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return sha256(data).hexdigest()


def lines(rows):
    return "\n".join(json.dumps(row) for row in rows).encode()


def make_database(root, relative):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE fixture (value INTEGER)")
        db.commit()
    finally:
        db.close()


def stage(root, chosen, *, index, official, suite):
    folder = official / suite
    for relative in index.inputs((chosen,)):
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative, target)
    return folder


def test_dacomp_lists_distinct_reports_and_only_copies_selected_database(tmp_path):
    from environments.benchmarks.harness_product import data_suites

    root = tmp_path / "arbitrary-folder"
    put(root, "dacomp-da.jsonl", lines([
        {"instance_id": f"dacomp-00{i}", "instruction": f"Report {i}"} for i in (1, 2, 3)
    ]))
    for i in (1, 2):
        make_database(root, f"dacomp-00{i}/dacomp-00{i}.sqlite")
    put(root, "dacomp-003/dacomp-003.sqlite", b"not an SQLite database")
    index = batch_data.discover("dacomp-da", root)
    assert index.ids == ("dacomp-001", "dacomp-002") and index.total == 3
    assert set(index.inputs(("dacomp-002",))) == {"dacomp-da.jsonl", "dacomp-002/dacomp-002.sqlite"}
    assert index.pins == {}
    official = tmp_path / "snapshot" / "official"
    chosen = "dacomp-002"
    stage(root, chosen, index=index, official=official, suite="dacomp-da")
    prepared = data_suites.prepare(official, "dacomp-da", data_suites.questions(official, "dacomp-da")[chosen])
    assert prepared.id == chosen and prepared.data[0][0] == f"{chosen}.sqlite"


def test_dacomp_excludes_paths_outside_authorized_folder(tmp_path):
    root = tmp_path / "bank"
    put(tmp_path, "separate/dacomp-002.sqlite", b"on a different mount")
    put(root, "dacomp-da.jsonl", lines([
        {"instance_id": "../separate", "instruction": "Do not read it"},
        {"instance_id": "dacomp-001", "instruction": "Summarize this database"}
    ]))
    make_database(root, "dacomp-001/dacomp-001.sqlite")
    index = batch_data.discover("dacomp-da", root)
    assert index.ids == ()
    assert not any("separate" in path for path in index.inputs(index.ids))


def test_dacomp_rejects_directory_links_even_inside_the_dataset(tmp_path):
    root = tmp_path / "dacomp"
    put(root, "dacomp-da.jsonl", lines([{"instance_id": "dacomp-001", "instruction": "Summarize the data"}]))
    make_database(root, "somewhere/dacomp-001.sqlite")
    try:
        (root / "dacomp-001").symlink_to(root / "somewhere", target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable in this test environment")
    index = batch_data.discover("dacomp-da", root)
    assert not index.ids and not index.inputs(index.ids) and index.total == 1


def test_dabstep_uses_development_split_and_rejects_a_changed_scorer(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product.dabstep_live import SOURCES, _data_files, _prompts
    from environments.benchmarks.harness_product.extended_data import REVISIONS

    root = tmp_path / "dabstep"
    metadata = put(root, "hf.json", json.dumps({"sha": REVISIONS["dabstep"]}).encode())
    dev = put(root, "hf/data/tasks/dev.jsonl", lines([
        {"task_id": i, "question": "Toy question", "guidelines": "A word", "answer": "sample"} for i in ("5", "49")
    ]))
    scorer = "space-d4431c2/dabstep_benchmark/evaluation/scorer.py"
    digest = put(root, scorer, b"raise AssertionError('must not be imported during discovery')")
    monkeypatch.setitem(batch_data._PINS["dabstep"], "hf/data/tasks/dev.jsonl", dev)
    monkeypatch.setitem(batch_data._PINS["dabstep"], "hf.json", metadata)
    monkeypatch.setitem(batch_data._PINS["dabstep"], scorer, digest)
    for name in SOURCES:
        path = "hf/data/context/" + name
        if name.endswith(".json"):
            payload = b'[{"field": "synthetic"}]'
        elif name.endswith(".csv"):
            payload = b"field\nsynthetic\n"
        else:
            payload = b"synthetic documentation"
        expected = put(root, path, payload)
        put(root, path + ".receipt.json", json.dumps({"sha256": expected, "size": len(payload)}).encode())
    index = batch_data.discover("dabstep", root)
    assert index.ids == ("5", "49") and index.total == 2
    assert scorer in index.inputs(("49",)) and index.pins[scorer] == digest
    folder = stage(root, "49", index=index, official=tmp_path / "snapshot" / "official", suite="dabstep")
    assert _prompts(folder)["49"].id == "49"
    uploads, receipts = _data_files(folder)
    assert len(uploads) == len(receipts) == len(SOURCES) and uploads[0][0] == "payments.parquet"
    put(root, scorer, b"changed code")
    rejected = batch_data.discover("dabstep", root)
    assert rejected.ids == () and rejected.total == 2 and rejected.reason and str(tmp_path) not in rejected.reason


def test_agentic_report_needs_csv_metric_and_a_sealed_source_archive(tmp_path, monkeypatch):
    root = tmp_path / "agenticdatabench"
    prefix = "Upstream/testbed/"
    rows = [
        {"id": "food_1", "domain": "food", "question": "Read a table", "data_sources": ["one.csv"],
         "output_file_name": ["output.csv"], "eval_func": ["compare_csv('output.csv', 'gold.csv')"]},
        {"id": "food_2", "domain": "food", "question": "Analyze a table", "data_sources": ["two.csv"],
         "output_file_name": ["output.csv"], "eval_func": ["compare_csv('output.csv', 'gold.csv')"]},
        {"id": "food_3", "domain": "food", "question": "Produce an image", "data_sources": ["one.csv"],
         "output_file_name": ["output.png"], "eval_func": []},
        {"id": "food_4", "domain": "food", "question": "Read this", "data_sources": ["foods/../../outside.csv"],
         "output_file_name": ["output.csv"], "eval_func": ["compare_csv('output.csv', 'gold.csv')"]},
    ]
    for name in ("one.csv", "two.csv"):
        put(root, "hf/datasets/food/" + name, b"value\n1")
    with ZipFile(root / "source.zip", "w") as archive:
        archive.writestr(prefix + "tasks/dev.jsonl", lines(rows))
        archive.writestr(prefix + "da_agent/evaluators/metrics/table.py", "raise AssertionError()")
        for row in rows:
            archive.writestr(prefix + f"gold/{row['id']}/gold.csv", "value\n1")
    trusted = sha256((root / "source.zip").read_bytes()).hexdigest()
    monkeypatch.setitem(batch_data._PINS["agenticdatabench"], "source.zip", trusted)
    index = batch_data.discover("agenticdatabench", root)
    assert index.ids == ("food_1", "food_2") and index.total == 4
    assert set(index.inputs(("food_2",))) == {"source.zip", "hf/datasets/food/two.csv"}
    assert index.pins["source.zip"] == trusted
    with ZipFile(root / "source.zip", "a") as archive:
        archive.writestr("extra.py", "raise AssertionError()")
    assert not batch_data.discover("agenticdatabench", root).ids


def test_spreadsheet_qualifies_ids_by_partition_and_checks_packages(tmp_path, monkeypatch):
    root = tmp_path
    prefix = "spreadsheetbench-v2-verified/"
    raw = BytesIO()
    Workbook().save(raw)
    with ZipFile(root / "verified.zip", "w") as archive:
        for partition in ("Debugging", "Template", "Financial_Model"):
            base = prefix + partition + "/"
            archive.writestr(base + "dataset.json", json.dumps([
                {"id": "01_01", "instruction": "Use a formula.", "spreadsheet_path": "input.xlsx",
                 "golden_response_path": "gold.xlsx"},
            ]))
            archive.writestr(base + "input.xlsx", raw.getvalue())
            if partition != "Financial_Model":
                archive.writestr(base + "gold.xlsx", raw.getvalue())
    trusted = sha256((root / "verified.zip").read_bytes()).hexdigest()
    monkeypatch.setitem(batch_data._PINS["sheet"], "verified.zip", trusted)
    index = batch_data.discover("sheet", root)
    assert index.ids == ("Debugging/01_01", "Template/01_01") and index.total == 3
    assert index.pins == {"verified.zip": trusted}


@pytest.mark.parametrize("lfs", [True, False])
def test_dataagent_only_admits_static_text_snapshots(tmp_path, monkeypatch, lfs):
    from environments.benchmarks.harness_product.native_data import _solve_inputs
    from environments.benchmarks.harness_product.native_data_inputs import inspect_cases
    from tests.harness_runtime.unit.test_postgres_snapshot import snapshot

    suite = "dataagentbench"
    payload = snapshot("1\t0.5\t\\N\n2\t0.8\t\n")
    source = tmp_path / "source.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr("pkg/docs/data/queries.json", json.dumps(
            [{"dataset": k, "queryId": "query1"} for k in ("plain", "extra")]))
        for name, raw in (("plain", payload), ("extra", payload + b"SELECT 1;\n")):
            prefix = f"pkg/query_{name}/"
            archive.writestr(prefix + "db_config.yaml",
                             "db_clients:\n  one:\n    db_type: postgres\n    sql_file: data/sales.sql\n")
            archive.writestr(prefix + "query1/query.json", json.dumps("Read the table"))
            archive.writestr(prefix + "query1/validate.py", "raise AssertionError('no grading before submission')")
            archive.writestr(prefix + "query1/ground_truth.csv", "secret\n")
            if lfs:
                digest = put(tmp_path, f"lfs/query_{name}/data/sales.sql", raw)
                raw = ("version https://git-lfs.github.com/spec/v1\n"
                       f"oid sha256:{digest}\nsize {len(raw)}\n").encode()
            archive.writestr(prefix + "data/sales.sql", raw)
    monkeypatch.setitem(batch_data._PINS[suite], "source.zip", sha256(source.read_bytes()).hexdigest())
    assert batch_data.discover(suite, tmp_path).ids == ("query_plain/query1",)
    case, = (c for c in inspect_cases(suite, tmp_path) if c.ready)
    data, visible = _solve_inputs(tmp_path, case)
    assert data == [("sales.pgdump", payload)]
    assert visible["question"] == "Read the table" and "secret" not in str(visible)
    if lfs:
        put(tmp_path, "lfs/query_plain/data/sales.sql", payload.replace(b"0.5", b"0.2"))
        assert not batch_data.discover(suite, tmp_path).ids
        assert not any(c.ready for c in inspect_cases(suite, tmp_path))


def test_dataagent_chooses_website_queries_and_task_scoped_lfs(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product.native_data_inputs import inspect_cases

    root = tmp_path
    prefix = "Upstream/"
    queries = [
        {"dataset": "alpha", "queryId": "query1"}, {"dataset": "beta", "queryId": "query2"},
        {"dataset": "unsupported", "queryId": "query3"},
    ]
    with ZipFile(root / "source.zip", "w") as archive:
        archive.writestr(prefix + "docs/data/queries.json", json.dumps(queries))
        for row in queries:
            base = "query_" + row["dataset"]
            uid = base + "/" + row["queryId"]
            kind = "postgres" if row["dataset"] == "unsupported" else "sqlite"
            field = "sql_file: setup.sql" if kind == "postgres" else "db_path: sample.db"
            archive.writestr(prefix + base + "/db_config.yaml", "db_clients:\n  item:\n"
                             f"    db_type: {kind}\n    {field}\n")
            if kind == "postgres":
                archive.writestr(prefix + base + "/setup.sql", "CREATE TABLE fixture (value INTEGER);")
            archive.writestr(prefix + uid + "/query.json", json.dumps("Inspect the local data"))
            archive.writestr(prefix + uid + "/validate.py", "raise AssertionError('discovery must not execute this')")
            archive.writestr(prefix + uid + "/ground_truth.csv", "value\n1\n")
            path = root / f"lfs/{base}/sample.db"
            make_database(root, path.relative_to(root))
            digest = sha256(path.read_bytes()).hexdigest()
            archive.writestr(prefix + base + "/sample.db", "version https://git-lfs.github.com/spec/v1\n"
                             f"oid sha256:{digest}\nsize {path.stat().st_size}\n")
    monkeypatch.setitem(batch_data._PINS["dataagentbench"], "source.zip",
                       sha256((root / "source.zip").read_bytes()).hexdigest())
    index = batch_data.discover("dataagentbench", root)
    assert index.ids == ("query_alpha/query1", "query_beta/query2") and index.total == 3
    beta = "lfs/query_beta/sample.db"
    assert set(index.inputs(("query_beta/query2",))) == {"source.zip", beta}
    assert index.pins[beta] == sha256((root / beta).read_bytes()).hexdigest()
    folder = stage(root, "query_beta/query2", index=index, official=tmp_path / "snapshot" / "official",
                   suite="dataagentbench")
    cases = inspect_cases("dataagentbench", folder)
    assert [case.id for case in cases if case.ready] == ["query_beta/query2"]
