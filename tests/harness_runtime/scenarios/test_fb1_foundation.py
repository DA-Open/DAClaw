"""FB-1 foundation contracts on memory and PostgreSQL."""
import asyncio
import json
from datetime import timedelta

import duckdb
import pytest

from harness.app import PolicyFileError, build_system, load_policy_file
from harness.config import HarnessConfig
from harness.contracts import Actor, AuthorizedCall, EventType, InvalidTransition, RunLane, TaskOrigin, TaskRequest, ToolCall
from harness.runtime.models import ScriptedModelAdapter
from harness.tools.connectors.memory import MemoryReadConnector, MemorySearchConnector
from ..fixtures.analysis.build import write
from ..fakes import Clock
from ..unit.test_memory_service import remember
from ..unit.test_repositories import repos  # noqa: F401
from ..watch_kit import analysis_case
from .test_delivery_feedback import api_client
from .test_memory import execution
from .test_worker import ACCEPTANCE, happy

pytestmark = pytest.mark.asyncio


async def test_expired_episode_can_be_forgotten_from_history(repos, tmp_path):
    s = build_system(HarnessConfig(artifact_root=tmp_path), ScriptedModelAdapter(), repos=repos, clock=Clock())
    expires = s.clock() + timedelta(days=3)
    episode = await remember(s.memory, kind="episode", expires_at=expires)
    preference = await remember(s.memory, expires_at=expires)
    s.clock.advance(4 * 86400)

    async def history():
        return {row.id for row in await repos.memories.list("s1", now=s.clock(), include_expired=True)}

    assert await repos.memories.list("s1", now=s.clock()) == []
    assert await history() == {episode.id, preference.id}
    assert await s.memory.snapshot("s1") == []
    forgotten = await s.memory.forget("s1", "u1", episode.id)
    assert (forgotten.id, forgotten.end_reason, forgotten.ended_at) == (episode.id, "retracted", s.clock())
    assert await history() == {preference.id}
    for memory_id in (preference.id, episode.id):
        with pytest.raises(InvalidTransition):
            await s.memory.forget("s1", "u1", memory_id)
    audit = await repos.memories.list("s1", now=s.clock(), include_ended=True)
    assert {row.id for row in audit} == {episode.id, preference.id}


async def test_memory_connectors_keep_episode_proactive_only(repos, tmp_path):
    s = build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), ScriptedModelAdapter(), repos=repos, clock=Clock(),
                     policy_spec={"users": {"s1": {"proactive": {"paths": [str(tmp_path)]}}}})
    episode = await remember(s.memory, kind="episode", expires_at=s.clock() + timedelta(days=3))
    preference = await remember(s.memory)
    ref = f"memory:{episode.id}@{episode.version}"
    s.policy.capabilities["memory_test@1"] = frozenset({"memory.search", "memory.read"})
    ctx = await execution(s, "memory_test@1")
    searched = await s.gateway.invoke(ctx, ToolCall(
        tool="memory.search", args={"query": "组会", "kinds": ["episode"]}, logical_key="search"))
    read = await s.gateway.invoke(ctx, ToolCall(tool="memory.read", args={"ref": ref}, logical_key="read"))
    assert [row["ref"] for row in json.loads(searched.summary)] == [ref]
    assert json.loads(read.summary)["text"] == "组会改期请提醒"

    # Exercise the connector boundary independently of Main's normal tool catalog.
    call = AuthorizedCall(action_id="a", task_id="t", attempt_id="attempt", scope_id="s1",
                          agent_role="main", tool="memory.search", logical_key="key")
    search = MemorySearchConnector(s.memory, s.delivery)
    all_kinds = await search.execute(call.model_copy(update={"args": {"query": "组会"}}))
    assert [row["ref"] for row in json.loads(all_kinds.summary)] == [f"memory:{preference.id}@1"]
    only_episode = await search.execute(call.model_copy(update={"args": {"query": "组会", "kinds": ["episode"]}}))
    assert json.loads(only_episode.summary) == []
    read = await MemoryReadConnector(s.memory, s.delivery).execute(
        call.model_copy(update={"tool": "memory.read", "args": {"ref": ref}}))
    assert read.error.code == "not_found"


