"""Feedback version transactions and readback through a real Watch runner."""
import asyncio
import json

import pytest

from harness.contracts import ContextBundle, EventType
from ..fakes import ACTOR
from ..fixtures.analysis.build import write
from ..unit.test_repositories import repos  # noqa: F401
from ..watch_kit import analysis_case, observation
from .test_delivery_feedback import api_client, notice_count, published_card
from .test_fb1_foundation import select_task, upload

pytestmark = pytest.mark.asyncio


def label_path(item):
    return f"/subscriptions/{item.subscription_id}/decisions/{item.task_id}/label"


async def feedback_row(client, item):
    rows = await client.get(f"/subscriptions/{item.subscription_id}/decisions")
    assert rows.status_code == 200, rows.text
    return next(row for row in map(json.loads, rows.text.splitlines()) if row["task_id"] == item.task_id)


def feedback(label, version, reason=None, *, source="explicit"):
    return {"backfill_label": label, "label_source": source, "feedback_reason": reason, "feedback_version": version}


def assert_feedback(value, expected):
    assert {k: value[k] for k in expected} == expected


def assert_conflict(response, expected):
    assert response.status_code == 409, response.text
    assert response.json()["error_code"] == "version_conflict"
    assert response.json()["current"] == expected


async def test_behavior_ack_does_not_override_committed_explicit_feedback(repos, tmp_path):
    s, item = await published_card(tmp_path, repos)
    url = f"/inbox/{item.id}/ack"
    expected = feedback("useful", 1)
    async with api_client(s) as client:
        response = await client.post(url, json={"label": "useful"})
        assert response.status_code == 200, response.text
        assert_feedback(response.json(), expected)
        ignored, repeated = await asyncio.gather(
            client.post(url, json={"status": "ignored"}),
            client.post(label_path(item), json={"label": "useful", "expected_feedback_version": 1}),
        )
        assert ignored.status_code == repeated.status_code == 200
        assert ignored.json()["status"] == "ignored"
        assert_feedback(ignored.json(), expected)
        assert_feedback(repeated.json(), expected)
        assert_feedback(await feedback_row(client, item), expected)


async def test_lost_response_and_reordered_feedback_keep_current_version(repos, tmp_path):
    s, item = await published_card(tmp_path, repos)
    url = f"/inbox/{item.id}/ack"
    request = {"label": "useful", "expected_feedback_version": 0}
    expected = feedback("useful", 1)
    async with api_client(s) as client:
        assert (await client.post(url, json=request)).status_code == 200
        assert_conflict(await client.post(url, json=request), expected)
        assert_conflict(await client.post(label_path(item), json={
            "label": "not_useful", "feedback_reason": "irrelevant", "expected_feedback_version": 0,
        }), expected)
        assert_conflict(await client.post(url, json={
            "status": "handled", "expected_feedback_version": 0,
        }), expected)
        assert_feedback(await feedback_row(client, item), expected)
    assert await repos.delivery.get("s1", item.id) == item
    assert await notice_count(repos) == 0


@pytest.mark.parametrize("hold_ack", [False, True], ids=["race", "label-wins-while-ack-is-in-flight"])
async def test_concurrent_feedback_uses_one_version_and_rolls_back_losing_ack(repos, tmp_path, monkeypatch, hold_ack):
    s, item = await published_card(tmp_path, repos)
    in_flight, release = asyncio.Event(), asyncio.Event()
    real_ack = repos.delivery.ack

    async def held_ack(*args, **kwargs):
        in_flight.set()
        await release.wait()
        return await real_ack(*args, **kwargs)

    if hold_ack:
        monkeypatch.setattr(repos.delivery, "ack", held_ack)
    async with api_client(s) as client:
        assert_feedback(await feedback_row(client, item), feedback(None, 0, source=None))
        ack_request = client.post(f"/inbox/{item.id}/ack", json={
            "status": "handled", "label": "useful", "expected_feedback_version": 0,
        })
        async def label_request():
            return await client.post(label_path(item), json={
                "label": "not_useful", "feedback_reason": "duplicate", "expected_feedback_version": 0,
            })
        if hold_ack:
            pending = asyncio.create_task(ack_request)
            try:
                await asyncio.wait_for(in_flight.wait(), 10)
                labelled = await label_request()
            finally:
                release.set()
                acked = await pending
            assert labelled.status_code == 200, labelled.text
        else:
            acked, labelled = await asyncio.gather(ack_request, label_request())
        assert sorted((acked.status_code, labelled.status_code)) == [200, 409]
        row = await feedback_row(client, item)
        stored = await repos.delivery.get("s1", item.id)
        if acked.status_code == 409:
            expected = feedback("not_useful", 1, "duplicate")
            assert_conflict(acked, expected)
            assert stored == item
            assert await notice_count(repos) == 0
        else:
            expected = feedback("useful", 1)
            assert_conflict(labelled, expected)
            assert stored.status == "handled"
            assert await notice_count(repos) == 1
        assert_feedback(row, expected)


