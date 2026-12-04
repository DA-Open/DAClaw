"""Weekly feedback digest and historical permissions on both stores."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from harness.app import build_system
from harness.contracts import Event, EventType
from ..fixtures.analysis.build import write
from ..unit.test_repositories import repos  # noqa: F401
from ..watch_kit import analysis_case, calendar_case, observation
from .test_delivery_feedback import api_client, notice_count
from .test_fb1_feedback import assert_feedback, feedback, label_path
from .test_fb1_foundation import select_task, upload

pytestmark = pytest.mark.asyncio
DISABLED = {"enabled": False, "model_silent": [], "suppressed": []}


def configure(c, *, on=True, paths=None):
    if paths is None:
        paths = [str(c.system.config.artifact_root.parent)]
    c.system = build_system(c.system.config, c.model, repos=c.repos, clock=c.clock, policy_spec={
        "users": {"s1": {role: {"paths": paths} for role in ("main", "proactive")}},
        "features": {"s1": {"silent_digest": on}},
    })


def path(c):
    return f"/subscriptions/{c.sub.id}/silent-digest"


def missed(version=0):
    return {"label": "not_useful", "feedback_reason": "missed_alert", "expected_feedback_version": version}


async def item_for(c, task_id):
    return next(item for item in await c.repos.delivery.list("s1") if item.task_id == task_id)


async def run_version(c, key, content, *, silent=True, edit=None):
    async with api_client(c.system) as client:
        uploaded = await upload(c, client, key, content)
        await select_task(c, uploaded)
    task = await c.run(edit, silent=silent)
    assert task.status == "succeeded", task.error
    return uploaded, await item_for(c, task.id)


async def test_digest_uses_verified_silence_and_rechecks_frozen_version_on_read_and_label(repos, tmp_path):
    c = await analysis_case(tmp_path, repos, managed=True)
    configure(c)
    hidden_summary, hidden_reason = "V2 historical summary", "V2 historical rationale"

    def v2_silence(decision, obs):
        decision.update(observation_digest=hidden_summary, rationale=hidden_reason)

    changed = write(tmp_path / "changed", "v2").read_bytes()
    v2, silent = await run_version(c, "v2", changed, edit=v2_silence)
    c.clock.advance(300)
    async with api_client(c.system) as client:
        assert (await client.patch(f"/subscriptions/{c.sub.id}", json={"delivery_mode": "silent"})).status_code == 200
    v3, suppressed = await run_version(c, "v3", c.path.read_bytes(), silent=False)
    assert (silent.mode, silent.suppressed_by) == ("silent", None)
    assert suppressed.suppressed_by == "subscription_silent"
    assert v2["version_path"] != v3["version_path"]

    # A real admission skip with no verified Watch result cannot enter the summary.
    seen = await c.system.proactive.on_event(Event(
        scope_id="s1", type=EventType.EXTERNAL, source="data_watch", source_event_id="legacy-file-event",
        subject_ref=str(c.path), occurred_at=c.clock(), received_at=c.clock(),
        payload={"kind": "source_changed", "path": str(c.path), "sha256": v3["sha256"], "size_bytes": v3["size_bytes"]},
    ))
    assert seen == []
    assert any(row.decision == "skip" for row in await repos.subscriptions.decisions("s1", c.sub.id))
    memory_before = await repos.memories.list("s1", now=c.clock(), include_ended=True)
    async with api_client(c.system) as client:
        response = await client.get(path(c))
        assert response.status_code == 200, response.text
        entry, = response.json()["model_silent"]
        compressed, = response.json()["suppressed"]
        assert entry["task_id"] == silent.task_id and entry["summary"] == hidden_summary
        assert entry["rationale"] == hidden_reason and entry["created_at"] and entry["can_mark_missed_alert"] is True
        assert_feedback(entry, feedback(None, 0, source=None))
        assert compressed["task_id"] == suppressed.task_id and compressed["suppressed_by"] == "subscription_silent"
        assert compressed["can_mark_missed_alert"] is False
        assert (await client.post(label_path(suppressed), json=missed())).status_code == 400
        rated = await client.post(label_path(silent), json=missed())
        assert rated.status_code == 200, rated.text
        latest, = (await client.get(path(c))).json()["model_silent"]
        assert_feedback(latest, feedback("not_useful", 1, "missed_alert"))

    # Reopen over the same stores with a narrower real path grant. V3 and the
    # original dataset remain authorized, but the historical V2 file does not.
    configure(c, paths=[str(c.path), v3["version_path"]])
    assert (await repos.subscriptions.get("s1", c.sub.id)).status == "active"
    assert Path(v2["version_path"]).is_file()
    async with api_client(c.system) as client:
        response = await client.get(path(c))
        assert response.status_code == 200
        assert response.json()["model_silent"] == []
        remaining, = response.json()["suppressed"]
        assert remaining["task_id"] == suppressed.task_id
        for body in (missed(1), {"label": "useful", "expected_feedback_version": 1}):
            denied = await client.post(label_path(silent), json=body)
            assert denied.status_code == 404 and "current" not in denied.json()
            assert hidden_reason not in denied.text and hidden_summary not in denied.text
        assert hidden_reason not in response.text and hidden_summary not in response.text
    assert await repos.memories.list("s1", now=c.clock(), include_ended=True) == memory_before


async def test_digest_keeps_one_utc_week_batch_across_concurrent_gets_refresh_and_restart(repos, tmp_path):
    c = await analysis_case(tmp_path, repos, managed=True)
    local = timezone(timedelta(hours=8))
    c.clock.now = datetime(2026, 11, 16, 7, 59, 57, tzinfo=local)
    configure(c, on=False)
    changed = write(tmp_path / "changed", "v2").read_bytes()
    _, first = await run_version(c, "v2", changed)
    async with api_client(c.system) as client:
        off = await client.get(path(c))
        assert off.status_code == 200 and off.json() == DISABLED
    assert await notice_count(repos) == 0
    configure(c)
    async with api_client(c.system) as client:
        one, two = await asyncio.gather(client.get(path(c)), client.get(path(c)))
        assert one.status_code == two.status_code == 200
        current = one.json()
        assert current == two.json() and current["week"] == "2026-W46"
        assert [row["task_id"] for row in current["model_silent"]] == [first.task_id]
        assert (await client.get(path(c))).json() == current
    assert await notice_count(repos) == 1

    c.clock.advance(1)
    _, late = await run_version(c, "v3", c.path.read_bytes())
    assert late.task_id != first.task_id
    configure(c)
    async with api_client(c.system) as client:
        assert (await client.get(path(c))).json() == current
    assert await notice_count(repos) == 1
    configure(c, on=False)
    async with api_client(c.system) as client:
        assert (await client.get(path(c))).json() == DISABLED
    assert await notice_count(repos) == 1
    configure(c)

    # In the same local day, move across Monday 00:00 UTC.
    c.clock.advance(2)
    second_start = len(c.model.calls)
    _, new_week = await run_version(c, "v4", changed)
    assert observation(c.model.calls[second_start])["recent_notices"] == []
    memory_before = await repos.memories.list("s1", now=c.clock(), include_ended=True)
    async with api_client(c.system) as client:
        following = (await client.get(path(c))).json()
        assert following["week"] == "2026-W47"
        assert [row["task_id"] for row in following["model_silent"]] == [new_week.task_id]
        assert (await client.get(path(c))).json() == following
    assert await notice_count(repos) == 2
    assert await repos.memories.list("s1", now=c.clock(), include_ended=True) == memory_before


@pytest.mark.parametrize("suppression", ["dedup", "quiet_hours"])
async def test_digest_keeps_delivery_suppression_distinct_from_model_silence(repos, tmp_path, suppression):
    c = await calendar_case(tmp_path, repos)
    configure(c)
    assert (await c.run()).status == "succeeded"
    prior = await item_for(c, c.task.id)
    async with api_client(c.system) as client:
        ack_url = f"/inbox/{prior.id}/ack"
        assert (await client.post(ack_url, json=missed())).status_code == 400
        assert (await client.post(label_path(prior), json=missed())).status_code == 400
        assert (await client.post(ack_url, json={"status": "read"})).status_code == 200
        if suppression == "quiet_hours":
            assert (await client.patch(f"/subscriptions/{c.sub.id}", json={"quiet_hours": [0, 6]})).status_code == 200
        original = await repos.subscriptions.event("s1", c.record.event_id)
        c.clock.advance(30)
        # Two admitted windows can cite the same changes and thus share a delivery dedup key.
        ref, = await c.system.proactive.on_event(Event(
            scope_id="s1", type=EventType.EXTERNAL, source="scheduler", source_event_id="overlapping-window",
            subject_ref=original.subject_ref, payload=original.payload, occurred_at=c.clock(), received_at=c.clock(),
        ))
        c.task = await c.system.tasks.get("s1", ref.task_id)
        assert (await c.run()).status == "succeeded"
        replayed = await item_for(c, c.task.id)
        assert replayed.dedup_key == prior.dedup_key
        assert replayed.suppressed_by == suppression and replayed.mode == "silent"
        assert (await client.post(label_path(replayed), json=missed())).status_code == 400
        response = await client.get(path(c))
        assert response.status_code == 200, response.text
        assert response.json()["model_silent"] == []
        unavailable, = response.json()["suppressed"]
        assert unavailable["suppressed_by"] == suppression and unavailable["can_mark_missed_alert"] is False
