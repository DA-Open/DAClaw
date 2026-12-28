"""Check the evidence from actual Worker turns without a model provider."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as gaia, miulife, personal_common
from environments.benchmarks.harness_product.product import RecordingModel
from harness.action_planner import Observation
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.runtime.models.base import ModelError


def decision(name, **arguments):
    return result_step(json.dumps({"name": name, "arguments": arguments}))


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["gaia2", "miulife"])
async def test_action_receipts_keep_task_bound_capabilities_on_success_and_failure(monkeypatch, tmp_path, suite):
    module = gaia if suite == "gaia2" else miulife
    actions = [decision("wait"), decision("describe", app="fixtures")] if module is gaia else [
        decision("wait", minutes=1), decision("wait", minutes=2)]
    adapter = ScriptedModelAdapter([*actions, ModelError("synthetic adapter failure", retryable=False)])
    model = RecordingModel(adapter, 8, ())
    task_rows = []
    record_task = personal_common.record_task

    @asynccontextmanager
    async def scripted_model(*_):
        yield model

    async def observed_task(api, system, report):
        row = await record_task(api, system, report)
        if len(task_rows) == 1:
            row.update(requested_capability="fixture_capability@7", effective_capability="fixture_capability@6")
        if len(task_rows) == 2:
            row.pop("requested_capability")
            row.pop("effective_capability")
        row["private_context"] = "receipt-canary-must-not-be-copied"
        task_rows.append(row)
        return row

    monkeypatch.setattr(personal_common, "record_task", observed_task)
    out = tmp_path / "run"
    if module is gaia:
        async def spawn(*_, **__):
            return SimpleNamespace(stdin=SimpleNamespace(close=lambda: None), returncode=0)

        async def receive(_):
            return {"goal": "Check the fixture application's current status.", "apps": ["fixtures"]}

        async def send(_, action, **controls):
            assert action.name in {"wait", "describe"}
            return {"observation": "{}", "truncated": False, "messages": [], "read_verified": False,
                    "verified_write": False, "blocked": None, "page": None}

        monkeypatch.setattr(gaia, "formal_model", scripted_model)
        monkeypatch.setattr(gaia, "native_launch", lambda *_: ([], {}))
        monkeypatch.setattr(gaia, "_receive", receive)
        monkeypatch.setattr(gaia, "_send", send)
        monkeypatch.setattr(gaia.asyncio, "create_subprocess_exec", spawn)
        await gaia.solve(tmp_path, out, "fixture", "fixture", None, None, "/python", 8)
        report = json.loads((out / "run.json").read_bytes())
        progress = json.loads((out / "progress.json").read_bytes())
        receipts = report["steps"]
        id_key = "worker_task_id"
        assert receipts == progress
        assert receipts[-1]["action"] == "unverified_decision"
    else:
        out.mkdir()

        def call(op, *args):
            if op == "brief":
                return "Check fixture status.\n# 可用的 app 工具\n  - fixture.status（status）"

        async def execute(actor, action, key):
            assert action.name == "wait"
            return Observation("Timer advanced.")

        simulator = SimpleNamespace(out=out, formal=False, call=call, execute=execute)
        report = await miulife.solve(simulator, tmp_path, 1, 8, agent_only=True, fixture_agent=adapter)
        progress = json.loads((out / "progress.json").read_bytes())
        receipts = report.get("worker_turns")
        id_key = "task_id"
        assert report["receipts"] == [row["id"] for row in task_rows]
        assert receipts is not None and receipts == progress.get("worker_turns")
        assert all(set(row) == {id_key, "requested_capability", "effective_capability", "verified", "calls"}
                   for row in receipts)

    assert report["status"] == "incomplete" and report["model_calls"] == 3
    assert [row[id_key] for row in receipts] == [row["id"] for row in task_rows]
    assert [row["verified"] for row in receipts] == [True, True, False]
    assert [row["calls"] for row in receipts] == [1, 1, 1]
    assert [(row["requested_capability"], row["effective_capability"]) for row in receipts] == [
        (row.get("requested_capability"), row.get("effective_capability")) for row in task_rows]
    assert "receipt-canary-must-not-be-copied" not in json.dumps(report)


def test_failed_checks_only_include_public_failure_codes():
    from environments.benchmarks.harness_product.product import failed_checks

    row = {"verification": [{"checks": [
        {"id": "result_schema", "status": "failed", "reason": "summary", "evidence_refs": ["private"]},
        {"id": "coverage", "status": "passed", "detail": "private"},
    ]}]}
    assert failed_checks(row) == [{"id": "result_schema", "reason": "summary"}]
    assert failed_checks({}) == []