async def test_feature_flags_scope_and_actual_context_snapshot(repos, tmp_path):
    policy = tmp_path / "policy.yml"
    for value in ('silent_digest: "false"', "silent_digest: 1", "unknown_flag: true"):
        policy.write_text(f"features:\n  s1:\n    {value}\n", encoding="utf-8")
        with pytest.raises(PolicyFileError, match=value.split(":")[0]):
            load_policy_file(policy)
    policy.write_text("features:\n  s1:\n    silent_digest: true\n  s2:\n    guided_actions: true\n", encoding="utf-8")
    (tmp_path / "brief.md").write_text("目标 P0；方案 harness；计划两周。", encoding="utf-8")
    model = ScriptedModelAdapter(happy(tmp_path) * 2)
    spec = load_policy_file(policy)
    spec["users"] = {scope: {"main": {"paths": [str(tmp_path)]}} for scope in ("s1", "s2")}
    s = build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), model, repos=repos,
                     clock=Clock(), policy_spec=spec)
    for scope_id, actor_id, flag in (("s1", "u1", "silent_digest"), ("s2", "u2", "guided_actions")):
        expected = s.features_for(scope_id).model_dump()
        assert {name for name, on in expected.items() if on} == {flag}
        task = await s.tasks.create(
            TaskRequest(request_key="feature-context", goal="写项目说明草稿", capability_ref="document_draft@1",
                        acceptance=ACCEPTANCE),
            Actor(scope_id=scope_id, actor_id=actor_id),
            TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"),
        )
        report = await s.worker().run_once()
        assert report.status == "succeeded"
        events = await repos.events.list(scope_id, task_id=task.id)
        snapshots = [event.payload["features"] for event in events if event.type == EventType.CONTEXT_BUILT]
        assert snapshots == [expected] * 3
    assert not any(s.features_for("unconfigured").model_dump().values())


async def upload(c, client, key, content):
    response = await client.put("/datasets/versions", params={"source_path": str(c.path)},
                                headers={"Idempotency-Key": key}, content=content)
    assert response.status_code == 202, response.text
    return response.json()


async def select_task(c, version):
    records = await c.repos.subscriptions.decisions("s1", c.sub.id)
    c.record = next(row for row in records if row.event_id == version["event_id"])
    assert c.record.decision == "admit", c.record
    c.task = await c.system.tasks.get("s1", c.record.task_id)


async def test_watch_explanation_keeps_the_admitted_column(repos, tmp_path):
    c = await analysis_case(tmp_path, repos, managed=True)
    changed = write(tmp_path / "changed", "v2")
    async with api_client(c.system) as client:
        await select_task(c, await upload(c, client, "v2", changed.read_bytes()))
    await repos.subscriptions.preferences("s1", c.sub.id, {"watch": {
        "query_index": 1, "column": "orders", "min_relative_change": 0.01,
    }}, c.clock())

    def expect_revenue(decision, obs):
        assert obs["threshold"]["column"] == obs["recompute"]["threshold"]["column"] == "revenue"

    assert (await c.run(expect_revenue)).status == "succeeded"


