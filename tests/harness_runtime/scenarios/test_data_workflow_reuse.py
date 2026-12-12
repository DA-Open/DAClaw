"""Conversation reuse goes through the real two-stage flow with exact inputs."""
import json

import pytest

from harness.contracts import TaskStatus
from harness.dialogue_context import CONTEXT_MARKER
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from ..fakes import ACTOR
from ..unit.test_repositories import repos  # noqa: F401
from .test_data_analysis_end_to_end import query_refs
from .test_dialogue import clients, send
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import annotated, outlet
from .test_w6_s4b_memory import setup, write, result as analysis_result
from .test_w7_data_transform import pipeline, submit, upload
from .test_v4_data_workflows import project_source


pytestmark = pytest.mark.asyncio


def report_model(context):
    query, = query_refs(context)
    return write("订单合计：" + annotated("38", outlet("seats", query, "seats", 0, "2030-04")))


async def analyze(system, model, api, cid, flow_id, spec, amount="38"):
    model._script.extend([tool_step(("de.run_pipeline", spec)), submit])
    report = await system.worker().run_once()
    assert report.status == TaskStatus.SUCCEEDED, report.error
    await system.dialogue.workflows.advance_ready()
    status = await response_json(api.get(f"/conversations/{cid}/data-workflows/{flow_id}"))
    event = await system.repos.subscriptions.event(ACTOR.scope_id, status["version_event"])
    model._script.extend([
        tool_step(("data.connect", {"path": event.subject_ref, "name": "capacity"})),
        tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
        report_model,
        lambda context: analysis_result(context, "recompute"),
    ])
    report = await system.worker().run_once()
    assert report.task_id == status["analysis_task_id"] and report.status == TaskStatus.SUCCEEDED, report.error
    parent = await system.dialogue.store.run_entry(status["analysis_task_id"])
    timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
    answer = next(row for row in timeline["items"] if row["id"] == parent["id"] + ":assistant")
    assert amount in answer["text"]
    return answer


