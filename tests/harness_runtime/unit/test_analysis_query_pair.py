import asyncio

import pytest

from harness.contracts import AgentRole, ToolCall
from harness.runtime.analysis_plan import independent_queries
from harness.tools.connectors import data, data_sql
from harness.tools.policy import UserGrant, WhitelistPolicy
from harness.tools.query_pair import QueryPair

from .test_snapshot_grain import _request


def test_locked_queries_keep_their_own_checks_and_macros(tmp_path):
    request = _request(tmp_path)
    source = request["sources"][1]
    request.update(sources=[source], digests={source["path"]: request["digests"][source["path"]]},
                   parallel=True, series_columns=True)
    sql = """SELECT sum(k) AS total, year(dara_try_timestamp('2025-02-03')) AS yr
             FROM seen WHERE dara_label_key(result)='ok'"""
    request["statements"] = [sql, "SELECT missing FROM seen"]
    good, bad = data_sql.execute(request)
    assert good["series_numeric_columns"] == ["total", "yr"]
    assert good["rows"] == [(3, 2025)]
    assert "Binder" in bad["error"]
    request["statements"] = ["SELECT * FROM read_csv('private.csv')", sql]
    bad, good = data_sql.execute(request)
    assert "invalid" in bad and good["rows"] == [(3, 2025)]
    request["digests"][source["path"]] = "0" * 64
    with pytest.raises(ValueError, match="source changed"):
        data_sql.execute(request)


@pytest.mark.parametrize("paired", [False, True])
def test_locked_read_retries_only_exhausted_statement_at_same_memory_cap(tmp_path, monkeypatch, paired):
    request = _request(tmp_path)
    source = request["sources"][1]
    query = "SELECT sum(k) FROM seen"
    peer = "SELECT count(*) FROM seen"
    request.update(sources=[source], digests={source["path"]: request["digests"][source["path"]]},
                   parallel=paired, statements=[query, peer])
    observed = []
    original = data_sql.run_readonly

    def pressure(con, sql, **options):
        workers, cap = con.execute("SELECT current_setting('threads'), current_setting('memory_limit')").fetchone()
        observed.append((sql, workers, cap))
        if sql == query and workers == 2:
            raise data_sql.duckdb.OutOfMemoryException("simulated partition pressure")
        return original(con, sql, **options)

    monkeypatch.setattr(data_sql.os, "process_cpu_count", lambda: 4, raising=False)
    monkeypatch.setattr(data_sql, "run_readonly", pressure)
    left, right = data_sql.execute(request)
    assert left["rows"] == [(4,)] and right["rows"] == [(4,)]
    assert [n for sql, n, _ in observed if sql == query] == [2, 4]
    assert [n for sql, n, _ in observed if sql == peer] == [2]
    assert len({cap for _, _, cap in observed}) == 1


def test_retry_cannot_expand_cpu_or_hide_persistent_oom(tmp_path, monkeypatch):
    request = _request(tmp_path)
    source = request["sources"][1]
    request.update(sources=[source], digests={source["path"]: request["digests"][source["path"]]},
                   statements=["SELECT sum(k) FROM seen"])
    calls = []

    def exhausted(con, sql, **options):
        calls.append(sql)
        raise data_sql.duckdb.OutOfMemoryException("exhausted")

    monkeypatch.setattr(data_sql, "run_readonly", exhausted)
    for cpu, full, expected in [(2, False, 1), (4, True, 1), (4, False, 2)]:
        calls.clear()
        monkeypatch.setattr(data_sql.os, "process_cpu_count", lambda: cpu, raising=False)
        with pytest.raises(data_sql.duckdb.OutOfMemoryException):
            data_sql.execute(request | {"full_csv": full})
        assert len(calls) == expected


def test_spaced_slash_is_a_label_separator_only_in_scalar_expressions():
    with data.open_readonly([]) as con:
        sql = """SELECT category || ' / ' || tag,
                 CASE WHEN category = 'Art' THEN 'Art / Design' ELSE '城市 / 公园' END
                 FROM (VALUES ('Art', 'Studio'), ('城市', '公园')) AS t(category, tag)"""
        assert data.run_readonly(con, sql).rows == [("Art / Studio", "Art / Design"), ("城市 / 公园", "城市 / 公园")]
        for blocked in ["SELECT 'Art / Design'", "SELECT * FROM 'Art / Design'",
                        "SELECT ' / ' || 'suffix'", "SELECT CASE WHEN true THEN 'a/b' END",
                        "SELECT CASE WHEN true THEN 'output / file.csv' END", "SELECT read_csv('Art / Design')"]:
            with pytest.raises(ValueError, match="file"):
                data.run_readonly(con, blocked)


