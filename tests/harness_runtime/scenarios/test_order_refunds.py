"""The normal project admission, DE, publication, and DA verify agreed source versions."""

from decimal import Decimal

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus, utcnow
from harness.order_refunds_recipe import GOAL, RECIPE
from harness.runtime.models import ScriptedModelAdapter
from ..fakes import ACTOR
from ..unit.test_repositories import repos  # noqa: F401
from .test_dialogue import clients, response_json
from .test_h3b1_workspace import _paired_conversation
from .test_workspace_pages import UPLOAD, _auth, _payload


pytestmark = pytest.mark.asyncio
POLICY = "## 口径\n净额=订单金额-退款金额\n订单归属=下单日期\n退款归属=退款入账日期\n"
DATA = [
    ("orders", "2026-01", "编号,日期,金额\n007,2026-01-10,200.00\n07,2026-01-29,25.10\n"),
    ("refunds", "2026-01", "编号,日期,金额\n007,2026-01-20,10.00\n007,2026-01-31,5.10\n"),
    ("orders", "2026-02", "编号,日期,金额\n8,2026-02-01,150.10\n"),
    ("refunds", "2026-02", "编号,日期,金额\n007,2026-02-01,10.10\n"),
]


def _system(path, repos_, model, **config_options):
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions", **config_options),
        model, repos=repos_, clock=utcnow,
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(path)]}}},
                     "features": {ACTOR.scope_id: {"local_devices": True, "workspace_pages": True, "device_export": True}}},
    )


async def _stage_policy(api, cid, device, binding, key, policy=POLICY):
    return await response_json(api.post(UPLOAD, headers=_auth(device) | {"Idempotency-Key": key},
                                        json=_payload(cid, binding, policy.encode(), question=GOAL, path="口径.md")))


async def _publish_inputs(api, project, rows):
    sources = []
    for role, month, content in rows:
        name = f"{role}-{month}.csv"
        published = await response_json(api.post(f"/foreground/projects/{project}/uploads",
            params={"filename": name}, headers={"Idempotency-Key": name}, content=content.encode()))
        sources.append({"role": role, "month": month, "source_id": published["source_id"], "revision": published["revision"]})
    return sources


async def _prepare(api, key, case):
    project, cid, device, binding = await _paired_conversation(api)
    policy = POLICY + ("退款归属=原订单月份\n" if case == "conflict" else "")
    staged = await _stage_policy(api, cid, device, binding, key, policy)
    rows = []
    for index, (role, month, content) in enumerate(DATA):
        if case == "duplicate" and index == 0:
            content += "007,2026-01-19,3.00\n"
        if case == "wrong_month" and index == 2:
            content = content.replace("2026-02", "2026-03")
        rows.append((role, month, content))
    sources = await _publish_inputs(api, project, rows)
    columns = {"key": "编号", "date": "日期", "amount": "金额"}
    return project, cid, device, binding, {
        "months": ["2026-01", "2026-02"], "inputs": sources, "columns": {"orders": columns, "refunds": columns},
        "policy_snapshot_id": staged["snapshot_id"], "confirm": True,
    }


