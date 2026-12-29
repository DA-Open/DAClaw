"""Real versioned SQL and delivery with controlled model decisions."""

import sqlite3

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import result_step, tool_step

from .test_analysis_output_contracts import analysis_artifact, run_analysis
from .test_analysis_planning import _plan
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact

pytestmark = pytest.mark.asyncio


def submit(ctx):
    return result_step("Attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[-1:])


async def test_repeated_goal_labels_do_not_clear_partial_join_recheck(tmp_path):
    path = tmp_path / "inventory.sqlite"
    con = sqlite3.connect(path)
    try:
        con.executescript("""
            CREATE TABLE orders (id INTEGER, fee INTEGER);
            INSERT INTO orders VALUES (1,11),(2,23),(3,48);
            CREATE TABLE scans (id INTEGER);
            INSERT INTO scans VALUES (1),(1),(2);
        """)
    finally:
        con.close()

    def query(sql):
        return tool_step(("data.query", {"sql": sql}), text="[goals 1,2]")

    def partial(ctx):
        assert "JOIN grain review:" in tool_texts(ctx)[-1] and "| 45 |" in tool_texts(ctx)[-1]
        return query("SELECT id, COUNT(*) AS scans FROM inv_scans GROUP BY id")

    def fix(ctx):
        assert "Partial or unknown SQL scope for [1, 2]" in _plan(ctx)
        assert "Query-linked" not in _plan(ctx)
        return query("SELECT SUM(fee) AS total, COUNT(*) AS orders FROM inv WHERE id IN (SELECT id FROM inv_scans)")

    def write(ctx):
        assert "| 34 | 2 |" in tool_texts(ctx)[-1]
        assert "Query-linked [1, 2]" in _plan(ctx) and "Partial or unknown" not in _plan(ctx)
        return tool_step(analysis_artifact(ctx))

    script = [tool_step(("data.connect", {"path": str(path), "name": "inv"})),
              query("SELECT SUM(o.fee) AS total FROM inv o JOIN inv_scans s ON o.id=s.id"),
              partial, fix, write, submit]
    task, _, _ = await run_analysis(tmp_path, path, script, required=["analysis"], model_calls=6,
                                    goal="Sum fees for scanned orders; count those orders.")
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.tool_calls == 5 and task.usage.model_calls == 6


@pytest.mark.parametrize("repeat", [False, True])
async def test_binding_recovery_and_simple_query_cost(tmp_path, repeat):
    path = tmp_path / "counts.csv"
    path.write_text("site,units\nA,5\nB,7\n", encoding="utf-8")
    bad = tool_step(("data.query", {"sql": "SELECT amount FROM counts"}))

    def retry(ctx):
        assert "data.connect columns" in tool_texts(ctx)[-1]
        return tool_step(("data.query", {"sql": " SELECT amount FROM counts ", "limit": 2}))

    def correct(ctx):
        if repeat:
            assert "Stopped repeated invalid query" in tool_texts(ctx)[-1]
        return tool_step(("data.query", {"sql": "SELECT SUM(units) AS total FROM counts"}))

    def write(ctx):
        assert "SQL inputs:" not in tool_texts(ctx)[-1] and "| 12 |" in tool_texts(ctx)[-1]
        assert ctx.tool_choice is None
        assert len(query_refs(ctx)) == 1
        return tool_step(analysis_artifact(ctx))

    script = [tool_step(("data.connect", {"path": str(path), "name": "counts"}))]
    if repeat:
        script += [bad, retry, tool_step(("data.query", {"sql": "SELECT amount FROM counts"}))]
    script += [correct, write, submit]
    task, _, _ = await run_analysis(tmp_path, path, script, required=["analysis"], model_calls=7,
                                    goal="Count the units.")
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.tool_calls == (5 if repeat else 3)
    assert task.usage.model_calls == (7 if repeat else 4)


async def test_empty_selection_can_be_confirmed_without_changing_requested_filter(tmp_path):
    path = tmp_path / "counts.csv"
    path.write_text("site,units\nA,5\nB,7\n", encoding="utf-8")

    def verify(ctx):
        assert "genuine absence" in _plan(ctx) and "Query-linked" not in _plan(ctx)
        return tool_step(("data.query", {"sql": "SELECT COUNT(*) AS matches FROM counts WHERE site='C'"}),
                         text="[goals 1,2]")

    def write(ctx):
        assert "| 0 |" in tool_texts(ctx)[-1] and "Query-linked [1, 2]" in _plan(ctx)
        ref = query_refs(ctx)[-1]
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown",
            "content": f"## Question\nSite C\n## Answer\nNo records for C. No maximum is available.\n## Evidence\n{ref}"}))

    script = [tool_step(("data.connect", {"path": str(path), "name": "counts"})),
              tool_step(("data.query", {"sql": "SELECT units FROM counts WHERE site='C'"}), text="[goals 1,2]"),
              verify, write, submit]
    task, _, _ = await run_analysis(tmp_path, path, script, required=["analysis"], model_calls=5,
                                    goal="List units at site C; give their maximum.")
    assert task.status is TaskStatus.SUCCEEDED, task.error
    assert task.usage.model_calls == 5 and task.usage.tool_calls == 4