def test_decimal_pattern_is_limited_to_a_numeric_regex_argument():
    with data.open_readonly([]) as con:
        sql = r"""SELECT regexp_extract("价格", '[0-9,]+(?:\.[0-9]+)?') FROM (SELECT 'USD 13.20' AS "价格")"""
        assert data.run_readonly(con, sql).rows == [("13.20",)]
        for literal in [r"SELECT '[0-9]+(?:\.[0-9]+)?'", r"SELECT regexp_extract(x, 'C:\.123')",
                        r"SELECT regexp_extract(x, 'a\.[0-9]')", r"SELECT other(x,'[0-9]+\.[0-9]+')",
                        r"SELECT regexp_extract(x, '[0-9]+\.[0-9]+'), '../a.csv'"]:
            with pytest.raises(ValueError, match="file path"):
                data.run_readonly(con, literal)


def test_complete_fetch_counts_once_and_capped_result_keeps_exact_total(monkeypatch):
    monkeypatch.setattr(data, "MAX_ROWS", 2)
    with data.open_readonly([]) as con:
        more = data.run_readonly(con, "SELECT * FROM range(4)")
        assert more.capped and more.row_count == 4 and len(more.rows) == 2
        monkeypatch.setattr(data, "_count", lambda *args: pytest.fail("unnecessary count query"))
        exact = data.run_readonly(con, "SELECT * FROM range(2)")
        assert not exact.capped and exact.row_count == 2


def test_plan_is_foreground_analysis_only_and_obeys_user_grants():
    policy = WhitelistPolicy(
        roles={"main_tools@1": ["data.query"], "proactive_tools@1": ["data.query"]},
        users={"u": {AgentRole.MAIN: UserGrant(), AgentRole.PROACTIVE: UserGrant()},
               "limited": {AgentRole.MAIN: UserGrant(tools=frozenset({"data.query"}))}},
    )

    def offered(scope, role, capability):
        tools = policy.allowed_tools(scope_id=scope, role=role, capability_ref=capability,
                                     tool_policy_ref=f"{role.value}_tools@1")
        return "data.workflow_plan" in tools

    assert offered("u", AgentRole.MAIN, "data_analysis@4")
    assert not offered("limited", AgentRole.MAIN, "data_analysis@4")
    assert not offered("u", AgentRole.PROACTIVE, "data_analysis@4")
    assert not offered("u", AgentRole.MAIN, "dialogue_text@1")


@pytest.mark.asyncio
async def test_short_circuit_and_different_snapshots_never_merge():
    async def unexpected(request):
        pytest.fail("incompatible requests must run separately")

    req = {"statements": ["SELECT 1"], "digests": {"path": "v1"}}
    for denied in (True, False):
        pair = QueryPair()
        first = asyncio.create_task(pair.submit(req, unexpected))
        await asyncio.sleep(0)
        if denied:
            pair.close()
        else:
            assert await pair.submit(req | {"digests": {"path": "v2"}}, unexpected) is None
        assert await asyncio.wait_for(first, 1) is None


@pytest.mark.asyncio
async def test_incompatible_previews_share_one_process_budget(monkeypatch):
    active = []

    async def single(request, authority=None):
        assert not active and "parallel" not in request
        active.append(request["preview"])
        await asyncio.sleep(0)
        return [active.pop()]

    monkeypatch.setattr(data, "_sql_process", single)
    monkeypatch.setattr(data, "parser_image", lambda: None)
    pair = QueryPair()
    results = await asyncio.gather(*(
        data.query_readonly([], [f"SELECT {n}"], digests={"source": "v1"}, preview=n, query_pair=pair)
        for n in (1, 2)
    ))
    assert results == [[1], [2]]


@pytest.mark.asyncio
async def test_failed_child_releases_both_callers():
    async def fail(request):
        raise TimeoutError("shared deadline")

    pair = QueryPair()
    results = await asyncio.wait_for(asyncio.gather(*(
        pair.submit({"statements": [sql]}, fail) for sql in ("SELECT 1", "SELECT 2")
    ), return_exceptions=True), 1)
    assert all(isinstance(r, TimeoutError) for r in results)


def test_no_speculation_for_duplicates_or_special_operations():
    def query(key, **args):
        return ToolCall(tool="data.query", native_call_id=key, args=args)

    first = query("a", sql="SELECT 1")
    assert independent_queries([], [first, query("b", sql="SELECT 2")])
    assert not independent_queries([], [first, query("b", sql="SELECT   1")])
    assert independent_queries([], [first, query("b", sql="SELECT 2", full_csv=False)])
    assert not independent_queries([], [first, query("b", sql="SELECT 2", full_csv=True)])
    assert not independent_queries([], [first, query("b", sql="SELECT 2", science={})])