async def test_dara_reuses_two_inputs_and_reads_previous_numbers_without_recomputing(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, other):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        uploaded = []
        for name, content in [("orders.csv", b"customer_id,amount\n1,20\n2,8\n1,10\n"),
                              ("customers.csv", b"customer_id,tier\n1,retail\n2,trade\n")]:
            file = await response_json(api.post(f"/conversations/{cid}/attachments", params={"filename": name},
                                               headers={"Idempotency-Key": name}, content=content))
            uploaded.append(await system.dialogue.store.lookup("attachments", file["id"]))
        order, customer = uploaded
        spec = pipeline(order["logical"])
        spec["sources"]["customers"] = customer["logical"]
        spec["models"][0].update(
            sql="SELECT o.amount AS seats FROM source('arrivals') o JOIN source('customers') c USING (customer_id)",
            parameters={},
        )
        original = await response_json(api.post(f"/conversations/{cid}/data-workflows", headers={"Idempotency-Key": "full"},
            json={"transform": "关联订单与客户", "analysis": "统计已匹配订单的总金额", "attachment_ids": [row["id"] for row in uploaded]}))
        prior = await analyze(system, model, api, cid, original["id"], spec)
        original_entry = await system.dialogue.store.run_entry(original["id"])
        origin_id = original_entry["id"] + ":user"

        for index in range(3):
            model._script.append(result_step("这是普通聊天。", {}))
            item = await response_json(send(api, cid, "普通间隔消息", str(index)))
            outcome = await system.worker().run_once()
            assert outcome.task_id == item["task_id"] and outcome.status == TaskStatus.SUCCEEDED, outcome.error
        window = await response_json(api.get(f"/conversations/{cid}/messages", params={"limit": 2}))
        assert origin_id not in {item["id"] for item in window["items"]}

        captured = []
        def historical(context):
            captured.append(context)
            return result_step("上轮报告显示 38。", {})
        model._script.append(historical)
        reply = await response_json(send(api, cid, "上轮订单合计是多少？", "read-only"))
        assert "workflow_id" not in reply
        task = await system.tasks.get(ACTOR.scope_id, reply["task_id"])
        assert task.capability_ref.startswith("dialogue_text") and not task.input_refs
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        messages = captured[0].messages
        data, = [message for message in messages if message["content"].startswith(CONTEXT_MARKER)]
        assert data["role"] == "user"
        reference, = json.loads(data["content"][len(CONTEXT_MARKER):])["references"]
        assert reference["type"] == "analysis_result" and reference["target"] == "assistant"
        assert "订单合计" in reference["answer"] and "38" in reference["answer"]
        assert all("订单合计：" not in message["content"] for message in messages if message["role"] == "system")
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        query = next(item for item in timeline["items"] if item["id"] == reply["message_id"])
        assert query["reply_to"] == prior["id"] and "38" in query["quote"]["text"]

        pick = await response_json(send(api, cid, "重新分析之前的一份数据", "possible-histories"))
        assert pick["reuse_candidates"] == [{"message_id": origin_id,
            "inputs": [{"name": row["name"], "revision": row["revision"]} for row in uploaded]}]
        assert "task_id" not in pick
        response = await response_json(send(api, cid, "重新分析一下", "again"))
        repeated = await response_json(send(api, cid, "重新分析一下", "again"))
        assert response == repeated and response["workflow_id"] != original["id"]
        assert (await send(api, cid, "再分析一次", "again")).status_code == 409
        reused_entry = await system.dialogue.store.run_entry(response["task_id"])
        task = await system.tasks.get(ACTOR.scope_id, response["task_id"])
        assert reused_entry["body"]["selected"] == original_entry["body"]["selected"]
        assert set(ref for ref in task.input_refs if ref.startswith("dataset-version:")) == {
            "dataset-version:" + row["event"] for row in uploaded}
        latest = await analyze(system, model, api, cid, response["workflow_id"], spec)
        assert latest["id"] != prior["id"]
        history = await response_json(api.get(f"/conversations/{cid}/messages"))
        reused_user = next(item for item in history["items"] if item["id"] == response["message_id"])
        assert reused_user["reused_from_message_id"] == origin_id and reused_user["text"] == "重新分析一下"
        assert {i["name"] for i in reused_user["inputs"]} == {row["name"] for row in uploaded}

        assert (await response_json(send(api, cid, "重新分析一下", "again"))) == response
        last_workflow = await response_json(api.get(f"/conversations/{cid}/data-workflows/{response['workflow_id']}"))
        assert last_workflow["phase"] == "succeeded"
        newer = await response_json(send(api, cid, "重新分析一下", "newer-pending"))
        assert newer["workflow_id"] != response["workflow_id"]
        latest_read = await response_json(send(api, cid, "上轮使用了多少条记录？", "read-after-reanalysis"))
        assert "workflow_id" not in latest_read
        explicit_read = await response_json(send(api, cid, "上轮使用了多少条记录？", "read-earlier", reply_to=prior["id"]))
        assert "workflow_id" not in explicit_read
        history = await response_json(api.get(f"/conversations/{cid}/messages"))
        latest_quote = next(row for row in history["items"] if row["id"] == latest_read["message_id"])
        old_quote = next(row for row in history["items"] if row["id"] == explicit_read["message_id"])
        assert latest_quote["reply_to"] == latest["id"]
        assert old_quote["reply_to"] == prior["id"]
        await response_json(api.post(f"/tasks/{newer['task_id']}/cancel"))
        await system.dialogue.workflows.advance_ready()
        after_failure = await response_json(send(api, cid, "上轮使用了多少条记录？", "read-after-failure"))
        history = await response_json(api.get(f"/conversations/{cid}/messages"))
        followup = next(row for row in history["items"] if row["id"] == after_failure["message_id"])
        assert followup["reply_to"] == latest["id"]

        endpoint = f"/conversations/{cid}/data-workflows/reuse"
        assert (await peer.post(endpoint, headers={"Idempotency-Key": "foreign"}, json={
            "text": "重新分析一下", "reply_to": origin_id})).status_code == 404
        ordinary = (await response_json(api.post("/conversations", json={"title": "隔离对话"})))["id"]
        assert (await send(api, ordinary, "重新分析一下", "foreign-cid", reply_to=origin_id)).status_code == 409
        await response_json(api.post(f"/conversations/{cid}/clear"))
        assert (await api.post(endpoint, headers={"Idempotency-Key": "cleared"}, json={
            "text": "重新分析一下", "reply_to": origin_id})).status_code == 409
        cleared = await response_json(send(api, cid, "重新分析之前的一份数据", "none-now"))
        assert cleared["reuse_candidates"] == []


async def test_changed_project_source_is_not_silently_substituted(repos, tmp_path):
    path = tmp_path / "changed.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        _, cid, source = await project_source(api, path)
        flow = await response_json(api.post(f"/conversations/{cid}/data-workflows", headers={"Idempotency-Key": "orig"},
            json={"transform": "整理旧表", "analysis": "读出合计", "source_ids": [source]}))
        await response_json(api.post(f"/tasks/{flow['transform_task_id']}/cancel"))
        await system.dialogue.workflows.advance_ready()
        await upload(api, path, "v2", b"seats\n5\n12\n")
        response = await send(api, cid, "重新分析一下", "changed")
        assert response.status_code == 409 and "版本已变化" in response.json()["message"]
        page = await response_json(api.get(f"/conversations/{cid}/messages"))
        assert not any(item.get("reused_from_message_id") for item in page["items"])
