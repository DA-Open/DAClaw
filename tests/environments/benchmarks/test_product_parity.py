"""Contract tests for reusing daily behavior without copying a real account."""
import json

import pytest

from environments.benchmarks.harness_product import product, workbench
from harness.config import BudgetReminderConfig, HarnessConfig
from harness.contracts import FeatureFlags
from harness.evaluation_profile import PORTABLE, PROFILE_ENV, isolated_profile, product_environment, product_profile
from harness.research_evaluation_runner import CARD_IDS


def test_known_cards_have_product_proof_and_every_flag_has_a_portability_decision():
    assert set(CARD_IDS) == workbench.TRACE.keys() == workbench.REQUIRED_ROUTES.keys() == workbench.DETAIL.keys()
    assert all(workbench.REQUIRED_ROUTES.values())
    only_with_authority = {"local_devices", "device_export", "device_revision", "device_fixed_jobs", "table_sync",
                           "workspace_wait", "workspace_pages", "workspace_multi_source", "workspace_evidence",
                           "analysis_method_reuse"}
    assert PORTABLE.isdisjoint(only_with_authority)
    assert PORTABLE | only_with_authority == FeatureFlags.model_fields.keys()
    assert not workbench.product_path("unknown", {})
    assert product.result_status({"hypothesis": "plausible text"}) == "failed"


def test_portable_profile_has_no_account_material(monkeypatch):
    config = HarnessConfig(actor_model_key="fixture-only", dialogue_history_prefetch=False,
                           budget_reminder=BudgetReminderConfig(thresholds=(0.1,)), project_methods=True)
    profile = product_profile(config, FeatureFlags(local_devices=True, main_memory_lookup=True,
                                                   analysis_method_reuse=True))
    raw = product_environment(profile)[PROFILE_ENV]
    assert "fixture-only" not in raw and "local_devices" not in raw
    monkeypatch.setenv(PROFILE_ENV, raw)
    assert isolated_profile().config_options()["budget_reminder"] == config.budget_reminder
    assert not isolated_profile().behavior.dialogue_history_prefetch
    assert isolated_profile().behavior.project_methods
    # Project account history must never be inherited by a fresh evaluation.
    assert "analysis_method_reuse" not in isolated_profile().flags
    for flag in ("device_export", "analysis_method_reuse"):
        monkeypatch.setenv(PROFILE_ENV, json.dumps({"flags": {flag: True}}))
        with pytest.raises(ValueError):
            isolated_profile()


@pytest.mark.asyncio
async def test_ordinary_analysis_profile_and_receipts_are_required(tmp_path, monkeypatch):
    monkeypatch.setenv(PROFILE_ENV, product_environment(FeatureFlags(main_memory_lookup=True))[PROFILE_ENV])
    out = tmp_path / "runs" / "product"
    summary = await workbench.run(tmp_path, out, ["data"])
    assert workbench.verify(out)
    path = out / "data/result.json"
    original = json.loads(path.read_bytes())
    task, = original["tasks"]
    assert task["effective_capability"] == "data_analysis@5"
    assert not any("?" in r or "Bearer " in r for r in original["product_routes"])
    for field in ("route", "tool", "version", "profile"):
        item = json.loads(json.dumps(original))
        if field == "route":
            item["product_routes"].remove("GET /conversations/{cid}/messages")
        elif field == "tool":
            for step in item["tasks"][0]["steps"]:
                if step.get("tool") == "data.query":
                    step["status"] = "failed"
        elif field == "version":
            item["tasks"][0]["effective_capability"] = "data_analysis@4"
        else:
            item["product_profile"]["behavior"]["dialogue_history_prefetch"] = False
        product.write_json(path, item)
        summary["cases"][0]["sha256"] = product.digest(path.read_bytes())
        product.write_json(out / "summary.json", summary)
        assert not workbench.verify(out), field


@pytest.mark.asyncio
async def test_formal_decisions_roundtrip_through_the_product_without_live_billing(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from environments.benchmarks.harness_product import appworld_trial, trial
    from environments.benchmarks.harness_product.probes.appworld_trial import project
    from harness.runtime.models import ScriptedModelAdapter, result_step

    plan = dict(table="liked_songs", fields=["title"], order_by="duration", descending=True, limit=1)

    def decide(context):
        if "First choose one read operation" in context.goal:
            return result_step(json.dumps(plan))
        data = json.loads(context.goal.splitlines()[-1])
        return result_step(data["result"]["records"][0]["title"])

    @asynccontextmanager
    async def engine(url, name, limit, fixture, *, formal_gpt, config, extended_analysis=False):
        assert formal_gpt and not extended_analysis and not fixture and limit == 1
        assert config.model == product.FORMAL_MODEL and config.timeout_sec == 60
        yield product.RecordingModel(ScriptedModelAdapter([decide]), limit, ())

    @asynccontextmanager
    async def world(root, mode, name):
        async def exchange(value=None):
            if value is None:
                return {"instruction": "Which liked song is longest?", "tables": ["liked_songs"],
                        "columns": ["duration", "title"]}
            if isinstance(value, dict):
                rows = [{"duration": 35, "title": "North"}, {"duration": 102, "title": "South"}]
                return {"records": project(rows, value)}
            assert value == "South"
            return {"task": appworld_trial.TASK, "experiment": name, "submitted": True}
        yield exchange

    monkeypatch.setattr(product, "model_for", engine)
    monkeypatch.setattr(appworld_trial, "bridge", world)
    turns = trial.ProductTurns(tmp_path)
    await appworld_trial.solve(tmp_path, tmp_path, turns.ask)
    assert len(turns.trace) == 2 and turns.remaining == 0
    for turn in turns.trace:
        state = json.loads((tmp_path / turn["step"] / "result.json").read_bytes())
        assert state["status"] == "delivered" and product.is_verified(state["tasks"][0])
        assert set(workbench.REQUIRED_ROUTES["memory"]) <= set(state["product_routes"])
