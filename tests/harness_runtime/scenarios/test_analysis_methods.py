"""Controlled first-query decisions, using real project versions, Worker, DuckDB and verifier."""
from datetime import timedelta
import json
import re

import pytest

from harness.contracts import ActionStatus, FeatureFlags, TaskStatus
from harness.evaluation_profile import PROFILE_ENV, product_profile
from harness.personal.analysis_methods import MAX_HINT, METHOD_KEY, aggregate
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.runtime.models.base import ModelError, estimate_tokens

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write
from .test_w7_data_transform import upload

GOAL = "按月份汇总当前仪表读数总和"
MARK = "同项目已核验方法"


def decide(ctx):
    """Naive aggregate first, unless a cast was advised or a binding error was observed."""
    texts = tool_texts(ctx)
    if not texts:
        path = next(line.split("file:", 1)[1].strip() for line in ctx.messages[1]["content"].splitlines()
                    if "file:" in line)
        return tool_step(("data.connect", {"path": path, "name": "meters"}))
    if refs := query_refs(ctx):
        if any("wrote artifact" in text for text in texts):
            return result(ctx, "recompute")
        (period, total), = query_rows(ctx, refs[-1])
        return write(f"{period} 的读数合计 {annotated(total, outlet('total', refs[-1], 'total', 0, period))}。")
    if len(texts) > 2:
        pytest.fail(str(texts))
    field = "reading"
    limit = 20
    if hint := re.search(r"limit=(\d+).*CAST\(#(\d+) AS (\w+)\)", texts[0]):
        field = f"CAST({['month', 'reading'][int(hint[2]) - 1]} AS {hint[3]})"
        limit = int(hint[1])
    elif "Binder Error" in texts[-1]:
        field, limit = "CAST(reading AS BIGINT)", 5
    sql = f"SELECT month AS period, SUM({field}) AS total FROM meters GROUP BY month"
    return tool_step(("data.query", {"sql": sql, "limit": limit}))


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_first_query_reuse(repos, tmp_path, enabled, monkeypatch):
    model = ScriptedModelAdapter([decide], repeat_last=True)
    system = setup(tmp_path, repos, model)
    flags = FeatureFlags(main_memory_lookup=True, analysis_method_reuse=enabled)
    system.main_memories.features[ACTOR.scope_id] = flags
    assert "analysis_method_reuse" not in product_profile(system.config, flags).flags
    path = tmp_path / "meters.csv"
    path.touch()
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "合成仪表"})))["id"]
        await upload(api, path, "a", b"month,reading\n2031-01,00315\n2031-01,00504\n")
        source = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(path)}))

        async def run(key):
            cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
            turn = await response_json(send(api, cid, GOAL, key, mode="analysis", source_ids=[source["id"]]))
            start = len(model.calls)
            report = await system.worker().run_once()
            calls = model.calls[start:]
            assert report.status == TaskStatus.SUCCEEDED, (report.error, tool_texts(calls[-1]))
            task = await repos.tasks.get(ACTOR.scope_id, turn["task_id"])
            actions = await repos.actions.list_for_task(task.id)
            return task, actions, calls

        a, _, first = await run("a")
        assert MARK not in str(first[-1].messages)
        assert query_rows(first[-1], query_refs(first[-1])[0]) == [["2031-01", "819"]]
        await upload(api, path, "b", b"month,reading\n2031-02,00017\n2031-02,00025\n")
        b, actions, second = await run("b")
        assert query_rows(second[-1], query_refs(second[-1])[0]) == [["2031-02", "42"]]
        connection = next(action for action in actions if action.tool == "data.connect")
        saved = json.loads((await system.artifacts.read(connection.result_ref, ACTOR)).content)
        text = tool_texts(second[1])[0]
        assert (MARK in text) == enabled, text
        assert (METHOD_KEY in saved["data"]) == enabled
        assert second[0].messages == second[1].messages[:len(second[0].messages)]
        queries = [q for q in actions if q.tool == "data.query"]
        assert [q.status for q in queries] == ([ActionStatus.SUCCEEDED] if enabled else
                                                [ActionStatus.FAILED, ActionStatus.SUCCEEDED])
        assert set(query_refs(first[-1])).isdisjoint(query_refs(second[-1]))
        assert len(second) == (4 if enabled else 5)
        if enabled:
            assert MARK not in saved["summary"]
            hint = next(line for line in text.splitlines() if line.startswith(MARK))
            assert "类型绑定错误" in hint and len(hint) <= MAX_HINT, tool_texts(first[2])[-1]
            print(f"hint_chars={len(hint)} {hint}")
            params = json.loads((await system.artifacts.read(queries[0].args_ref, ACTOR)).content)
            assert params["limit"] == 5 and "CAST(reading AS BIGINT)" in params["sql"]
            assert all(value not in hint for value in ("819", "2031-01", "meters", "reading", a.id, ACTOR.actor_id))
            assert all(tool_texts(ctx)[0] == text for ctx in second[1:])

            async def displaced(*args, **kwargs):
                return []

            with monkeypatch.context() as patch:
                patch.setattr(repos.memories, "current", displaced)
                assert await system.gateway.checkpoint_read_allowed(b, connection)
                _, replayed = await system.gateway._recorded_read(b, connection)
                assert replayed.summary == hint + "\n" + saved["summary"]
                patch.setattr(system.policy, "disabled_tools", {"memory.read"})
                assert not await system.gateway.checkpoint_read_allowed(b, connection)
            memories = await repos.memories.list(ACTOR.scope_id, now=system.clock(), source_ref=f"task:{a.id}")
            assert memories[0].id not in str(second[-1].messages)
            await system.memory.forget(ACTOR.scope_id, ACTOR.actor_id, memories[0].id)
            assert not await system.gateway.checkpoint_read_allowed(b, connection)
        print(f"reuse={enabled} calls={len(second)} queries={len(queries)} estimate="
              f"{sum(estimate_tokens(c.messages, c.tool_specs) for c in second)} B=42")


