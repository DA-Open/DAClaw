"""Online research uses authenticated HTTP and exports in-memory values for the caller."""
import io
import json
from datetime import timedelta

import pytest
from openpyxl import load_workbook
import pyarrow.parquet as pq

from harness.contracts import utcnow
from harness.runtime.models import ScriptedModelAdapter
from harness.tasks.scheduler import HEARTBEAT_FILE
from ..unit.test_repositories import repos
from .test_dialogue import ACTOR, clients
from .test_w6_s4b_memory import setup


@pytest.mark.asyncio
async def test_research_benchmarks_and_exports(repos, tmp_path, monkeypatch):
    from agent.data_agent import leaderboard

    monkeypatch.setattr(leaderboard, "get_daclaw_home", lambda: tmp_path)
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, peer, _):
        assert (await api.get("/research/leaderboard", headers={"Authorization": ""})).status_code == 401
        board = (await api.get("/research/leaderboard")).json()
        assert board["overview"]["matrix"]["ranking"] and board["raw"]["entries"]
        assert {entry["source"] for entry in board["raw"]["entries"]} == {"seed"}
        assert not (tmp_path / "leaderboard").exists()
        assert (await api.post("/research/sql-examples", json={"count": 101})).status_code == 400
        generated = await api.post("/research/sql-examples", json={"count": 2, "difficulty": "easy"})
        assert generated.status_code == 200
        examples = generated.json()["rows"]
        assert len(examples) == 2
        repeated = await api.post("/research/sql-examples", json={"count": 2, "difficulty": "easy"})
        assert repeated.json()["rows"] == examples
        for example in examples:
            threshold = int(example["sql"].split(">")[-1])
            expected = sum(row["amount"] > threshold for row in example["table"]["rows"])
            assert list(example["answer"][0].values()) == [expected]
        rows = [{"name": "=sample", "count": 2}]
        for fmt in ("jsonl", "csv", "xlsx", "parquet"):
            response = await api.post("/research/export", json={"rows": rows, "format": fmt})
            assert response.status_code == 200
            assert "no-store" in response.headers["Cache-Control"]
            data = response.content
            if fmt == "jsonl":
                assert json.loads(data) == rows[0]
            elif fmt == "csv":
                assert "'=sample,2" in data.decode("utf-8-sig")
            elif fmt == "xlsx":
                book = load_workbook(io.BytesIO(data))
                assert book.active["A2"].value == "=sample" and book.active["A2"].data_type == "s"
            else:
                assert pq.read_table(io.BytesIO(data)).to_pylist() == rows
        assert (await peer.get("/research/export")).status_code == 405


@pytest.mark.asyncio
async def test_feishu_setup_uses_current_actor_and_public_app_id(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    monkeypatch.setenv(system.config.feishu_app_id_env, "cli_test123")
    monkeypatch.setenv(system.config.feishu_app_secret_env, "fixture-private-value")
    async with system.lifespan(), clients(system) as (api, peer, _):
        own = await api.get("/me/feishu")
        assert own.status_code == 200
        assert own.json()["binding_account"] == {"scope": ACTOR.scope_id, "actor": ACTOR.actor_id}
        assert own.json()["bot_app_id"] == "cli_test123" and "fixture-private-value" not in own.text
        assert own.json()["auto_dispatch"] is None and own.json()["app_credentials_available"] is None
        assert own.json()["route_allowed"] is False and own.json()["bound"] is False
        assert (await peer.get("/me/feishu")).json()["binding_account"]["actor"] != ACTOR.actor_id

        system.scheduler._heartbeat()
        monkeypatch.delenv(system.config.feishu_app_id_env)
        monkeypatch.delenv(system.config.feishu_app_secret_env)
        fresh = (await api.get("/me/feishu")).json()
        assert fresh["bot_app_id"] == "cli_test123"
        assert fresh["scheduler_healthy"] is True and fresh["app_credentials_available"] is True
        assert fresh["auto_dispatch"] is False and fresh["auto_dispatch_policy"] is False
        health = (await api.get("/runtime/status")).json()["scheduler"]
        assert set(health) == {"at", "error"}

        system.scheduler._heartbeat(error="TransportError")
        unhealthy = (await api.get("/me/feishu")).json()
        assert unhealthy["scheduler_healthy"] is False and unhealthy["app_credentials_available"] is False
        state = system.config.artifact_root / HEARTBEAT_FILE
        snapshot = json.loads(state.read_text(encoding="utf-8"))
        snapshot["at"] = (utcnow() - timedelta(minutes=3)).isoformat()
        state.write_text(json.dumps(snapshot), encoding="utf-8")
        stale = (await api.get("/me/feishu")).json()
        assert stale["scheduler_healthy"] is stale["auto_dispatch"] is stale["app_credentials_available"] is None
        assert stale["bot_app_id"] is None
