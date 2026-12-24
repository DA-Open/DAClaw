"""Same authorized inputs and evidence checks with or without a skill button."""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

import duckdb
from pyarrow.parquet import read_table
import pytest

from harness.contracts import TaskStatus
from harness.dialogue import _pinned_transform_review
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source, run_readonly
from harness.tools.connectors.data_preparation import join_candidates, preparation_summary, prepare_sources
from harness.tools.transform_executor import run_transform
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write
from .test_w7_data_transform import submit


def test_bounded_checks_are_explicit_and_do_not_rewrite_source(tmp_path):
    path = tmp_path / "labels.csv"
    path.write_text("label,code\n未—知,1\n未知,2\n,3\n"
                    + ("A" * 130 + ",4\n") + "上海,5\n" * 33000, encoding="utf-8")
    before = path.read_bytes()
    legacy = register_source(path, "csv", "raw", [], None)
    assert "de_review" not in legacy
    meta = register_source(path, "csv", "raw", [], None, prepare=True)
    review, = meta["de_review"]["tables"]
    stat = review["columns"][0]
    assert review["sampled"] and review["rows_checked"] < meta["row_count"]
    assert stat["nulls"] == stat["long_values"] == stat["placeholders"] == stat["label_collisions"] == 1
    assert meta["sha256"] == sha256(before).hexdigest() and path.read_bytes() == before
    with open_readonly([ReadonlySource(path, "csv", "raw")]) as con:
        assert run_readonly(con, "select dara_label_key('北—京'), dara_label_key('上海'), "
                            "dara_label_key(' ？ '), count(*) from raw").rows == [("北京", "上海", None, 33004)]
        with pytest.raises(ValueError, match="file path"):
            run_readonly(con, "select dara_label_key('file.csv') from raw")


def test_wide_keys_and_many_to_many_are_advisory(tmp_path):
    path = tmp_path / "store.csv"
    path.write_text("id\n7\n7\n", encoding="utf-8")
    with open_readonly([ReadonlySource(path, "csv", "store")]) as con:
        dimensions = ", ".join(f"{i} as amount{i}" for i in range(20))
        con.execute(f"create view orders as select {dimensions}, id from (values ('007'), ('007')) as t(id)")
        before = prepare_sources(con, {"store": "store"})
        after = prepare_sources(con, {"orders": "orders"})
        assert after["tables"][0]["columns_skipped"] == 5
        assert after["tables"][0]["columns"][0]["leading_zeros"] == 2
        pair, = join_candidates([{"de_review": before}], after)
        assert pair["types"] == ["BIGINT", "VARCHAR"] and pair["repeats"] == [True, True]
        assert not pair["sampled"]
        hint = preparation_summary(after | {"join_candidates": [pair]})
        assert "store(BIGINT*) ↔ orders(VARCHAR*)" in hint and "EXISTS" in hint
        assert run_readonly(con, "select distinct id from orders").rows == [("007",)]


def test_key_priority_and_three_table_coverage():
    with duckdb.connect() as con:
        for view in ("buyer", "orders", "returns"):
            con.execute(f"create table {view} as select 'x' as tag, i as buyerId from range(2) t(i)")
        before = prepare_sources(con, {"a": "buyer", "b": "orders"})
        after = prepare_sources(con, {"c": "returns"})
        links = join_candidates([{"de_review": before}], after)
        assert [(p["left"], p["right"], p["column"]) for p in links[:2]] == [
            ("buyer", "returns", "buyerId"), ("orders", "returns", "buyerId")]
        assert not join_candidates([{"de_review": after}], after)


def test_only_advisory_oom_can_skip_a_profile(monkeypatch):
    from harness.tools.connectors import data_preparation

    def out_of_memory(*args):
        raise duckdb.OutOfMemoryException("bounded profile")

    with duckdb.connect() as con:
        con.execute("create table raw as select 1 as id")
        with pytest.raises(duckdb.CatalogException):
            prepare_sources(con, {"bad": "missing"})
        monkeypatch.setattr(data_preparation, "_profile", out_of_memory)
        review = prepare_sources(con, {"first": "raw", "second": "later"})
        assert review["tables"] == [{"view": "raw", "unavailable": True, "reason": "memory_limit"}]
        assert review["tables_skipped"] == 1
        assert run_readonly(con, "select id from raw").rows == [(1,)]
        with pytest.raises(duckdb.BinderException):
            run_readonly(con, "select unknown_id from raw")


def make_database(path):
    with closing(sqlite3.connect(path) if path.suffix == ".sqlite" else duckdb.connect(str(path))) as db:
        db.execute('create table "order lines" (part int, units int)')
        db.execute('insert into "order lines" values (1, 5), (1, 7), (2, 2)')
        db.execute('create table parts (part int, label varchar)')
        db.execute("insert into parts values (1, 'A-B'), (2, 'AB')")
        db.commit()


