"""Authorized project workbooks survive Worker resume and versioned SQL replay."""
from hashlib import sha256
from io import BytesIO
import json

import pytest
from openpyxl import Workbook

from harness.contracts import AgentRole, ExecutionContext, RunLane, TaskOutcome, TaskStatus, ToolCall, ToolStatus
from harness.personal.analysis_types import BaselineBody
from harness.personal.recompute import frozen_sources
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.tools.connectors.data import query_readonly

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, published_archive, query_rows
from .test_w6_s4b_memory import result, write


pytestmark = pytest.mark.asyncio
PERIOD = "2032-04"


def _workbook(refund):
    book = Workbook()
    orders = book.active
    orders.title = "订单"
    orders.append(("id", "amount"))
    orders.append(("A", 30))
    orders.append(("B", 37))
    refunds = book.create_sheet("退款")
    refunds.append(("id", "refund"))
    refunds.append(("A", refund))
    refunds.append(("B", 5))
    hidden = book.create_sheet("仅财务隐藏")
    hidden.sheet_state = "veryHidden"
    hidden.append(("秘密列",))
    hidden.append((9999,))
    malformed = book.create_sheet("旧导出")
    malformed.append(("Code", "code"))
    binary = BytesIO()
    book.save(binary)
    return binary.getvalue()


def _analysis(sql, expected):
    def answer(context):
        ref, = query_refs(context)
        value = str(expected)
        assert query_rows(context, ref) == [[PERIOD, value]], tool_texts(context)
        return write("合计 " + annotated(value, outlet("net", ref, "net", 0, PERIOD)))

    return [tool_step(("data.query", {"sql": sql})), answer, lambda context: result(context, "recompute")]


async def _check_published(api, repos, cid, message, expected, digest):
    verifications = await repos.verifications.list_for_task(message["task_id"])
    assert any(check.id == "report_numbers" and check.status == "passed"
               for check in verifications[-1].checks)
    timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
    reply = next(item for item in timeline["items"] if item["id"] == message["reply_id"])
    assert reply["text"] == f"合计 {expected}"
    _, archive = await published_archive(api, message["task_id"])
    query_artifact = await response_json(api.get(f"/artifacts/{archive['queries'][0]['query_ref']}"))
    version_path, = query_artifact["source_versions"]
    assert query_artifact["source_versions"][version_path] == digest
    return archive, version_path


async def _replay(archive, version_path, digest):
    body = BaselineBody.model_validate(archive)
    original, = body.sources
    sources, digests = frozen_sources(body, {"source_versions": {original.path: {"path": version_path, "sha256": digest}}})
    return await query_readonly(sources, [body.queries[0].sql], rows=1, digests=digests)


async def test_original_project_multisheet_resume_and_two_version_replay(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    system.policy.users[ACTOR.scope_id].pop(AgentRole.PROACTIVE)
    first, second = _workbook(11), _workbook(4)
    first_hash, second_hash = (sha256(binary).hexdigest() for binary in (first, second))

    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "工作簿核算"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        upload = await response_json(api.post(f"/foreground/projects/{project}/uploads", content=first,
            params={"filename": "合成核算.xlsx"}, headers={"Idempotency-Key": "first-book"}))
        source_id = upload["source_id"]
        [source] = (await response_json(api.get(f"/projects/{project}/sources")))["items"]
        assert source["id"] == source_id and source["revision"] == upload["revision"]
        assert (await peer.get(f"/projects/{project}/sources")).status_code == 404

        async def ask(key, revision):
            return await response_json(send(api, cid, "按订单和退款两个工作表核对净额", key,
                                            mode="analysis", source_ids=[source_id],
                                            expected_revisions={source_id: revision}))

        v1 = await ask("first-analysis", upload["revision"])
        lease = await system.tasks.claim("p2-before-restart", [RunLane.FOREGROUND])
        assert lease and lease.task_id == v1["task_id"] and lease.lease_epoch == 1
        context = ExecutionContext(lease=lease, actor=ACTOR, agent_role=AgentRole.MAIN, run_lane=RunLane.FOREGROUND)
        connection = {"path": source["path"], "name": "orders"}
        connected = await system.gateway.invoke(context, ToolCall(tool="data.connect", logical_key="connect-v1", args=connection))
        assert connected.status is ToolStatus.SUCCEEDED, connected.error
        action = await repos.actions.get(lease.task_id, "connect-v1")
        details = json.loads((await system.artifacts.read(action.result_ref, ACTOR)).content)["data"]
        assert details["table"] == "orders"
        main, extra, malformed = details["worksheets"]
        assert [row["title"] for row in (main, extra, malformed)] == ["订单", "退款", "旧导出"]
        assert main["table"] == "orders" and "reason" in malformed and "table" not in malformed
        assert "仅财务隐藏" not in str(connected) and "秘密列" not in str(connected)
        sql = (f"SELECT '{PERIOD}' AS period, SUM(o.amount - r.refund)::BIGINT AS net "
               f"FROM orders o JOIN {extra['table']} r USING (id)")

        # A new attempt has no live catalog. Its first data call is a query,
        # so the Gateway must restore the previous successful Action's views.
        await system.tasks.commit(lease, TaskOutcome(status=TaskStatus.QUEUED))
        model._script.extend(_analysis(sql, 51))
        finished = await system.worker().run_once()
        assert finished.task_id == v1["task_id"] and finished.status is TaskStatus.SUCCEEDED, finished.error
        actions = await repos.actions.list_for_task(v1["task_id"])
        assert [row.id for row in actions if row.tool == "data.connect"] == [connected.action_id]
        assert next(row for row in actions if row.tool == "data.query").attempt_id != lease.attempt_id
        archive1, path1 = await _check_published(api, repos, cid, v1, 51, first_hash)

        new = await response_json(api.put(f"/foreground/projects/{project}/sources/{source_id}/versions", content=second,
            headers={"Idempotency-Key": "second-book", "Expected-Revision": str(upload["revision"])}))
        assert new["sha256"] == second_hash and new["revision"] > upload["revision"]
        v2 = await ask("second-analysis", new["revision"])

        def select_refunds(context):
            response = "\n".join(tool_texts(context))
            assert f'"退款" → {extra["table"]}' in response and "仅财务隐藏" not in response
            return _analysis(sql, 58)[0]

        model._script.extend([tool_step(("data.connect", connection)), select_refunds, *_analysis(sql, 58)[1:]])
        finished = await system.worker().run_once()
        assert finished.task_id == v2["task_id"] and finished.status is TaskStatus.SUCCEEDED, finished.error
        archive2, path2 = await _check_published(api, repos, cid, v2, 58, second_hash)
        assert path1 != path2
        table_map = {"sheet:订单": "orders", "sheet:退款": extra["table"]}
        assert archive1["sources"][0]["tables"] == archive2["sources"][0]["tables"] == table_map
        for archive, path, digest, expected in ((archive1, path1, first_hash, 51), (archive2, path2, second_hash, 58)):
            replay = await _replay(archive, path, digest)
            assert replay[0]["rows"] == [[PERIOD, expected]], replay
        with pytest.raises(ValueError, match="source changed"):
            await _replay(archive1, path1, second_hash)
        await _check_published(api, repos, cid, v1, 51, first_hash)
