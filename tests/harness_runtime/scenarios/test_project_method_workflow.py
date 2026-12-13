"""Saved C2 methods rebind current inputs through the original D3 workflow."""

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter
from ..unit.test_repositories import repos  # noqa: F401
from .test_dialogue import clients, response_json
from .test_order_refunds import DATA, _prepare, _publish_inputs, _stage_policy, _system

pytestmark = pytest.mark.asyncio


async def test_saved_method_rebind_new_months_and_revoke(repos, tmp_path, monkeypatch):
    monkeypatch.setenv("DARAOS_HARNESS_ORDER_REFUNDS", "1")
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model, project_methods=True)
    async with system.lifespan(), clients(system) as (api, peer, _):
        project, cid, device, binding, payload = await _prepare(api, "method-base", "positive")
        base = f"/conversations/{cid}/data-workflows"
        route = f"/projects/{project}/methods"
        first = await response_json(api.post(base + "/order-refunds", headers={"Idempotency-Key": "method-base"}, json=payload))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        saved = await response_json(api.post(route, headers={"Idempotency-Key": "save-method"}, json={
            "name": "门店口径", "conversation_id": cid, "flow_id": first["id"], "output": "table", "confirm": True,
        }))
        assert saved["spec"]["columns"] == payload["columns"]
        assert (await peer.get(route)).status_code == 404
        months = {"2026-01": "2026-03", "2026-02": "2026-04"}
        new_data = [(role, months[month],
                     content.replace("2026-01", "2026-03").replace("2026-02", "2026-04").replace("200.00", "210.00"))
                    for role, month, content in DATA]
        sources = await _publish_inputs(api, project, new_data)
        fresh = await _stage_policy(api, cid, device, binding, "method-next")
        new = payload | {"months": ["2026-03", "2026-04"], "inputs": sources, "columns": saved["spec"]["columns"],
                         "method_id": saved["id"], "policy_snapshot_id": fresh["snapshot_id"], "output": saved["spec"]["output"]}
        second = await response_json(api.post(base + "/order-refunds", headers={"Idempotency-Key": "method-next"}, json=new))
        assert second["id"] != first["id"] and (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        messages = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        assert any("| 2026-03 | 235.10 | 15.10 | 220.00 |" in item.get("text", "") for item in messages)
        await response_json(api.delete(route + "/" + saved["id"]))
        later = await _stage_policy(api, cid, device, binding, "method-revoked")
        refused = await api.post(base + "/order-refunds", headers={"Idempotency-Key": "method-revoked"},
                                 json=new | {"policy_snapshot_id": later["snapshot_id"]})
        assert refused.status_code == 404 and await system.worker().run_once() is None
        assert not model.calls
