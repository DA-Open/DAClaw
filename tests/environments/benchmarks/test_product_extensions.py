import asyncio
from pathlib import Path
import sqlite3

import pytest

from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import run_case
from harness.action_planner import Action, Observation, decode_action, pursue
from harness.contracts import Actor
from harness.cross_app import Conflict, Unconfirmed
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source
from harness.tools.sqlite_snapshot import read_tables


def database(root: Path):
    path = root / "seats.sqlite"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE orders(seats INTEGER); INSERT INTO orders VALUES (2),(7);")
    db.close()
    return path


def test_shared_sqlite_product_turn_and_csv(tmp_path):
    from dataclasses import replace
    path = database(tmp_path)
    body = path.read_bytes()
    raw = dict(task_id="seats-direct", files=[path.name], question="For 2030-04, how many confirmed seats are there?")
    case = replace(normalize("dacomp-da", raw, tmp_path), export_csv=True)
    out = tmp_path / "trial"
    result = asyncio.run(run_case(case, out, max_calls=8, retries=0, url=None, model_name="scripted"))
    assert result["status"] == "delivered", (result.get("runner_error"), result.get("runner_http_status"))
    assert result["receipt"]["export"]["rows"] == 1
    assert (out / "output.csv").read_text().splitlines() == ["period,seats", "2030-04,9"]
    assert path.read_bytes() == body


def test_sqlite_multi_table_registration_and_unsafe_or_stale_inputs(tmp_path):
    path = database(tmp_path)
    db = sqlite3.connect(path)
    db.executescript('CREATE TABLE "revenue x" (value REAL); INSERT INTO "revenue x" VALUES (1.5);')
    db.close()
    meta = register_source(path, "sqlite", "ledger", [], None)
    second = meta["tables"]["revenue x"]
    source = ReadonlySource(path, "sqlite", "ledger", meta["tables"])
    with open_readonly([source]) as con:
        assert con.execute(f"select sum(seats*value) from ledger cross join {second}").fetchone() == (13.5,)
    path.with_name(path.name + "-wal").touch()
    with pytest.raises(ValueError, match="checkpoint"):
        read_tables(path)
    path.with_name(path.name + "-wal").unlink()
    db = sqlite3.connect(path)
    db.execute("create view virtual_seats as select * from orders")
    db.close()
    with pytest.raises(ValueError, match="views"):
        read_tables(path)


def test_plan_rechecks_after_conflict_and_only_accepts_confirmed_completion():
    owner = Actor(scope_id="test", actor_id="actor")
    observed = []

    async def choose(history):
        if history:
            assert "State changed" in history[-1].observation.text
        return Action("read" if history else "write", {})

    async def execute(actor, action, key):
        observed.append((action.name, key))
        if action.name == "write":
            raise Conflict
        return Observation("verified", terminal=True)

    steps = asyncio.run(pursue(owner, "task", {"read": "", "write": ""}, choose, execute,
                               lambda actor, action: actor == owner, max_steps=2, timeout=1))
    assert [s.action.name for s in steps] == ["write", "read"]
    assert observed[0][1] != observed[1][1]
    with pytest.raises(ValueError):
        decode_action('{"name":"write","arguments":{},"complete":true}')


def test_uncertain_write_is_never_repeated():
    calls = []

    async def choose(history):
        return Action("write", {})

    async def execute(actor, action, key):
        calls.append(key)
        raise TimeoutError

    with pytest.raises(Unconfirmed):
        asyncio.run(pursue(Actor(scope_id="test", actor_id="actor"), "intent", {"write": ""}, choose,
                           execute, lambda *_: True, max_steps=3, timeout=1))
    assert len(calls) == 1


def test_formal_quota_preserves_denominator_without_reissuing(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from environments.benchmarks.harness_product import __main__ as cli

    monkeypatch.setattr(cli, "revision", lambda: {})
    monkeypatch.setattr(cli, "formal_config", lambda: SimpleNamespace(api_key=lambda: None, reasoning_effort="low"))
    (tmp_path / "records.csv").write_text("value\n42\n")
    rows = [("dacomp-da", dict(task_id=uid, question="Count", files=["records.csv"])) for uid in ("first", "second")]
    monkeypatch.setattr(cli, "workload", lambda *args: (rows, tmp_path.resolve()))
    seen = []

    async def refuse(case, out, **kwargs):
        out.mkdir()
        seen.append(case.id)
        return {"status": "failed", "adapter_calls": 1, "model_inputs": [{"provider_failure": "insufficient_quota"}]}

    monkeypatch.setattr(cli, "run_case", refuse)
    out = tmp_path / "results"
    asyncio.run(cli.run(SimpleNamespace(demo=False, loopback_url=None, model=None, formal_gpt=True,
                                        output=out, max_cases=2, max_calls=4, retries=0)))
    report = json.loads((out / "summary.json").read_bytes())
    assert seen == ["first"]
    assert report["statuses"] == {"failed": 1, "not_run": 1}
    assert (report["adapter_calls"], report["denominator"]) == (1, 2)
