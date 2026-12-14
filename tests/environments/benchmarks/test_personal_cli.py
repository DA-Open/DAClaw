"""Offline checks for the united personal CLI and actual dialogue evidence."""
from types import SimpleNamespace

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step

from environments.benchmarks.harness_product import personal_cli, personal_common
from environments.benchmarks.harness_product.session import product_session


@pytest.mark.asyncio
async def test_daily_turn_returns_receipt_and_verification(tmp_path):
    def answer(context):
        assert context.goal == "What is the current test question?"
        return result_step("A response generated inside the isolated harness.")

    runtime = tmp_path.resolve() / "runtime"
    runtime.mkdir()
    async with product_session(runtime, ScriptedModelAdapter([answer])) as (system, api, routes):
        cid = await personal_common.new_conversation(api)
        result = await personal_common.product_turn(system, api, cid, "What is the current test question?", "one")
        assert result["verified"] and result["task"]["usage"]["model_calls"] == 1
        assert result["receipt"]["reply_id"] == result["reply"]["id"]
        assert result["reply"]["text"] == "A response generated inside the isolated harness."
        assert "POST /conversations/{cid}/messages" in routes


@pytest.mark.asyncio
async def test_cli_isolates_results_and_does_not_select_formal_model(tmp_path, monkeypatch):
    data, out = tmp_path / "input", tmp_path / "result"
    data.mkdir()

    async def run(dataset, data_path, out_path, *, action, limit):
        assert (dataset, data_path, out_path, action, limit) == ("pare", data, out, "smoke", 3)
        assert not list(out_path.iterdir())
        return {"status": "offline_smoke_passed", "official_score": None}

    def load(path, package):
        assert path == ".personal_p1" and package.endswith(".harness_product")
        return SimpleNamespace(run=run)

    monkeypatch.setattr(personal_cli, "import_module", load)
    receipt = await personal_cli.execute("pare", "smoke", data, out, limit=3)
    assert receipt["result"]["official_score"] is None
    assert (out / "personal-run.json").is_file()
    with pytest.raises(FileExistsError):
        await personal_cli.execute("pare", "smoke", data, out, limit=3)
    with pytest.raises(ValueError, match="outside"):
        await personal_cli.execute("pare", "smoke", data, data / "ignored", limit=3)


@pytest.mark.asyncio
async def test_formal_factory_forces_low_without_network(monkeypatch):
    recorded = []

    async def close():
        recorded.append("closed")

    def create(cfg):
        recorded.append((cfg.model, cfg.protocol, cfg.reasoning_effort, cfg.max_retries))
        return SimpleNamespace(_client=SimpleNamespace(close=close))

    monkeypatch.setattr(personal_common, "create_adapter", create)
    async with personal_common.formal_model(4) as model:
        assert model.cap == 4 and model.calls == []
    assert recorded == [("gpt-6.2-sol", "openai_responses", "low", 0), "closed"]


@pytest.mark.asyncio
async def test_saved_predictions_go_only_to_the_offline_scorer(tmp_path, monkeypatch):
    data, predictions, out = (tmp_path / name for name in ("input", "saved", "scores"))
    data.mkdir()
    predictions.mkdir()

    def launch(command, *, env, check, timeout):
        assert command[1:4] == ["-s", "-m", "environments.benchmarks.harness_product.personal_m1_score"]
        assert command[4:6] == [str(data), str(predictions)]
        assert "OPENAI_API_KEY" not in env and check and timeout > 0
        (out / "deterministic-scores.json").write_text('{"judged_rows":12,"pending_judge_rows":2}', encoding="utf-8")

    monkeypatch.setenv("OPENAI_API_KEY", "test-secret-never-passed")
    monkeypatch.setattr(personal_cli.subprocess, "run", launch)
    report = await personal_cli.execute("memoryagentbench", "score", data, out, limit=None, predictions=predictions)
    assert report["result"] == {"judged_rows": 12, "pending_judge_rows": 2}
