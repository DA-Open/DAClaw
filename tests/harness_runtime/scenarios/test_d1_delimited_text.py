"""Read exact delimited fields on request and keep the selection across SQL replay."""
import csv
from decimal import Decimal
from hashlib import sha256
from io import StringIO

import pytest

from harness.contracts import ToolStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.runtime.models.base import tool_schema
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors.data import (
    DataRegistration, ReadonlySource, open_readonly, query_readonly, register_source, run_readonly,
)

from ..unit.test_data_connector import call, session
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_short_source_names import replay_lease
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


VALUES = """ref,amount
001,0.299999999999999999
002,0.300000000000000000
003,0.300000000000000001
004,0.3
"""
TARGET = "0.300000000000000000"
PREDICATE = f"CAST(amount AS DECIMAL(38,18)) = CAST('{TARGET}' AS DECIMAL(38,18))"


@pytest.mark.parametrize("kind,delimiter", [("csv", ","), ("tsv", "\t")])
@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030"])
def test_text_retains_quoted_and_control_fields(tmp_path, kind, delimiter, encoding):
    path = tmp_path / f"ledger.{kind}"
    note = '上,\t"下"\r\n层' + ("\x01\x00" if encoding == "utf-8-sig" else "")
    with path.open("w", newline="", encoding=encoding) as stream:
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(["编号", "金额", "详情", "备注"])
        writer.writerow(["001", "-1.2300", note, ""])
        writer.writerow(["002", " 1.000 ", "#value", "NULL"])
    digest = sha256(path.read_bytes()).hexdigest()
    meta = register_source(path, kind + "_text", "ledger", [], None)
    assert meta["kind"] == kind and meta["sha256"] == digest
    assert (meta.get("inferred_encoding") == "GB18030") == (encoding == "gb18030")
    with open_readonly([ReadonlySource(path, kind, "ledger", meta["tables"])], digests={str(path): digest}) as con:
        assert run_readonly(con, "SELECT * FROM ledger ORDER BY 1").rows == [
            ("001", "-1.2300", note, None), ("002", " 1.000 ", "#value", "NULL")]
    assert sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.asyncio
async def test_text_is_opt_in_pinned_and_version_locked(tmp_path):
    path, _, connect, reader = session(tmp_path, text=VALUES)
    raw = tmp_path / "other" / path.name
    raw.parent.mkdir()
    raw.write_bytes(path.read_bytes())
    default = call("data.connect", path=str(path))
    text = call("data.connect", path=str(raw), delimited_text=True)
    inferred, exact = await connect.execute(default), await connect.execute(text)
    assert "amount DOUBLE" in inferred.summary and "delimited_text" not in inferred.data
    assert exact.data["delimited_text"] is True and exact.data["table"] == "sales_2"
    for action in (text, call("data.connect", path=str(raw))):
        reused = await connect.execute(action)
        assert "delimited_text=true" in reused.summary and reused.data["table"] == "sales_2"
    for target, value in ((path, True), (raw, False)):
        rejected = await connect.execute(call("data.connect", path=str(target), delimited_text=value))
        assert rejected.status is ToolStatus.FAILED and "already connected" in rejected.error.message
    lease = replay_lease(text)
    saved = connect.registered_sources(lease)
    assert len(saved) == 2
    query = call("data.query", sql=f"SELECT (SELECT typeof(amount) FROM sales LIMIT 1), "
                 f"typeof(amount), count_if({PREDICATE}) FROM sales_2 GROUP BY 2")
    assert "| DOUBLE | VARCHAR | 2 |" in (await reader.execute(query)).summary
    connect.close()
    assert await connect.restore(lease, query, list(saved)) is None
    assert "| DOUBLE | VARCHAR | 2 |" in (await reader.execute(query)).summary
    source = ReadonlySource(raw, "csv", saved[1].table, saved[1].tables)
    sql = f"SELECT ref, {PREDICATE} AS hit FROM sales_2 ORDER BY ref"
    locked = {str(raw): exact.data["sha256"]}
    result, = await query_readonly([source], [sql], rows=10, digests=locked)
    assert result["rows"] == [[r["ref"], Decimal(r["amount"]) == Decimal(TARGET)]
                               for r in csv.DictReader(StringIO(VALUES))]
    raw.write_text(VALUES.replace("0.3", "0.4"))
    with pytest.raises(ValueError, match="source changed"):
        await query_readonly([source], [sql], rows=10, digests=locked)