async def test_feedback_reselect_and_clear_are_atomic_and_have_no_config_side_effects(repos, tmp_path):
    s, item = await published_card(tmp_path, repos)
    sub_before = await repos.subscriptions.list_for_scope("s1")
    memories_before = await repos.memories.list("s1", now=s.clock(), include_ended=True)
    ack_url, label_url = f"/inbox/{item.id}/ack", label_path(item)
    async with api_client(s) as client:
        first = await client.post(ack_url, json={"label": "not_useful", "feedback_reason": "irrelevant",
                                                "expected_feedback_version": 0})
        assert first.status_code == 200, first.text
        assert_feedback(first.json(), feedback("not_useful", 1, "irrelevant"))
        s.clock.advance(5)
        changed = await client.post(label_url, json={"label": "useful", "expected_feedback_version": 1})
        assert changed.status_code == 200, changed.text
        assert_feedback(changed.json(), feedback("useful", 2))
        assert_feedback(await feedback_row(client, item), feedback("useful", 2))
        s.clock.advance(5)
        cleared = await client.post(ack_url, json={"clear_feedback": True, "expected_feedback_version": 2})
        assert cleared.status_code == 200, cleared.text
        expected = feedback(None, 3, source=None)
        assert_feedback(cleared.json(), expected)
        assert_conflict(await client.post(label_url, json={"clear_feedback": True, "expected_feedback_version": 2}), expected)
        before_repeat = await feedback_row(client, item)
        s.clock.advance(5)
        again = await client.post(label_url, json={"clear_feedback": True, "expected_feedback_version": 3})
        assert again.status_code == 200 and again.json() == before_repeat
        assert_feedback(again.json(), expected)
        for url in (ack_url, label_url):
            for bad in ({"feedback_reason": "irrelevant"}, {"label": "useful", "feedback_reason": "irrelevant"},
                        {"clear_feedback": True, "label": "not_useful"}, {"clear_feedback": True, "feedback_reason": "duplicate"},
                        {"label": "not_useful", "feedback_reason": "free_text"},
                        {"label": "not_useful", "feedback_reason": "missed_alert"}):
                assert (await client.post(url, json=bad)).status_code == 400, bad
        for index, url in enumerate((ack_url, label_url, ack_url, label_url)):
            repeat = await client.post(url, json={"label": "not_useful", "feedback_reason": "too_frequent",
                                                 "expected_feedback_version": 4 if index else 3})
            assert repeat.status_code == 200, repeat.text
            assert_feedback(repeat.json(), feedback("not_useful", 4, "too_frequent"))
        final = await feedback_row(client, item)
        assert_feedback(final, feedback("not_useful", 4, "too_frequent"))
    assert await repos.delivery.get("s1", item.id) == item
    assert await repos.subscriptions.list_for_scope("s1") == sub_before
    assert await repos.memories.list("s1", now=s.clock(), include_ended=True) == memories_before


async def test_next_watch_receives_explicit_feedback_in_actual_model_input(repos, tmp_path):
    c = await analysis_case(tmp_path, repos, managed=True)
    changed = write(tmp_path / "changed", "v2")
    async with api_client(c.system) as client:
        await select_task(c, await upload(c, client, "v2", changed.read_bytes()))
        assert (await c.run()).status == "succeeded"
        item, = await repos.delivery.list("s1")
        events = await repos.events.list("s1", task_id=c.task.id)
        input_ref = next(e.payload["input_ref"] for e in events if e.type == EventType.MODEL_CALL)
        first = (await c.system.artifacts.read(input_ref, ACTOR)).content
        original_input = ContextBundle.model_validate(json.loads(first)["context"])
        assert observation(original_input)["recent_notices"] == []
        assert b"too_frequent" not in first
        rated = await client.post(f"/inbox/{item.id}/ack", json={
            "label": "not_useful", "feedback_reason": "too_frequent", "expected_feedback_version": 0,
        })
        assert rated.status_code == 200, rated.text
        c.clock.advance(300)
        await select_task(c, await upload(c, client, "v3", c.path.read_bytes()))
        second_call = len(c.model.calls)
        assert (await c.run(silent=True)).status == "succeeded"
    actual = observation(c.model.calls[second_call])
    notice, = actual["recent_notices"]
    assert notice["dedup_key"] == item.dedup_key and notice["topic"] == item.topic and notice["status"] == "pending"
    assert {key: notice[key] for key in ("label", "label_source", "feedback_reason", "feedback_version")} == {
        "label": "not_useful", "label_source": "explicit", "feedback_reason": "too_frequent", "feedback_version": 1,
    }
    assert (await c.system.artifacts.read(input_ref, ACTOR)).content == first