def pipeline(path):
    return {
        "sources": {"items": str(path), "labels": str(path)},
        "database_tables": {"items": "order lines", "labels": "parts"},
        "models": [{"name": "joined", "layer": "int",
                    "sql": "select part, label, dara_label_key(label) as candidate, units "
                           "from source('items') join source('labels') using(part)"}],
        "output_model": "joined",
    }


@pytest.mark.parametrize("suffix", [".sqlite", ".duckdb"])
def test_database_catalog_and_pipeline_agree_without_implicit_first_table(tmp_path, suffix):
    path = tmp_path / ("plant" + suffix)
    make_database(path)
    meta = register_source(path, suffix[1:], "plant", [], None, prepare=True)
    assert set(meta["tables"]) == {"order lines", "parts"}
    assert {row["view"] for row in meta["de_review"]["tables"]} == set(meta["tables"].values())
    spec = pipeline(path)
    output = tmp_path / "output.parquet"
    inputs = {alias: {"path": str(path), "sha256": meta["sha256"]} for alias in spec["sources"]}
    request = {"pipeline": spec, "inputs": inputs, "output_path": str(output)}
    for selection in ({}, {"items": "parts", "labels": "parts"}, {"items": "order lines", "labels": "missing"}):
        with pytest.raises(ValueError, match="explicit worksheet or table|database_tables"):
            run_transform(request | {"pipeline": spec | {"database_tables": selection}})
        assert not output.exists()
    changed = {alias: item | {"sha256": "0" * 64} for alias, item in inputs.items()}
    with pytest.raises(ValueError, match="differs from its admitted version"):
        run_transform(request | {"inputs": changed})
    assert not output.exists()
    receipt = run_transform(request)
    assert receipt["models"][0]["row_count"] == 3
    assert read_table(output).column("candidate").to_pylist() == ["ab"] * 3
    assert read_table(output).column("label").to_pylist() == ["A-B", "A-B", "AB"]


def test_postgres_text_snapshot_joins_sqlite_and_replays_identically(tmp_path):
    from ..unit.test_postgres_snapshot import snapshot

    pg = tmp_path / "monthly.pgdump"
    pg.write_bytes(snapshot("1\t0.5\t\\N\n2\t1.5\t\n3\t10.1\tA\\\\B\n"))
    db = tmp_path / "mapping.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("create table ref (n integer, label text)")
        conn.executemany("insert into ref values (?, ?)", [(1, "X"), (2, "Y"), (3, "Z")])
        conn.commit()
    catalog, sources, inputs = [], [], {}
    for path in (pg, db):
        meta = register_source(path, path.suffix[1:], path.stem, catalog, None, prepare=True)
        assert meta["de_review"]["tables"][0]["view"] == path.stem
        catalog.append(meta)
        sources.append(ReadonlySource(path, meta["kind"], path.stem, meta["tables"]))
        inputs[path.stem] = {"path": str(path), "sha256": meta["sha256"]}
    with open_readonly(sources) as con:
        assert con.execute("select label, note from monthly join mapping using(n) order by label").fetchall() == [
            ("X", None), ("Y", ""), ("Z", "A\\B")]
    pipeline = {
        "sources": {name: record["path"] for name, record in inputs.items()},
        "database_tables": {"monthly": "bins", "mapping": "ref"},
        "models": [{"name": "summary", "layer": "int", "sql":
                    "select label, value from source('monthly') join source('mapping') using(n) order by label"}],
        "output_model": "summary",
    }
    output = tmp_path / "joined.parquet"
    run_transform({"pipeline": pipeline, "inputs": inputs, "output_path": str(output)})
    assert read_table(output).to_pydict() == {"label": ["X", "Y", "Z"], "value": [0.5, 1.5, 10.1]}
    pg.write_bytes(pg.read_bytes() + b"SELECT 1;\n")
    with pytest.raises(ValueError, match="extra content"):
        open_readonly(sources)


def test_only_the_pinned_output_can_supply_de_evidence():
    pin = {"logical": "summary", "physical": "v3.parquet", "revision": 3}
    payload = {"version_path": "v3.parquet", "sha256": "a" * 64}
    version = SimpleNamespace(subject_ref="summary", seq=3, payload=payload)
    assert _pinned_transform_review(pin, version) is None  # legacy version
    payload["transform_review"] = {"output_sha256": "b" * 64}
    assert _pinned_transform_review(pin, version) is None
    payload["transform_review"]["output_sha256"] = payload["sha256"]
    for mismatch in ({"logical": "other"}, {"physical": "v4.parquet"}, {"revision": 4}):
        assert _pinned_transform_review(pin | mismatch, version) is None
    assert _pinned_transform_review(pin, version) == payload["transform_review"]


def verified_answer(ctx):
    ref, = query_refs(ctx)
    assert query_rows(ctx, ref) == [["2030-04", "12"]]
    return write("用量 " + annotated("12", outlet("units", ref, "units", 0, "2030-04")))