async def test_original_workflow_exact_money_and_verified_method(repos, tmp_path, monkeypatch):
    from pyarrow.parquet import read_table
    from harness.personal.transform import TransformService

    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    transform = system.dialogue.transform
    sandbox = transform._sandbox

    async def isolated_plan(request, call):
        # The optional parser service rebuilds the authorized request without
        # access to the Worker gateway or the browser's local state.
        isolated = TransformService(repos, system.artifacts, transform.versions)
        task, arguments = await isolated.authorized_action(call.scope_id, call.task_id, call.attempt_id, call.action_id)
        rebuilt, _, _ = await isolated.plan(task, arguments)
        assert rebuilt == request
        return await sandbox(request, call)

    monkeypatch.setattr(transform, "_sandbox", isolated_plan)
    async with system.lifespan(), clients(system) as (api, peer, _):
        assert "order_refund_reconciliation" not in await response_json(api.get("/dialogue/skills"))
        monkeypatch.setenv("DARAOS_HARNESS_ORDER_REFUNDS", "1")
        assert (await response_json(api.get("/dialogue/skills")))["order_refund_reconciliation"] == 1
        project, cid, _, binding, payload = await _prepare(api, "exact", "positive")
        base = f"/conversations/{cid}/data-workflows"
        headers = {"Idempotency-Key": "exact"}
        url = base + "/order-refunds"
        assert (await peer.post(url, headers=headers, json=payload)).status_code == 404
        assert (await api.post(url, headers=headers, json=payload | {"confirm": 1})).status_code == 400
        request = await response_json(api.post(url, headers=headers, json=payload))
        task_id = request["transform_task_id"]
        assert (await response_json(api.post(url, headers=headers, json=payload)))["transform_task_id"] == task_id
        assert (await api.post(url, headers=headers, json=payload | {"output": "table"})).status_code == 409
        assert (await api.get(base + f"/{task_id}/method")).status_code == 409
        prepared = await system.worker().run_once()
        assert prepared.task_id == task_id and prepared.status is TaskStatus.SUCCEEDED, prepared.error
        assert not model.calls
        await system.dialogue.workflows.advance_ready()
        flow = await response_json(api.get(base + f"/{task_id}"))
        event = await system.repos.subscriptions.event(ACTOR.scope_id, flow["version_event"])
        rows = read_table(event.payload["version_path"]).to_pylist()
        assert [(row["month"], row["gross_amount"], row["refund_amount"], row["net_amount"],
                 row["refund_rows"], row["max_refunds"]) for row in rows] == [
            ("2026-01", Decimal("225.10"), Decimal("15.10"), Decimal("210.00"), 2, 2),
            ("2026-02", Decimal("150.10"), Decimal("10.10"), Decimal("140.00"), 1, 1),
        ]
        method = await response_json(api.get(base + f"/{task_id}/method"))
        assert method["recipe"] == RECIPE and method["columns"] == payload["columns"]
        assert [row["revision"] for row in method["inputs"]] == [row["revision"] for row in payload["inputs"]]
        assert method["policy"]["sources"][0]["relative_path"] == "口径.md"
        assert method["verified_result_ref"] == prepared.result_ref
        raw = await system.dialogue.transform._json(ACTOR.scope_id, ACTOR.actor_id, prepared.result_ref)
        assert raw["order_refunds"]["recipe"] == RECIPE and "pipeline" not in raw and "files" not in raw
        analyzed = await system.worker().run_once()
        verdicts = await repos.verifications.list_for_task(analyzed.task_id)
        assert analyzed.task_id == flow["analysis_task_id"] and analyzed.status is TaskStatus.SUCCEEDED, (
            analyzed.error, [(check.id, check.detail) for verdict in verdicts for check in verdict.checks]
        )
        messages = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        answer, = [item for item in messages if item.get("task_id") == analyzed.task_id and item["kind"] == "assistant"]
        assert all(text in answer["text"] for text in ("净额 210.00", "净额 140.00", "无法确认变化原因"))
        assert not model.calls
        lineage_url = f"/projects/{project}/sources/{flow['source_id']}/lineage"
        lineage = await response_json(api.get(lineage_url))
        assert lineage["version_event"] == event.id and lineage["revision"] == event.seq
        assert lineage["recipe"] == {"id": RECIPE, "columns": payload["columns"], "rule": "refund_posting_month"}
        *nodes, output = lineage["nodes"]
        assert {node["id"] for node in nodes} == set(output["upstream"])
        assert output["output"] and output["kind"] == "fct" and output["row_count"] == 2
        assert "sql" not in output and "pipeline" not in lineage
        assert [{k: node[k] for k in ("source_id", "name", "revision", "role", "month", "sha256")} for node in nodes] == [
            {k: item[k] for k in ("source_id", "name", "revision", "role", "month", "sha256")} for item in method["inputs"]
        ]
        assert [node["version_event"] for node in nodes] == [item["event"] for item in method["inputs"]]
        assert (await peer.get(lineage_url)).status_code == 404

        source = method["inputs"][0]
        replaced = await response_json(api.put(f"/foreground/projects/{project}/sources/{source['source_id']}/versions",
            headers={"Idempotency-Key": "refresh-source", "Expected-Revision": str(source["revision"])},
            content="编号,日期,金额\n007,2026-01-01,4.00\n".encode("utf-8")))
        assert replaced["revision"] > source["revision"]
        assert await response_json(api.get(lineage_url)) == lineage
        await response_json(api.delete(f"/projects/{project}/workspaces/{binding['id']}"))
        assert (await api.get(base + f"/{task_id}/method")).status_code == 404
        denied = await api.get(lineage_url)
        assert denied.status_code == 409, denied.text
        assert "unresolved upstream transformation" in denied.json()["message"] and "nodes" not in denied.json()


@pytest.mark.parametrize("case", ["duplicate", "wrong_month", "missing", "conflict", "stale"])
async def test_unproven_inputs_do_not_produce_a_verified_analysis(repos, tmp_path, monkeypatch, case):
    monkeypatch.setenv("DARAOS_HARNESS_ORDER_REFUNDS", "1")
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        _, cid, _, __, payload = await _prepare(api, case, case)
        base = f"/conversations/{cid}/data-workflows"
        if case == "missing":
            payload["inputs"].pop()
        if case == "stale":
            payload["inputs"][0]["revision"] += 1
        posted = await api.post(base + "/order-refunds", headers={"Idempotency-Key": case}, json=payload)
        if case in {"missing", "conflict", "stale"}:
            assert posted.status_code == (400 if case == "missing" else 409), posted.text
            assert await system.worker().run_once() is None
        else:
            assert posted.status_code == 202, posted.text
            task_id = posted.json()["id"]
            result = await system.worker().run_once()
            assert result.task_id == task_id and result.status is TaskStatus.FAILED
            assert ("订单键重复" if case == "duplicate" else "不属于所确认的月份") in result.error
            await system.dialogue.workflows.advance_ready()
            after = await response_json(api.get(f"{base}/{task_id}"))
            assert after["analysis_task_id"] is None
            assert (await api.get(f"{base}/{task_id}/method")).status_code == 409
        assert not model.calls
