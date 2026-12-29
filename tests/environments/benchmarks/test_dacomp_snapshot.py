"""Pinned SQLite snapshots must remain faithful through the ordinary project data path."""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3

import pytest

from harness.dialogue_attachments import TABLE_LIMIT, project_snapshot
from harness.runtime.models import ScriptedModelAdapter
from environments.benchmarks.harness_product import dacomp_official as da
from environments.benchmarks.harness_product.dacomp_snapshot import SnapshotCase, convert, upload_snapshot
from environments.benchmarks.harness_product.inputs import Unsupported
from environments.benchmarks.harness_product.session import product_session


def make_case(home, extra=None):
    uid = "dacomp-999"
    path = home / uid / (uid + ".sqlite")
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE "a""b" (id INTEGER, price REAL, label TEXT)')
        db.executemany('INSERT INTO "a""b" VALUES (?,?,?)', [(2**55+3, None, "中文"), (4, 0.1, "NA")])
        db.execute("CREATE TABLE empty(d TIMESTAMP)")
        if extra:
            db.execute(extra)
        db.commit()
    return SnapshotCase(da.SUITE, uid, "Summarize the price.", source=path, size=path.stat().st_size, sha=da.digest(path))


def test_large_sqlite_opt_in_and_hash(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product.dacomp_snapshot import LARGE_SOURCES

    case = make_case(tmp_path)
    with case.source.open("ab") as file:
        file.truncate(TABLE_LIMIT+4096)
    with pytest.raises(Unsupported, match="upload limit"):
        da.prepare(tmp_path, case.id, case.question)
    receipt = dict(url=da.HF + case.id + "/" + case.source.name, size=case.source.stat().st_size,
                   sha256=da.digest(case.source))
    da.save(case.source.with_suffix(".sqlite.receipt.json"), receipt)
    with pytest.raises(Unsupported, match="unknown oversized"):
        da.prepare(tmp_path, case.id, case.question, large_sqlite=True)
    monkeypatch.setitem(LARGE_SOURCES, case.id, (receipt["size"], receipt["sha256"]))
    current = da.prepare(tmp_path, case.id, case.question, large_sqlite=True)
    assert current.fingerprint()[1][0]["sha256"] == receipt["sha256"]
    with case.source.open("r+b") as file:
        file.write(b"changed")
    with pytest.raises(Unsupported, match="source changed"):
        convert(current)


@pytest.mark.parametrize("extra", ['CREATE VIEW other AS SELECT * FROM empty',
                                   'INSERT INTO "a""b" VALUES ("mixed", NULL, NULL)'])
def test_snapshot_rejects_unsupported_data(tmp_path, extra):
    with pytest.raises(Unsupported):
        convert(make_case(tmp_path, extra))


@pytest.mark.asyncio
async def test_exact_upload_only_and_no_persistent_grant(tmp_path):
    case = make_case(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    async with product_session(runtime.resolve(), ScriptedModelAdapter([])) as (_, api, _):
        project = (await api.post("/projects", json={"name": "Test"})).raise_for_status().json()["id"]
        endpoint = f"/foreground/projects/{project}/uploads"

        async def send(data):
            return await api.post(endpoint, params={"filename": "trial.duckdb"}, content=data,
                                  headers={"Idempotency-Key": "snapshot-check"})

        body = b"a" * (TABLE_LIMIT + 1)
        with project_snapshot(project, "trial.duckdb", len(body), sha256(body).hexdigest()):
            assert (await send(b"b" * len(body))).is_error
        assert (await send(body)).is_error
        sources = await upload_snapshot(case, api, project, tmp_path)
        assert len(sources) == 1 and sources[0]["available"]
        metadata = json.loads((tmp_path / "snapshot.json").read_bytes())
        assert metadata["tables"]['a"b']["cells"] == 6
        assert metadata["tables"]["empty"]["rows"] == 0 and metadata["all_values_equal"]
        assert metadata["source"]["sha256"] == case.sha


@pytest.mark.asyncio
async def test_snapshot_bound_to_worker_and_export(tmp_path, monkeypatch):
    from harness.runtime.models import result_step, tool_step
    from environments.benchmarks.harness_product import demo
    from environments.benchmarks.harness_product.dacomp_trajectory import DACompCase
    from environments.benchmarks.harness_product.product import run_case

    case = make_case(tmp_path)

    def ref(ctx):
        return re.findall(r"^query_ref: (art_\w+)", demo.tool_text(ctx), re.M)[-1]

    def draft(ctx):
        content = ("## Question\nPrices?\n## Answer\nSome prices are missing.\n## Evidence\n" + ref(ctx))
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def submit(ctx):
        report = re.findall(r"wrote artifact 'analysis' as (art_\w+)", demo.tool_text(ctx))[-1]
        return result_step("Report ready.", {"analysis": report}, [ref(ctx)])

    monkeypatch.setattr(demo, "analysis_steps", lambda _, path: [
        tool_step(("data.connect", {"path": path, "name": "sales"})),
        tool_step(("data.query", {"sql": "SELECT price FROM sales ORDER BY price"})), draft, submit])
    folder = tmp_path / "product"
    run = await run_case(case, folder, max_calls=6, retries=0, url=None, model_name="script", case_cls=DACompCase)
    assert run["status"] == "delivered", (run.get("runner_error"), run["tasks"][-1]["error"])
    run.update(suite=da.SUITE, case=case.id, snapshot_sha256=da.digest(folder / "snapshot.json"))
    da.save(tmp_path / "run.json", run)
    da.export(case, tmp_path)
    assert "connected_snapshot" not in str(run["trajectory"])
    run["connected_snapshot"]["sha256"] = "0" * 64
    (tmp_path / "run.json").write_text(json.dumps(run))
    with pytest.raises(ValueError, match="unbound database"):
        da.verify_run(case, tmp_path)