@pytest.mark.asyncio
async def test_invalid_mode_and_failed_recovery_do_not_create_an_inferred_view(tmp_path):
    path, _, connect, reader = session(tmp_path, text=VALUES)
    wrong = tmp_path / "unsupported.xlsx"
    wrong.write_bytes(b"not a workbook")
    for target, value in ((path, "true"), (path, 1), (path, None), (wrong, True)):
        out = await connect.execute(call("data.connect", path=str(target), delimited_text=value))
        assert out.status is ToolStatus.FAILED and "delimited_text" in out.error.message
    malformed = tmp_path / "broken.csv"
    malformed.write_bytes(b"id,amount\n1,3.10\n2,4.10\n3,5.10,6.10\n")
    failure = await connect.execute(call("data.connect", path=str(malformed), delimited_text=True))
    assert failure.status is ToolStatus.FAILED, failure.summary
    query = call("data.query", sql="SELECT * FROM sales")
    lease = replay_lease(query)
    for invalid in ([DataRegistration(path, "sales", {})],
                    [DataRegistration(path, "sales", {"delimited_text:": "other"})],
                    [DataRegistration(path, "sales"), DataRegistration(path, "sales", {"delimited_text:": "sales"})]):
        failed = await connect.restore(lease, query, invalid)
        assert failed.status is ToolStatus.FAILED and not connect.has_session(lease)
        assert (await reader.execute(query)).status is ToolStatus.FAILED


@pytest.mark.asyncio
async def test_text_mode_worker_verifies_exact_threshold(tmp_path):
    expected = str(sum(Decimal(r["amount"]) == Decimal(TARGET) for r in csv.DictReader(StringIO(VALUES))))
    model, repos = ScriptedModelAdapter(), InMemoryRepositories()
    system = setup(tmp_path, repos, model, enabled=False, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "核账"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        row = await response_json(api.post(f"/foreground/projects/{pid}/uploads",
            params={"filename": "sales.csv"}, headers={"Idempotency-Key": "sales"}, content=VALUES.encode()))
        path = (await response_json(api.get(f"/projects/{pid}/sources")))["items"][0]["path"]

        def start(ctx):
            schema = tool_schema(next(spec for spec in ctx.tool_specs if spec.name == "data.connect"))
            assert schema["properties"]["delimited_text"]["type"] == "boolean"
            return tool_step(("data.connect", {"path": path, "name": "sales", "delimited_text": True}))

        def query(ctx):
            text = tool_texts(ctx)[-1]
            assert "delimited_text=true" in text and "amount VARCHAR" in text
            return tool_step(("data.query", {"sql": f"SELECT '2035-05' AS period, count_if({PREDICATE}) AS n FROM sales"}))

        def deliver(ctx):
            ref = query_refs(ctx)[-1]
            assert query_rows(ctx, ref) == [["2035-05", expected]]
            return write("符合 " + annotated(expected, outlet("hits", ref, "n", 0, "2035-05")) + " 条")

        model._script.extend([start, query, deliver, result])
        sent = await response_json(send(api, cid, f"2035 年 5 月共有多少条金额按 DECIMAL(38,18) 严格等于 {TARGET}？",
                                        "ledger", mode="analysis", source_ids=[row["source_id"]]))
        task = await system.worker().run_once()
        assert task.status == "succeeded", task.error
        verdict = (await repos.verifications.list_for_task(task.task_id))[-1]
        assert any(c.id == "report_numbers" and c.status == "passed" for c in verdict.checks)
        replies = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        assert f"符合 {expected} 条" in next(r for r in replies if r["id"] == sent["reply_id"])["text"]
