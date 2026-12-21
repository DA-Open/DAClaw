"""Scripted decisions, real project bindings, fresh SQL, verifier and revocation."""
import re

import pytest

from harness.contracts import FeatureFlags, NotFound, TaskStatus, VerificationStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write
from .test_w7_data_transform import upload


@pytest.mark.asyncio
async def test_project_rule_changes_query_and_winner(repos, tmp_path):
    source = tmp_path / "sales.csv"
    source.touch()
    goal = "按本月销售额选出首选产品"
    skip_read = False

    def step(ctx):
        tools = tool_texts(ctx)
        refs = re.findall(r"memory:mem_[0-9a-f]+@\d+", ctx.messages[1]["content"])
        if refs and not skip_read and not tools:
            return tool_step(("memory.read", {"ref": refs[0]}))
        if len(tools) == bool(refs and not skip_read):
            return tool_step(("data.connect", {"name": "sales", "path": str(source)}))
        if not query_refs(ctx):
            where = ""
            if refs and not skip_read and "本次全部" not in ctx.messages[1]["content"]:
                assert "status: succeeded" in tools[0], tools[0]
                where = " WHERE tier='large'" if "限大客户" in tools[0] else " WHERE tier='small'"
            sql = ("SELECT period, product, sum(amount) AS total FROM sales" + where
                   + " GROUP BY period, product ORDER BY total DESC LIMIT 1")
            return tool_step(("data.query", {"sql": sql}))
        ref, = query_refs(ctx)
        if any("wrote artifact" in text for text in tools):
            return result(ctx, "recompute", refs, evidence=["@outputs"] if refs else None)
        (period, name, total), = query_rows(ctx, ref)
        return write(f"{period} 首选 {name}，销售额 {annotated(total, outlet('total', ref, 'total', 0, period))}。")

    model = ScriptedModelAdapter([step], repeat_last=True)
    system = setup(tmp_path, repos, model)
    system.main_memories.features[ACTOR.scope_id] = FeatureFlags(main_memory_lookup=True)
    async with system.lifespan(), clients(system) as (api, peer, _):
        async def bind():
            pid = (await response_json(api.post("/projects", json={"name": "sales"})))["id"]
            row = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(source)}))
            return pid, row["id"]

        header = b"period,product,tier,amount\n"
        await upload(api, source, "v1", header + b"2031-01,A,large,80\n2031-01,B,small,110\n")
        owner, other = await bind(), await bind()

        async def check(key, expected, *, target=owner, prompt=goal, read=False):
            pid, sid = target
            cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
            turn = await response_json(send(api, cid, prompt, key, mode="analysis", source_ids=[sid]))
            start = len(model.calls)
            report = await system.worker().run_once()
            calls = model.calls[start:]
            assert ("memory:mem_" in str(calls[0].messages)) == read
            assert ("memory.read" in {spec.name for spec in calls[0].tool_specs}) == read
            assert "限大客户" not in str(calls[0].messages)
            ref, = query_refs(calls[-1])
            assert query_rows(calls[-1], ref) == [expected]
            task = await repos.tasks.get(ACTOR.scope_id, turn["task_id"])
            if read:
                verdict = (await repos.verifications.list_for_task(task.id))[-1]
                check = next(c for c in verdict.checks if c.id == "analysis_time_evidence")
                if skip_read:
                    assert check.status is VerificationStatus.FAILED
                    assert report.status is TaskStatus.FAILED and task.result_ref is None
                    return task
                assert check.time_intent == "recompute" and check.evidence_refs == [ref]
                assert check.memory_refs == re.findall(r"memory:mem_[0-9a-f]+@\d+", calls[0].messages[1]["content"])
            assert report.status == TaskStatus.SUCCEEDED, (report.error, tool_texts(calls[-1]))
            return task

        await check("blank", ["2031-01", "B", "110"])
        body = dict(kind="fact", text="限大客户", summary="统计范围", project_id=owner[0],
                    project_source_ids=[owner[1]])
        assert (await peer.post("/memories", json=body)).status_code == 404
        assert (await api.post("/memories", json=body | {"project_id": other[0]})).status_code == 404
        record = await response_json(api.post("/memories", json=body))
        skip_read = True
        await check("unread", ["2031-01", "B", "110"], read=True)
        skip_read = False
        first = await check("saved", ["2031-01", "A", "80"], read=True)
        await check("no-memory", ["2031-01", "B", "110"], prompt=goal + "，本次不使用记忆")
        await check("exception", ["2031-01", "B", "110"], prompt=goal + "，本次全部客户", read=True)
        await check("other", ["2031-01", "B", "110"], target=other)
        await upload(api, source, "v2", header + b"2031-02,C,large,95\n2031-02,B,small,120\n"
                     b"2031-02,D,small,80\n2031-02,D,large,85\n")
        await check("updated", ["2031-02", "C", "95"], read=True)
        await response_json(api.patch("/me", json={"use_memory": False}))
        await check("disabled", ["2031-02", "D", "165"])
        await response_json(api.patch("/me", json={"use_memory": True}))
        revised = await response_json(api.post(f"/memories/{record['id']}/revise",
                                                json=dict(text="限小客户", summary="新范围", tags=[])))
        with pytest.raises(NotFound):
            await system.dialogue.check_task(ACTOR, first)
        corrected = await check("corrected", ["2031-02", "B", "120"], read=True)
        await response_json(api.post(f"/memories/{revised['id']}/forget"))
        with pytest.raises(NotFound):
            await system.dialogue.check_task(ACTOR, corrected)
        await check("forgotten", ["2031-02", "D", "165"])
        assert (await api.get("/subscriptions")).json() == []
