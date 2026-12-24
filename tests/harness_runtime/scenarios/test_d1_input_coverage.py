"""Independent input counts, unchanged SQL and the final user-visible total."""
import csv
from hashlib import sha256
from io import StringIO

import duckdb
import pytest

from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors import data_sql
from harness.tools.connectors.data import _grain_summary, _quality_summary
from harness.tools.connectors.data_preparation import prepare_sources, preparation_summary

from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


VISITS = '''client_id,label,event_date,qty,reading,unit
001,North-B,2024/02/01,3,"1,250.00",kg
001,North B,2024-02-02,7,12.5,kg
002,North B,2024-02-03,11,0,kg
"  ",Blank,03/04/2024,13,3 kg,kg
"  ",Blank,2024年2月4日,17,8%,kg
,Ghost,,19,,kg
003,Other,2024-02-05,23,bad,kg
'''
VERSIONS = 'client_id,version,fee\n001,1,$15\n001,2,$12\n002,1,€4\n"  ",1,$11\n"  ",2,$3\n,1,\n'


@pytest.mark.asyncio
async def test_dialogue_worker_exposes_coverage_and_verifies_corrected_total(tmp_path):
    first = {r["client_id"] for r in csv.DictReader(StringIO(VERSIONS))
             if r["version"] == "1" and r["client_id"].strip()}
    expected = str(sum(int(r["qty"]) for r in csv.DictReader(StringIO(VISITS)) if r["client_id"] in first))
    sql = ("SELECT '2024-02' AS period, sum(v.qty) AS units FROM visits v "
           "JOIN versions r ON v.client_id=r.client_id")

    def inspect(ctx):
        text = "\n".join(tool_texts(ctx))
        assert "finite DOUBLE=2/7, missing=1, unresolved=4" in text
        assert "comma_groups=1, percent=1, letter_suffix=1" in text
        assert "finite DOUBLE=0/6, missing=1, unresolved=5, currency_symbol=5" in text
        assert "leading_zeros" in text and "label_collisions" in text and "parsed=5/7" in text
        predicate = 'isfinite(TRY_CAST("reading" AS DOUBLE))'
        assert predicate in text
        return tool_step(("data.query", {"sql": f"SELECT count(*), count(*) FILTER (WHERE {predicate}) FROM visits"}),
                         ("data.query", {"sql": sql}))

    def correct(ctx):
        text = "\n".join(tool_texts(ctx))
        assert "visits blank matches=2, nonblank matches=3/7" in text
        assert "NULL=1, blank=2" in text
        assert "Many-to-many nonblank keys=1" in text
        assert query_rows(ctx, query_refs(ctx)[-2]) == [["7", "2"]]
        assert query_rows(ctx, query_refs(ctx)[-1]) == [["2024-02", "91"]]
        return tool_step(("data.query", {"sql": sql + " WHERE r.version=1 AND trim(v.client_id)<>''"}))

    def deliver(ctx):
        ref = query_refs(ctx)[-1]
        assert query_rows(ctx, ref) == [["2024-02", expected]]
        return write("合计 " + annotated(expected, outlet("units", ref, "units", 0, "2024-02")) + " 件")

    model, repos = ScriptedModelAdapter(), InMemoryRepositories()
    system = setup(tmp_path, repos, model, enabled=False, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "合成到访"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        ids = {}
        for alias, content in (("visits", VISITS), ("versions", VERSIONS)):
            row = await response_json(api.post(f"/foreground/projects/{pid}/uploads",
                params={"filename": alias + ".csv"}, headers={"Idempotency-Key": alias}, content=content.encode()))
            ids[alias] = row["source_id"]
        paths = {s["id"]: s["path"] for s in (await response_json(api.get(f"/projects/{pid}/sources")))["items"]}
        model._script.extend([tool_step(("data.connect", {"path": paths[key], "name": name}))
                              for name, key in ids.items()] + [inspect, correct, deliver, result])
        sent = await response_json(send(api, cid, "本期到访记录中，客户编号非空且有第一版档案的明细数量合计多少件？"
                                        "同一客户的不同到访均保留。", "visits", mode="analysis", source_ids=list(ids.values())))
        task = await system.worker().run_once()
        assert task.status == "succeeded", task.error
        verdict = (await repos.verifications.list_for_task(task.task_id))[-1]
        assert any(c.id == "report_numbers" and c.status == "passed" for c in verdict.checks)
        replies = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        reply = next(r for r in replies if r["id"] == sent["reply_id"])
        assert f"合计 {expected} 件" in reply["text"] and "合计 91" not in reply["text"]


def test_prefix_does_not_guess_units_identifiers_or_date_order():
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE audit AS SELECT
            CASE WHEN i=0 THEN '2.5' WHEN i=1 THEN '0' WHEN i=2 THEN '1,23' WHEN i=3 THEN 'NaN'
                 WHEN i=4 THEN '  ' WHEN i>255 THEN '42' END AS reading,
            if(i<3, '007', 'B') AS lot, if(i<3, '22', 'X') AS client_id,
            'kg' AS unit, '3 kg' AS mass, NULL::VARCHAR AS missing FROM range(300) t(i)""")
        review = prepare_sources(con, {"audit": "audit"})
        cols = review["tables"][0]["columns"]
        prefix, = [c["numeric_prefix"] for c in cols if "numeric_prefix" in c]
        assert (prefix["rows"], prefix["finite"], prefix["missing"], prefix["unresolved"]) == (256, 2, 252, 2)
        assert not prefix["comma_groups"] and "unit labels" not in preparation_summary(review)
        assert con.execute("SELECT count(*) FROM audit WHERE isfinite(try_cast(reading AS double))").fetchone() == (46,)


def test_parenthesized_amounts_need_an_explicit_sign_decision():
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE ledger AS SELECT * FROM (VALUES
            ('($1,200.50)'), ('(20)'), ('(1,23)'), ('12'), (NULL), ('(ref)')) t(amount)""")
        review = prepare_sources(con, {"ledger": "ledger"})
        hint = review["tables"][0]["columns"][0]["numeric_prefix"]
        assert (hint["parenthesized"], hint["finite"], hint["unresolved"], hint["missing"]) == (2, 1, 4, 1)
        assert "verify sign convention" in preparation_summary(review)
        assert con.execute("SELECT sum(try_cast(amount AS DOUBLE)) FROM ledger").fetchone() == (12,)