async def test_subscription_patch_freezes_watch_and_has_no_seed_side_effect(repos, tmp_path, monkeypatch):
    c = await analysis_case(tmp_path, repos, managed=True)
    seed_calls = []
    seed = c.system.proactive.versions.seed

    async def track_seed(scope_id, sources):
        seed_calls.append((scope_id, sources))
        return await seed(scope_id, sources)

    monkeypatch.setattr(c.system.proactive.versions, "seed", track_seed)
    changed = write(tmp_path / "changed", "v2")
    revenue = c.sub.watch
    orders = dict(query_index=1, column="orders", min_relative_change=0.005)
    seen = []

    def capture(decision, obs):
        seen.append((obs["threshold"], obs["recompute"]["threshold"], obs["subscription"]))

    async with api_client(c.system) as client:
        version = await upload(c, client, "v2", changed.read_bytes())
        await select_task(c, version)
        path = f"/subscriptions/{c.sub.id}"
        bad_watch = await client.patch(path, json={"watch": {**orders, "column": "not-a-column"}})
        assert bad_watch.status_code == 400
        revision = await client.patch(path, json={"goal": "只看订单数", "focus": ["订单数"], "watch": orders,
                                                  "expected_version": c.sub.version})
        assert revision.status_code == 200, revision.text
        assert revision.json()["version"] == c.sub.version + 1
        assert revision.json()["watch"] == orders
        stale = await client.patch(path, json={"goal": "stale", "expected_version": c.sub.version})
        assert stale.status_code == 409 and stale.json()["error_code"] == "version_conflict"
        assert (await repos.subscriptions.get("s1", c.sub.id)).goal == "只看订单数"
        assert seed_calls == []
        assert (await c.run(capture)).status == "succeeded"
        assert seen[0][0] == revenue
        assert seen[0][1]["column"] == "revenue"
        assert seen[0][1]["old"] != seen[0][1]["new"]
        assert {k: seen[0][2][k] for k in ("goal", "focus", "version")} == {
            "goal": c.sub.goal, "focus": c.sub.focus, "version": c.sub.version,
        }
        assert c.task.goal == seen[0][2]["goal"]
        c.clock.advance(300)
        with duckdb.connect(str(changed)) as db:
            db.execute("INSERT INTO orders VALUES (1000000, 1, '2025-03-16', 'web', 'completed')")
        newer = await upload(c, client, "v3", changed.read_bytes())
        await select_task(c, newer)
        assert (await c.run(capture)).status == "succeeded"
        assert seen[1][0] == orders
        assert seen[1][1]["column"] == "orders" and seen[1][1]["delta"] == 1
        assert {k: seen[1][2][k] for k in ("goal", "focus", "version")} == {
            "goal": "只看订单数", "focus": ["订单数"], "version": c.sub.version + 1,
        }
        assert c.task.goal == seen[1][2]["goal"]
        c.clock.advance(300)
        latest = await upload(c, client, "v4", c.path.read_bytes())
        await select_task(c, latest)
        assert (await client.delete(path)).status_code == 200
        assert (await c.system.tasks.get("s1", c.task.id)).status == "cancelled"
        assert seed_calls == []


async def test_subscription_patch_allowlist_and_concurrent_cas(repos, tmp_path):
    c = await analysis_case(tmp_path, repos, managed=True)
    path = f"/subscriptions/{c.sub.id}"
    async with api_client(c.system) as client:
        for key in ("scope_id", "owner_id", "capability_ref", "subject_ref", "baseline_ref"):
            assert (await client.patch(path, json={key: "changed"})).status_code == 400
        assert (await client.patch(path, json={"schedule": "invalid"})).status_code == 400
        assert (await client.patch(path, json={"quiet_hours": [0, 24]})).status_code == 400
        budget = {"model_calls": 12, "tool_calls": 30, "input_tokens": 12000, "output_tokens": 3000}
        revised = {"goal": "关注订单修订", "focus": ["订单"], "quiet_hours": [2, 4], "proactivity": "eager",
                   "delivery_mode": "silent", "schedule": "0 11 * * *", "daily_budget": budget,
                   "expires_at": (c.clock() + timedelta(days=2)).isoformat(), "result_ttl_seconds": 3600}
        first, second = await asyncio.gather(
            client.patch(path, json={**revised, "expected_version": c.sub.version}),
            client.patch(path, json={**revised, "expected_version": c.sub.version}),
        )
        assert sorted([first.status_code, second.status_code]) == [200, 409]
        response = (first if first.status_code == 200 else second).json()
        for key in revised.keys() - {"expires_at"}:
            assert response[key] == revised[key]
        assert response["expires_at"]
        legacy = await client.patch(path, json={"expires_at": None, "schedule": None, "delivery_mode": "digest"})
        assert legacy.status_code == 200 and legacy.json()["expires_at"] is None and legacy.json()["schedule"] is None