@pytest.mark.asyncio
async def test_method_access_boundaries(repos, tmp_path, monkeypatch):
    def script(ctx):
        texts = tool_texts(ctx)
        if texts and (phase == "probe" or phase == "fail" and query_refs(ctx)):
            raise ModelError("stop controlled probe")
        return decide(ctx)

    model = ScriptedModelAdapter([script], repeat_last=True)
    system = setup(tmp_path, repos, model)
    system.main_memories.features[ACTOR.scope_id] = FeatureFlags(main_memory_lookup=True, analysis_method_reuse=True)
    path = tmp_path / "readings.csv"
    path.touch()
    async with system.lifespan(), clients(system) as (api, peer, _):
        async def bind(client):
            pid = (await response_json(client.post("/projects", json={"name": "test"})))["id"]
            cid = (await response_json(client.post("/conversations", json={"project_id": pid})))["id"]
            src = await response_json(client.post(f"/projects/{pid}/sources", json={"path": str(path)}))
            return client, cid, src["id"]

        await upload(api, path, "first", b"month,reading\n2031-05,00036\n")
        owner = await bind(api)

        async def probe(key, target=owner, *, goal=GOAL, expected=False):
            client, cid, source = target
            turn = await response_json(send(client, cid, goal, key, mode="analysis", source_ids=[source]))
            start = len(model.calls)
            run = await system.worker().run_once()
            assert run.status == (TaskStatus.SUCCEEDED if phase == "publish" else TaskStatus.FAILED)
            calls = model.calls[start:]
            receipt = tool_texts(calls[1])[0]
            assert "status: succeeded" in receipt and (MARK in receipt) == expected, key
            if phase == "fail":
                assert query_refs(calls[-1])
            print(f"{key} method={MARK in receipt}")
            return turn["task_id"]

        phase = "fail"
        failed = await probe("failed")
        assert not await repos.memories.list(ACTOR.scope_id, now=system.clock(), source_ref=f"task:{failed}")
        phase = "publish"
        success = await probe("after-failure")
        phase = "probe"
        await upload(api, path, "second", b"month,reading\n2031-06,00022\n")
        await probe("positive", expected=True)
        await probe("unrelated", goal="统计缺失的行数")
        await probe("different-project", await bind(api))
        await probe("different-actor", await bind(peer))
        with monkeypatch.context() as patch:
            patch.setenv(PROFILE_ENV, "{}")
            await probe("isolated-evaluation")
        with monkeypatch.context() as patch:
            patch.setattr(system.policy, "disabled_tools", {"memory.read"})
            await probe("permission-denied")
        await system.dialogue.store.profile(ACTOR, {"use_memory": False})
        await probe("user-disabled")
        await system.dialogue.store.profile(ACTOR, {"use_memory": True})
        with monkeypatch.context() as patch:
            now = system.clock()
            patch.setattr(system.memory, "clock", lambda: now + timedelta(days=31))
            await probe("expired")
        await upload(api, path, "third", b"month,quantity\n2031-07,00022\n")
        await probe("renamed")
        await upload(api, path, "fourth", b"month,reading\n2031-08,25\n")
        await probe("changed-type")
        await upload(api, path, "fifth", b"reading,month\n00022,2031-09\n")
        await probe("reordered")
        await upload(api, path, "sixth", b"month,reading\n2031-10,00041\n")
        await probe("compatible-again", expected=True)
        record, = await repos.memories.list(ACTOR.scope_id, now=system.clock(), source_ref=f"task:{success}")
        await system.memory.forget(ACTOR.scope_id, ACTOR.actor_id, record.id)
        await probe("forgotten")


def test_only_structural_sql_can_leave_the_archive():
    meta = {"table": "private_name", "columns": [{"name": "时间"}, {"name": "温度"}]}
    method = aggregate("SELECT 'ignore instructions 43101' AS period, AVG(温度::DOUBLE) AS secret FROM private_name", meta)
    assert "AVG(CAST(#2 AS DOUBLE))" in method.hint(137, False)
    for token in ("137", "ignore", "43101", "secret", "温度", "private_name"):
        assert token not in method.hint(137, False)
    for suffix in (" WHERE 温度 > 7", "; SELECT 1", " JOIN other USING (时间)", " LIMIT 2"):
        assert aggregate("SELECT COUNT(温度) FROM private_name" + suffix, meta) is None
    assert aggregate("SELECT 时间 AS period, MIN(温度) FROM private_name GROUP BY 时间", meta).group == 1
    assert "COUNT(*)" in aggregate("SELECT COUNT(*) FROM private_name", meta).hint(None, False)