def test_mixed_markers_without_plain_numbers_are_not_silently_parsed():
    with duckdb.connect() as con:
        con.execute("CREATE TABLE logs AS SELECT * FROM (VALUES ('2%', '1 kg'), ('1,200','2 kg')) t(x,y)")
        first, second = prepare_sources(con, {"logs": "logs"})["tables"][0]["columns"]
        assert first["numeric_prefix"]["finite"] == 0 and first["numeric_prefix"]["unresolved"] == 2
        assert "numeric_prefix" not in second


def test_consistent_format_beyond_constant_columns_without_reinterpreting_codes():
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE sales AS SELECT 'aa' a, 'bb' b, 'cc' c, 'dd' d,
            if(i%2,'01234','01000') AS postal, if(i%2,'120S','135A') AS model,
            if(i%2,'S01','S02') AS season, if(i%2,'1,500','1,600') AS quantity,
            if(i%2,'5%','10%') AS ratio, if(i%2,'€1.50','$3.20') AS fee FROM range(300) r(i)""")
        review = prepare_sources(con, {"sales": "sales"})
        hints = {s["column"]: s["numeric_prefix"] for s in review["tables"][0]["columns"] if "numeric_prefix" in s}
        assert set(hints) == {"quantity", "ratio", "fee"}
        for field, marker in (("fee", "currency_symbol"), ("quantity", "comma_groups"), ("ratio", "percent")):
            assert hints[field][marker] == hints[field]["unresolved"] == hints[field]["rows"] == 256
        assert con.execute("SELECT count(*), count(try_cast(fee AS double)) FROM sales").fetchone() == (300, 0)


def test_key_matches_count_source_rows_and_preserve_legal_repetition(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    a.write_text('k,v\nA,1\nA,2\nB,3\n"  ",4\n,5\n')
    b.write_text('k,v\nA,1\nB,2\nB,3\n" ",4\n,5\n')
    sources = [{"path": str(p), "primary": p.stem, "kind": "csv"} for p in (a, b)]
    statements = ["select sum(a.v) as units from a left join b using(k)",
                  "select a.k from a join b using(k) where b.v=4"]
    req = {"sources": sources, "digests": {str(p): sha256(p.read_bytes()).hexdigest() for p in (a, b)},
           "statements": statements, "rows": 10, "preview": 10}
    joined, empty = data_sql.execute(req | {"quality_review": True})
    plain, _ = data_sql.execute(req)
    assert joined["rows"] == [(18,)] and joined["csv"] == plain["csv"]
    for r in (joined, empty):
        assert not r["join_coverage"]["many_to_many_nonblank_keys"]
        assert "blank matches=" not in _quality_summary(r)
    for side in joined["join_coverage"]["sides"]:
        assert side["matched_nonblank_rows"] == 3 and side["unmatched_rows"] == 2
        assert side["missing_key_rows"] == 2 and side["repeated_keys"] == 1
    for side in empty["join_coverage"]["sides"]:
        assert side["unmatched_rows"] == side["rows"]


def test_implicit_cast_join_keeps_result_but_does_not_estimate_coverage(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    a.write_text("k,v\n001,1\n002,2\n")
    b.write_text("k,v\n1,1\n2,2\n")
    output, = data_sql.execute({
        "sources": [{"path": str(p), "primary": p.stem, "kind": "csv"} for p in (a, b)],
        "digests": {str(p): sha256(p.read_bytes()).hexdigest() for p in (a, b)},
        "statements": ["SELECT sum(a.v) FROM a JOIN b USING(k)"], "quality_review": True, "preview": 5, "rows": 5})
    assert output["rows"] == [(3,)] and "join_coverage" not in output
    assert "unknown (key_type)" in _grain_summary(output["join_grain"])
