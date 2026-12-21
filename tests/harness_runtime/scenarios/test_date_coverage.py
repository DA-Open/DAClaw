import json
import re
import subprocess
import sys

import duckdb
import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source, run_readonly
from harness.tools.connectors.data_preparation import preparation_summary
from harness.tools.local_process import _environment

from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_delivery_feedback import api_client
from .test_r8_data_versions import connect, execute, query, submit, write_analysis
from .test_w5_da1_analysis import make_system, query_rows


@pytest.mark.asyncio
async def test_worker_can_apply_date_hint_without_losing_unresolved_rows(tmp_path):
    path = tmp_path / "repairs.csv"
    path.write_text('intake day,units\n2024/02/29,2\n2024年3月1日,3\n2024-03-02T09:20:30,5\n'
                    '03/04/2024,7\n2-3-04,11\n2023-02-29,13\n,17\n"  ",19\n', encoding="utf-8")

    def use_hint(ctx):
        text, = tool_texts(ctx)
        match = re.search(r'dara_try_timestamp\("intake day"\)', text)
        assert match, text
        assert "parsed=3/8" in text and "missing=2" in text and "unresolved=3" in text
        return query(f"SELECT count(*), count(ts), sum(units) FILTER (WHERE month(ts)=3), "
                     f"sum(units) FILTER (WHERE ts IS NULL) FROM "
                     f"(SELECT {match[0]} AS ts, units FROM repairs)")

    def check(ctx):
        assert query_rows(ctx, query_refs(ctx)[-1]) == [["8", "3", "8", "67"]]
        return write_analysis(ctx)

    model = ScriptedModelAdapter([connect(repairs=path), use_hint, check, submit])
    system = make_system(tmp_path, InMemoryRepositories(), model)
    async with system.lifespan(), api_client(system) as api:
        task = await execute(api, system, [path], "repair-window")
        assert task.status is TaskStatus.SUCCEEDED, task.error


def test_prefix_is_not_a_full_coverage_claim(tmp_path):
    path = tmp_path / "archive.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("""CREATE TABLE events AS SELECT i AS id, CASE
            WHEN i=0 THEN 'December 31, 2019 at 11:59 PM'
            WHEN i=1 THEN '01 Jan 2020, 03:04'
            WHEN i=99999 THEN 'unknown'
            ELSE strftime(timestamp '2020-01-01' + i * interval 1 minute, '%Y-%m-%d %H:%M:%S')
            END AS "logged""at" FROM range(100000) r(i)""")
    meta = register_source(path, "duckdb", "events", [], None, prepare=True)
    summary = preparation_summary(meta["de_review"])
    assert "date prefix" in summary and "count(*)" in summary
    assert "D Mon Y=1" in summary and "Mon D Y=1" in summary
    expr = re.search(r'dara_try_timestamp\("logged""at"\)', summary)
    assert expr, summary
    with open_readonly([ReadonlySource(path, "duckdb", "events", meta["tables"])]) as con:
        assert run_readonly(con, f"SELECT count(*),count({expr[0]}),min({expr[0]})::VARCHAR FROM events").rows == [
            (100000, 99999, "2019-12-31 23:59:00")]


def test_ambiguous_column_never_guesses_a_locale_or_invents_a_year(tmp_path):
    path = tmp_path / "sample.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("""CREATE TABLE audit AS SELECT * FROM (VALUES
            ('04/03/2022', 'M3025', DATE '2022-03-04'),
            ('01-02-2022', 'A2022', NULL),
            ('01-02-03', 'L2024', NULL),
            ('2-3-04 12:34:56.1234', 'Z2024', NULL),
            (NULL, '2024', NULL)) t(received_date, lot, posted)""")
    meta = register_source(path, "duckdb", "sample", [], None, prepare=True)
    summary = preparation_summary(meta["de_review"])
    assert "parsed=0/5" in summary and "missing=1" in summary and "unresolved=4" in summary
    assert summary.count("date prefix") == 1 and 'dara_try_timestamp("received_date")' in summary
    with open_readonly([ReadonlySource(path, "duckdb", "sample", meta["tables"])]) as con:
        assert run_readonly(con, "SELECT count(dara_try_timestamp(received_date)) FROM sample").rows == [(0,)]


def test_slow_query_keeps_stdout_clear_for_the_json_reply(tmp_path):
    probe = """
import json
from harness.tools.connectors.data import open_readonly, run_readonly
with open_readonly([]) as con:
    con.execute("SET progress_bar_time=0")
    rows = run_readonly(con, "SELECT sum(i*i) FROM range(500000) t(i)").rows
print(json.dumps(rows))
"""
    child = subprocess.run([sys.executable, "-B", "-s", "-c", probe], cwd=tmp_path,
                           env=_environment(), capture_output=True, check=True, timeout=30)
    assert json.loads(child.stdout) == [[41666541666750000]]
