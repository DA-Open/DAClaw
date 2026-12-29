
import asyncio
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
import json
import re
import sqlite3

import duckdb
import pytest

from harness.contracts import AttemptLease, TaskStatus, ToolStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors.data import DataRegistration

from ..unit.test_data_connector import call, session
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_delivery_feedback import api_client
from .test_r8_data_versions import execute, query, submit, write_analysis
from .test_w5_da1_analysis import make_system, query_rows


def replay_lease(action):
    return AttemptLease(
        scope_id=action.scope_id, task_id=action.task_id, attempt_id=action.attempt_id,
        worker_id="worker", lease_epoch=2, lease_expires_at=utcnow() + timedelta(minutes=1),
    )


@pytest.mark.asyncio
async def test_worker_uses_short_returned_tables_for_two_databases(tmp_path):
    root = sha256(b"shared-root").hexdigest()
    left, right = tmp_path / (root + ".sqlite"), tmp_path / (root + ".duckdb")
    with closing(sqlite3.connect(left)) as db:
        db.executescript("CREATE TABLE a AS SELECT 2 AS n; CREATE TABLE b AS SELECT 3 AS n;")
    with duckdb.connect(str(right)) as db:
        db.execute("CREATE TABLE a AS SELECT 5 AS n; CREATE TABLE b AS SELECT 7 AS n")

    def join(ctx):
        tables = []
        for text in tool_texts(ctx):
            mapping = json.loads(re.search(r"SQL alias\): (.+)", text)[1])
            assert "Table " + mapping["a"] + " (" in text
            tables.extend([mapping["a"], mapping["b"]])
        assert len(set(tables)) == 4 and all(len(t) <= 16 for t in tables), tables
        return query("SELECT " + ", ".join(f"(SELECT n FROM {t}) AS v{i}" for i, t in enumerate(tables)))

    def check(ctx):
        assert query_rows(ctx, query_refs(ctx)[-1]) == [["2", "3", "5", "7"]]
        return write_analysis(ctx)

    model = ScriptedModelAdapter([tool_step(*[("data.connect", {"path": str(p)}) for p in (left, right)]),
                                  join, check, submit])
    system = make_system(tmp_path, InMemoryRepositories(), model)
    async with system.lifespan(), api_client(system) as api:
        task = await execute(api, system, [left, right], "two-databases")
        assert task.status is TaskStatus.SUCCEEDED, task.error


@pytest.mark.asyncio
async def test_concurrent_same_stem_reconnect_and_replay(tmp_path):
    left, _, connector, reader = session(tmp_path, text="n\n9\n", name="sales.csv")
    right = tmp_path / "other" / left.name
    right.parent.mkdir()
    right.write_text("n\n19\n", encoding="utf-8")
    first = call("data.connect", path=str(left))
    second = call("data.connect", path=str(right)).model_copy(update={"action_id": "other"})
    a, b = await asyncio.gather(connector.execute(first), connector.execute(second))
    assert [a.data["table"], b.data["table"]] == ["sales", "sales_2"]
    assert (await connector.execute(second)).data["table"] == "sales_2"
    lease = replay_lease(first)
    saved = connector.registered_sources(lease)
    assert [s.path for s in saved] == [left, right]
    connector.close()
    sql = call("data.query", sql="SELECT sales.n, sales_2.n FROM sales CROSS JOIN sales_2")
    assert await connector.restore(lease, sql, list(saved)) is None
    assert "| 9 | 19 |" in (await reader.execute(sql)).summary
    assert (await reader.execute(call("data.query", sql="SELECT * FROM sale"))).status is ToolStatus.FAILED


@pytest.mark.asyncio
async def test_machine_id_default_preserves_explicit_name_and_historical_mapping(tmp_path):
    stem = "b1297fa1-788c-42c6-bc09-eefaa9c1ecbc"
    path, _, connector, reader = session(tmp_path, text="n\n17\n", name=stem + ".csv")
    first = call("data.connect", path=str(path))
    name = (await connector.execute(first)).data["table"]
    assert len(name) <= 16
    connector.close()
    assert (await connector.execute(first)).data["table"] == name
    connector.close()
    explicit = "monthly_" + "abc42def" * 4
    assert (await connector.execute(call("data.connect", path=str(path), name=explicit))).data["table"] == explicit
    connector.close()
    old = stem.replace("-", "_")
    sql = call("data.query", sql=f"SELECT n FROM {old}")
    assert await connector.restore(replay_lease(first), sql, [DataRegistration(path, old, {old: old})]) is None
    assert "| 17 |" in (await reader.execute(sql)).summary


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_replay_does_not_publish_partial_catalog(tmp_path, monkeypatch, fail):
    first, _, connector, _ = session(tmp_path, text="n\n1\n", name="first.csv")
    other = tmp_path / "second.csv"
    if not fail:
        other.write_text("n\n2\n", encoding="utf8")
    sources = [DataRegistration(p, p.stem, {p.stem: p.stem}) for p in (first, other)]
    request = call("data.query", sql="SELECT * FROM first")
    lease = replay_lease(request)
    original = connector._connect
    observations = []

    async def observe(action, *args, **kwargs):
        if action.args["path"] == str(other):
            observations.append((connector.has_session(lease), connector.registered_sources(lease)))
        return await original(action, *args, **kwargs)

    monkeypatch.setattr(connector, "_connect", observe)
    result = await connector.restore(lease, request, sources)
    assert observations == [(False, ())]
    if fail:
        assert result.status is ToolStatus.FAILED and not connector.has_session(lease)
    else:
        assert connector.registered_sources(lease) == tuple(sources)