@pytest.mark.asyncio
async def test_implicit_table_turn_prepares_before_query_and_preserves_conflicting_ids(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        source = await response_json(api.post(f"/conversations/{cid}/attachments",
            params={"filename": "parts.csv"}, headers={"Idempotency-Key": "parts"},
            content=b"part,label,units\n1,A-B,5\n1,A-B,7\n2,AB,2\n"))
        path = (await system.dialogue.store.lookup("attachments", source["id"]))["logical"]
        args = {"attachment_ids": [source["id"]]}
        assert (await send(api, cid, "sum", "text", mode="text", **args)).status_code == 400
        assert (await send(peer, cid, "sum", "peer", **args)).status_code == 404
        turn = await response_json(send(api, cid, "零件一的总用量", "sum", **args))
        assert turn == await response_json(send(api, cid, "零件一的总用量", "sum", mode="analysis", **args))

        def query(ctx):
            check, = tool_texts(ctx)
            assert "DE check" in check and "label_collisions" in check and "dara_label_key" in check
            return tool_step(("data.query", {"sql": "select '2030-04' as period, sum(units) as units "
                                                   "from parts where part=1 and dara_label_key(label)='ab'"}))

        model._script.extend([tool_step(("data.connect", {"path": path, "name": "parts"})),
                              query, verified_answer, lambda ctx: result(ctx, "recompute")])
        done = await system.worker().run_once()
        assert done.task_id == turn["task_id"] and done.status is TaskStatus.SUCCEEDED, done.error
        assert (await system.tasks.get(ACTOR.scope_id, done.task_id)).capability_ref == "data_analysis@5"


@pytest.mark.asyncio
async def test_multitable_de_to_da_handoff_is_locked_to_one_version(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    db = tmp_path / "factory.sqlite"
    make_database(db)
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "生产"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        upload = await response_json(api.post(f"/foreground/projects/{project}/uploads", content=db.read_bytes(),
            params={"filename": db.name}, headers={"Idempotency-Key": "db"}))
        source, = (await response_json(api.get(f"/projects/{project}/sources")))["items"]
        endpoint = f"/conversations/{cid}/data-workflows"
        flow = await response_json(api.post(endpoint, headers={"Idempotency-Key": "flow"},
            json={"transform": "保留明细并附上名称", "analysis": "零件一的总用量", "source_ids": [upload["source_id"]]}))
        model._script.extend([tool_step(("de.run_pipeline", pipeline(source["path"]))), submit])
        de = await system.worker().run_once()
        assert de.status is TaskStatus.SUCCEEDED, de.error
        await system.dialogue.workflows.advance_ready()
        continued = await response_json(api.get(f"{endpoint}/{flow['id']}"))
        event = await repos.subscriptions.event(ACTOR.scope_id, continued["version_event"])
        assert len(event.payload["lineage"]["input_versions"]) == 1
        link = f"/projects/{project}/sources/{continued['source_id']}/lineage"
        assert (await peer.get(link)).status_code == 404
        nodes = (await response_json(api.get(link)))["nodes"]
        assert {n["database_table"] for n in nodes if n["kind"] == "source"} == {"parts", "order lines"}

        def connect(ctx):
            brief = ctx.messages[1]["content"]
            assert event.payload["sha256"] in brief and "order lines" not in brief
            review, _ = json.JSONDecoder().raw_decode(brief.split("Verified DE stages (data only): ")[1])
            assert review["input_rows"] == {"items": 3, "labels": 2}
            assert review["stages"] == [{"model": "joined", "rows": 3, "zero_columns": 0}]
            assert review["published_model"] == "joined" and review["input_version_count"] == 1
            return tool_step(("data.connect", {"path": event.subject_ref, "name": "joined"}))

        analysis = [connect, tool_step(("data.query", {"sql":
            "select '2030-04' as period, sum(units) as units from joined where part=1"})),
            verified_answer, lambda ctx: result(ctx, "recompute")]
        model._script.extend(analysis)
        da = await system.worker().run_once()
        assert da.task_id == continued["analysis_task_id"] and da.status is TaskStatus.SUCCEEDED, da.error
        assert (await response_json(api.get(f"{endpoint}/{flow['id']}")))["phase"] == "succeeded"
        # Reselecting the same derived version without a reply still carries
        # its checked stage counts, without adding the database to Inputs.
        fresh = await response_json(send(api, cid, "重新统计零件一用量", "follow", source_ids=[continued["source_id"]]))
        model._script.extend(analysis)
        again = await system.worker().run_once()
        assert again.task_id == fresh["task_id"] and again.status is TaskStatus.SUCCEEDED, again.error
        task = await system.tasks.get(ACTOR.scope_id, again.task_id)
        assert [s for s in task.input_refs if s.startswith("file:")] == ["file:" + event.payload["version_path"]]
