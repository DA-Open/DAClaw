"""A verified D3 reply supplies both available D4 export types."""

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter
from ..unit.test_repositories import repos  # noqa: F401
from .test_dialogue import clients, response_json
from .test_order_refunds import _prepare, _system


pytestmark = pytest.mark.asyncio


async def test_verified_reconciliation_reply_offers_text_and_evidence_csv(repos, tmp_path, monkeypatch):
    monkeypatch.setenv("DARAOS_HARNESS_ORDER_REFUNDS", "1")
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        _, cid, _, __, payload = await _prepare(api, "exports", "positive")
        base = f"/conversations/{cid}"
        await response_json(api.post(base + "/data-workflows/order-refunds",
                                    headers={"Idempotency-Key": "exports"}, json=payload))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        analyzed = await system.worker().run_once()
        assert analyzed.status is TaskStatus.SUCCEEDED, analyzed.error
        messages = (await response_json(api.get(base + "/messages")))["items"]
        answer, = [item for item in messages if item.get("task_id") == analyzed.task_id and item["kind"] == "assistant"]
        export_url = base + f"/messages/{answer['id']}/device-export-sources"
        exports = await response_json(api.get(export_url))
        assert {item["format"] for item in exports["items"]} == {"txt", "csv"}
        assert all(item["sha256"] and item["task_id"] == analyzed.task_id for item in exports["items"])
        assert (await peer.get(export_url)).status_code == 404
        assert not model.calls
