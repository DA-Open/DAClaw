from hashlib import sha256
import json
import sqlite3
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import sql_benchmark_replay as replay


@pytest.fixture
def sqlite_snapshot(tmp_path):
    path = tmp_path / "fixture with spaces.sqlite"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE observations (name TEXT, amount INTEGER)")
        con.execute("INSERT INTO observations VALUES ('an observation', 8)")
    con.close()
    return path


def test_spider_read_only_snapshot_runs_select_and_cte(sqlite_snapshot):
    assert replay._sqlite_csv(
        sqlite_snapshot, "WITH n AS (SELECT amount FROM observations) SELECT sum(amount) AS amount FROM n"
    ) == b"amount\n8\n"


@pytest.mark.parametrize("sql", [
    "ATTACH DATABASE ':memory:' AS other",
    "DROP TABLE observations",
    "PRAGMA table_info(observations)",
    "SELECT load_extension('extension')",
    "SELECT amount FROM observations; SELECT 1",
])
def test_spider_snapshot_refuses_non_query_and_preserves_fixture(sqlite_snapshot, sql):
    before = sqlite_snapshot.read_bytes()
    with pytest.raises(sqlite3.Error):
        replay._sqlite_csv(sqlite_snapshot, sql)
    assert sqlite_snapshot.read_bytes() == before


def test_replay_uses_archived_candidate_bytes_bound_by_receipt(tmp_path):
    (tmp_path / "sample").mkdir()
    candidate = tmp_path / "sample/product-evidence.json"
    evidence = {"verified": True, "answer": "SELECT * FROM observations"}
    candidate.write_text(json.dumps(evidence), encoding="utf-8")
    sample = {
        "task": "local123", "suite": "spider2", "verified": True, "evidence": "product-evidence.json",
        "submission_sha256": sha256(candidate.read_bytes()).hexdigest(),
    }
    (tmp_path / "sample.json").write_text(json.dumps(sample), encoding="utf-8")
    assert replay._archived_answer(tmp_path) == ("local123", evidence["answer"], sample["submission_sha256"])
    candidate.write_bytes(candidate.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="digest"):
        replay._archived_answer(tmp_path)


def test_unpinned_spider_upstream_module_is_never_loaded(tmp_path):
    (tmp_path / "evaluate.py").write_text("raise AssertionError('unexpected execution')", encoding="utf-8")
    with pytest.raises(ValueError, match="pinned upstream revision"):
        replay._official_helpers(tmp_path)


def test_bird_material_inventory_does_not_mistake_public_data_for_scored_run(tmp_path):
    db = tmp_path / "hf/example"
    db.mkdir(parents=True)
    (db / "example_schema.txt").write_text("public schema", encoding="utf-8")
    row = {"selected_database": "example", "category": "Query", "sol_sql": [], "test_cases": [], "follow_up": {}}
    (db.parent / "bird_interact_data.jsonl").write_text(json.dumps(row), encoding="utf-8")
    archive = tmp_path / "dumps.zip"
    with ZipFile(archive, "w") as z:
        z.writestr("livesqlbench-base-lite-dumps/example_table_orders.txt", "fixture")
        z.writestr("livesqlbench-base-lite-dumps/example_template/fixture.sql", "Never execute archive content here")
    result = replay.bird_inventory(tmp_path, archive)
    assert result["tasks"] == result["with_public_schema"] == 1
    assert result["with_dump_layout"] == ["example"]
    assert result["with_solution_sql"] == result["with_executable_test_cases"] == result["simulator_calls"] == 0
    assert result["official_scored"] is False

def test_calendar_rollup_and_deadline_are_both_supported(sqlite_snapshot, monkeypatch):
    # A real-sized complete scan with empty bins, independent of any benchmark answer.
    with sqlite3.connect(sqlite_snapshot) as con:
        con.execute("CREATE TABLE events AS WITH RECURSIVE seq(n) AS "
                    "(VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<100000) SELECT n FROM seq")
    con.close()
    report = """WITH slots(i) AS (VALUES(0),(1),(2),(3),(4),(5),(6),(7),(8),(9),(10),(11))
        SELECT i, count(DISTINCT CASE WHEN n % 2 = 0 THEN n END) AS evens
          FROM slots LEFT JOIN events ON events.n % 10 = slots.i GROUP BY i ORDER BY i"""
    rows = replay._sqlite_csv(sqlite_snapshot, report).splitlines()
    assert len(rows) == 13 and rows[1] == b"0,10000" and rows[-1] == b"11,0"
    times = iter((0., 9.))
    monkeypatch.setattr(replay, "monotonic", lambda: next(times, 9.))
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        replay._sqlite_csv(sqlite_snapshot, report)
