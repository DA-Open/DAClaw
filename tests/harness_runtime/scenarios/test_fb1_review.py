"""FB-1 follow-up checks on both persistent store implementations."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from harness.context.resume import CheckpointUnreadable
from harness.contracts import ArtifactInput, Checkpoint, ExecutionContext, MemoryKind, RunLane, ToolCall, canonical_json
from harness.personal.observation import OBSERVATION_HEADER
from harness.runtime.messages import tool_result
from harness.runtime.models import tool_step
from harness.runtime.runner import _tool_text
from harness.storage import schema
from harness.storage.memory import InMemoryRepositories
from ..fakes import ACTOR
from ..fixtures.analysis.build import write
from ..unit.test_repositories import repos  # noqa: F401
from ..watch_kit import analysis_case, calendar_case, observation
from .test_delivery_feedback import api_client
from .test_fb1_digest import configure, item_for, path as digest_path, run_version
from .test_fb1_feedback import assert_feedback, feedback, feedback_row, label_path
from .test_fb1_foundation import select_task, upload

pytestmark = pytest.mark.asyncio
TITLE = "archived private V2 title"
EPISODE = "archived private V2 summary"
RATIONALE = "archived private V2 reasoning"


async def prepare_v3(tmp_path, repos):
    c = await analysis_case(tmp_path, repos, managed=True)

    def mark_v2(decision, _obs):
        decision["draft"]["title"] = TITLE
        decision.update(observation_digest=EPISODE, rationale=RATIONALE)

    v2, prior = await run_version(c, "v2", write(tmp_path / "changed", "v2").read_bytes(),
                                  silent=False, edit=mark_v2)
    async with api_client(c.system) as client:
        rated = await client.post(f"/inbox/{prior.id}/ack", json={
            "label": "not_useful", "feedback_reason": "too_frequent", "expected_feedback_version": 0,
        })
        assert rated.status_code == 200, rated.text
        c.clock.advance(300)
        v3 = await upload(c, client, "v3", c.path.read_bytes())
        await select_task(c, v3)
    assert v2["version_path"] != v3["version_path"]
    return c, prior, [str(c.path), v3["version_path"]]


async def test_revoked_frozen_version_denies_both_feedback_entries_but_v3_can_be_rated(repos, tmp_path):
    c, prior, paths = await prepare_v3(tmp_path, repos)
    configure(c, paths=paths)
    ack_url = f"/inbox/{prior.id}/ack"
    async with api_client(c.system) as client:
        request = {"label": "useful", "expected_feedback_version": 1}
        direct = await client.post(label_path(prior), json=request)
        acked = await client.post(ack_url, json=request | {"status": "read"})
        assert [direct.status_code, acked.status_code] == [404, 404]
        assert "current" not in direct.json() and "current" not in acked.json()
        assert (await client.post(ack_url, json={"status": "read"})).status_code == 404
        assert_feedback(await feedback_row(client, prior), feedback("not_useful", 1, "too_frequent"))
        assert (await repos.delivery.get("s1", prior.id)).status == "pending"

        assert (await c.run()).status == "succeeded"
        current = await item_for(c, c.task.id)
        response = await client.get(f"/inbox/{current.id}/result")
        assert response.status_code == 200, response.text
        label = await client.post(f"/inbox/{current.id}/ack", json={
            "status": "read", "label": "useful", "expected_feedback_version": 0,
        })
        assert label.status_code == 200 and label.json()["status"] == "read"
        assert_feedback(label.json(), feedback("useful", 1))


async def test_revoked_watch_history_never_reaches_next_actual_model_input(repos, tmp_path):
    c, prior, paths = await prepare_v3(tmp_path, repos)
    configure(c, paths=paths)
    episode, = await repos.memories.list("s1", now=c.clock(), kinds=[MemoryKind.EPISODE],
                                         source_ref=f"task:{prior.task_id}")
    assert episode.summary == EPISODE
    c.steps.append(tool_step(("memory.search", {"query": "archived", "kinds": ["episode"]})))
    start = len(c.model.calls)
    task = await c.run(read_refs=(f"memory:{episode.id}@{episode.version}",))
    assert task.status == "succeeded", task.error
    inputs = c.model.calls[start:]
    first = observation(inputs[0])
    assert first["recompute"]["error"] == "" and first["recompute"]["threshold"]["column"] == "revenue"
    assert first["recent_notices"] == [] and first["recent_days"] == []
    tool_messages = {msg.get("name"): msg["content"] for msg in inputs[-1].messages if msg["role"] == "tool"}
    assert tool_messages["memory.search"].startswith("status: succeeded\n[]")
    assert "error (not_found)" in tool_messages["memory.read"]
    for context in inputs:
        payload = json.dumps(context.messages, ensure_ascii=False)
        assert not any(marker in payload for marker in (TITLE, EPISODE, RATIONALE, "too_frequent"))


@pytest.mark.parametrize("history_source", ["tracked", "untagged", "memory-tool"])
async def test_revoked_history_cannot_be_replayed_from_watch_checkpoint(repos, tmp_path, history_source):
    c, prior, paths = await prepare_v3(tmp_path, repos)
    lease = await c.system.tasks.claim("before-grant-change", [RunLane.BACKGROUND])
    assert lease.task_id == c.task.id
    task = await c.system.tasks.get("s1", lease.task_id)
    profile = c.system.agents.resolve_ref(task.agent_profile_ref)
    original = await c.system.builder.build(task, profile, lease)
    data = observation(original)
    assert data["recent_notices"][0]["topic"] == TITLE
    assert EPISODE in data["recent_days"][0]["text"]
    messages = [dict(msg) for msg in original.messages]
    if history_source == "untagged":
        data.pop("history_task_ids", None)
    if history_source == "memory-tool":
        episode, = await repos.memories.list("s1", now=c.clock(), kinds=[MemoryKind.EPISODE],
                                             source_ref=f"task:{prior.task_id}")
        outcome = await c.system.gateway.invoke(
            ExecutionContext(lease=lease, actor=ACTOR, agent_role="proactive", run_lane="background"),
            ToolCall(tool="memory.read", args={"ref": f"memory:{episode.id}@{episode.version}"}, logical_key="old-read"),
        )
        assert outcome.status == "succeeded" and RATIONALE in outcome.summary
        data.update(recent_days=[], recent_notices=[], history_task_ids=[])
        messages.append(tool_result("old-read", "memory.read", _tool_text(outcome)))
    prefix = messages[1]["content"].partition(OBSERVATION_HEADER)[0]
    messages[1]["content"] = prefix + OBSERVATION_HEADER + canonical_json(data)
    artifact = await c.system.artifacts.put(ArtifactInput(
        scope_id="s1", task_id=task.id, name="checkpoint", media_type="application/json",
        content=canonical_json({"checkpoint": Checkpoint(stage="tools_completed", step_id=f"{task.id}.step-1"),
                                "messages": messages}).encode(),
    ))
    await repos.tasks.checkpoint(lease, artifact.id, c.clock())
    configure(c, paths=paths)
    current = await c.system.tasks.get("s1", task.id)
    with pytest.raises(CheckpointUnreadable, match="history"):
        await c.system.builder.build(current, profile, lease)


async def remove_admission(repos, record):
    """Represent a previously stored result whose admission row is unavailable."""
    if isinstance(repos, InMemoryRepositories):
        async with repos.subscriptions._s.lock:
            del repos.subscriptions._s.subscription_events[record.subscription_id, record.event_id]
    else:
        table = schema.subscription_events
        async with repos.engine.begin() as conn:
            changed = await conn.execute(delete(table).where(table.c.subscription_id == record.subscription_id,
                                                              table.c.event_id == record.event_id))
            assert changed.rowcount == 1


async def test_legacy_notice_without_admission_keeps_status_ack(repos, tmp_path):
    c = await calendar_case(tmp_path, repos)
    assert (await c.run()).status == "succeeded"
    item = await item_for(c, c.task.id)
    await remove_admission(repos, c.record)
    async with api_client(c.system) as client:
        url = f"/inbox/{item.id}/ack"
        read = await client.post(url, json={"status": "read"})
        assert read.status_code == 200, read.text
        assert read.json()["status"] == "read"
        assert_feedback(read.json(), feedback(None, 0, source=None))
        handled = await client.post(url, json={"status": "handled"})
        assert handled.status_code == 200 and handled.json()["status"] == "handled"
        assert_feedback(handled.json(), feedback(None, 0, source=None))
        assert (await client.post(url, json={"label": "useful"})).status_code == 404
        assert (await client.post(url, json={"status": "read"})).status_code == 409
    assert await repos.subscriptions.decisions("s1", c.sub.id) == []


async def test_digest_can_read_verified_legacy_silence_without_admission(repos, tmp_path):
    c = await calendar_case(tmp_path, repos)
    configure(c)
    assert (await c.run(silent=True)).status == "succeeded"
    item = await item_for(c, c.task.id)
    await remove_admission(repos, c.record)
    async with api_client(c.system) as client:
        response = await client.get(digest_path(c))
        assert response.status_code == 200, response.text
        entry, = response.json()["model_silent"]
        assert entry["task_id"] == item.task_id and entry["summary"] == c.decision["observation_digest"]
        assert_feedback(entry, feedback(None, 0, source=None))
        assert entry["can_mark_missed_alert"] is False
        denied = await client.post(label_path(item), json={"label": "not_useful", "feedback_reason": "missed_alert"})
        assert denied.status_code == 404


async def test_revised_schedule_only_admits_from_new_effective_time(repos, tmp_path):
    c = await analysis_case(tmp_path, repos, managed=True, schedule="0 23 * * *")
    c.clock.now = datetime(2026, 11, 14, 1, tzinfo=timezone.utc)
    changed = write(tmp_path / "changed", "v2").read_bytes()
    sub_url = f"/subscriptions/{c.sub.id}"
    async with api_client(c.system) as client:
        v2 = await upload(c, client, "v2-scheduled", changed)
        assert v2["tasks"] == []
        c.clock.advance(3 * 3600)
        revised = await client.patch(sub_url, json={"schedule": "0 2 * * *", "expected_version": c.sub.version})
        assert revised.status_code == 200, revised.text
    configure(c)
    await c.system.scheduler.tick()
    assert await repos.subscriptions.decisions("s1", c.sub.id) == []
    assert all(event.source != "scheduler-digest" for event in await repos.events.list("s1"))

    c.clock.now = datetime(2026, 11, 15, 2, 5, tzinfo=timezone.utc)
    async with api_client(c.system) as client:
        newer = await client.patch(sub_url, json={"goal": "同一计划", "schedule": "0 2 * * *"})
        assert newer.status_code == 200, newer.text
    await c.system.scheduler.tick()
    await c.admitted(c.sub, c.path)
    trigger = await repos.subscriptions.event("s1", c.record.event_id)
    assert trigger.occurred_at == c.clock() - timedelta(minutes=5)
    assert c.record.input_snapshot["source_revision"] == v2["revision"]
    assert (await c.run()).status == "succeeded"
    await c.system.scheduler.tick()
    assert len(await repos.subscriptions.decisions("s1", c.sub.id)) == 1
