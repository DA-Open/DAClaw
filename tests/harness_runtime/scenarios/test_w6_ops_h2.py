"""The UI-facing Inbox synchronizes the authorized view on both stores."""
import asyncio
import json
from dataclasses import replace
from datetime import datetime

import pytest

from harness.contracts import RunLane
from harness.storage.postgres import PgRepositories

from .test_proactive import system
from ..unit.test_repositories import repos
from ..watch_kit import calendar_case
from .test_delivery_feedback import api_client
from .test_personal_window import FIXTURE

pytestmark = pytest.mark.asyncio


async def get(api, path, **kwargs):
    response = await api.get(path, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


async def test_inbox_snapshot_ack_expiry_and_scope(repos, tmp_path):
    case = await calendar_case(tmp_path, repos, focus=["日程更新"])
    async with api_client(case.system) as api:
        start = await get(api, "/inbox?snapshot=true")
        assert start["items"] == []
        task = await case.run()
        assert task.status == "succeeded", task.error
        page = await get(api, "/inbox", params={"after": start["cursor"]})
        upsert, = page["changes"]
        assert upsert["type"] == "upsert"
        assert upsert["item"]["task_id"] == task.id
        assert await get(api, "/inbox", params={"after": start["cursor"]}) == page
        other = await api.get("/inbox", params={"after": start["cursor"]},
                              headers={"Authorization": "Bearer other"})
        assert other.status_code == 400
        old, = await get(api, "/inbox")
        assert old == {k: v for k, v in upsert["item"].items() if k != "version"}

        response = await api.post(f"/inbox/{old['id']}/ack", json={"status": "read"})
        assert response.status_code == 200, response.text
        ack_page = await get(api, "/inbox", params={"after": page["cursor"]})
        ack, = ack_page["changes"]
        assert ack["item"]["status"] == "read"
        assert ack["version"] > upsert["version"]

        case.clock.advance(7200)
        removed_page = await get(api, "/inbox", params={"after": ack_page["cursor"]})
        removed, = removed_page["changes"]
        assert removed == {"id": old["id"], "type": "remove", "version": ack["version"] + 1}
        assert (await get(api, "/inbox", params={"after": removed_page["cursor"]}))["changes"] == []


@pytest.mark.parametrize("how", ["revoke", "grant", "silent"])
async def test_inbox_visibility_rechecked_on_retry(repos, tmp_path, how):
    case = await calendar_case(tmp_path, repos, focus=["日程更新"])
    async with api_client(case.system) as api:
        start = await get(api, "/inbox?snapshot=true")
        task = await case.run(silent=how == "silent")
        assert task.status == "succeeded", task.error
        page = await get(api, "/inbox", params={"after": start["cursor"]})
        if how == "silent":
            assert page["changes"] == []
            return
        item, = page["changes"]
        if how == "revoke":
            assert (await api.delete(f"/subscriptions/{case.sub.id}")).status_code == 200
        else:
            case.system.policy.users["s1"].pop("main")
        retry = await get(api, "/inbox", params={"after": start["cursor"]})
        remove, = retry["changes"]
        assert set(remove) == {"id", "type", "version"}
        assert remove["id"] == item["id"] and remove["type"] == "remove"
        assert await get(api, "/inbox") == []


async def test_runtime_status_uses_task_finish_and_cron(repos, tmp_path):
    case = await calendar_case(tmp_path, repos, focus=["日程更新"])
    async with api_client(case.system) as api:
        status = await get(api, "/runtime/status")
        before, = status["subscriptions"]
        assert before["recent"] == []
        assert before["state"] == "checking"
        assert before["next_check_reason"] is None
        assert before["next_check_at"]
        task = await case.run()
        after, = (await get(api, "/runtime/status"))["subscriptions"]
        assert after["recent"] == [{"task_id": task.id, "status": "succeeded",
                                   "completed_at": task.updated_at.isoformat(), "reason": None}]
        response = await api.put(f"/subscriptions/{case.sub.id}/pause", json={"paused": True})
        assert response.status_code == 200
        paused, = (await get(api, "/runtime/status"))["subscriptions"]
        assert paused["next_check_at"] is None and paused["next_check_reason"] == "paused"



async def run_other_watch(repos, tmp_path, first, item_id, *, silent=False):
    directory = tmp_path / item_id
    directory.mkdir()
    change, = json.loads(FIXTURE.read_text(encoding="utf-8"))["changes"]
    second = await calendar_case(directory, repos, focus=["日程更新"],
                                 changes=[change | {"item_id": item_id}])
    assert (await second.run(silent=silent)).status == "succeeded"
    for role, grant in first.system.policy.users["s1"].items():
        first.system.policy.users["s1"][role] = replace(grant, paths=(str(tmp_path),))


async def two_completed_watches(repos, tmp_path):
    directory = tmp_path / "one"
    directory.mkdir()
    first = await calendar_case(directory, repos, focus=["日程更新"])
    assert (await first.run()).status == "succeeded"
    await run_other_watch(repos, tmp_path, first, "project-meeting")
    return first


async def test_inbox_crosses_obsolete_events_at_page_boundary(repos, tmp_path):
    (tmp_path / "one").mkdir()
    # Keep one API instance for the entire read/write flow for this pagination
    # regression. A separate test exercises restart.
    first = await calendar_case(tmp_path / "one", repos, focus=["日程更新"])
    async with api_client(first.system) as api:
        cursor = (await get(api, "/inbox?snapshot=true"))["cursor"]
        assert (await first.run()).status == "succeeded"
        await run_other_watch(repos, tmp_path, first, "project-meeting")
        first_page = await get(api, "/inbox", params={"after": cursor, "limit": 1})
        first, = first_page["changes"]
        assert first_page["has_more"]
        assert (await api.post(f"/inbox/{first['id']}/ack", json={"status": "read"})).status_code == 200
        page = await get(api, "/inbox", params={"after": cursor, "limit": 1})
        assert page["changes"] == [] and page["has_more"]
        seen = []
        while page["has_more"]:
            page = await get(api, "/inbox", params={"after": page["cursor"], "limit": 1})
            seen.extend(page["changes"])
        assert len({change["id"] for change in seen}) == len(seen) == 2
        changed = next(change for change in seen if change["id"] == first["id"])
        assert changed["version"] == first["version"] + 1 and changed["item"]["status"] == "read"


async def test_inbox_offline_watch_delivery_while_main_runs(repos, tmp_path):
    directory = tmp_path / "first"
    directory.mkdir()
    first = await calendar_case(directory, repos, focus=["日程更新"])
    async with api_client(first.system) as api:
        main = await api.post("/tasks", headers={"Idempotency-Key": "main-in-progress"},
                              json={"goal": "Draft a note", "capability_ref": "document_draft@1"})
        assert main.status_code == 202, main.text
        main_id = main.json()["task_id"]
        lease = await first.system.tasks.claim("foreground-check", [RunLane.FOREGROUND])
        assert lease.task_id == main_id
        cursor = (await get(api, "/inbox?snapshot=true"))["cursor"]
    assert (await first.run()).status == "succeeded"
    await run_other_watch(repos, tmp_path, first, "project-meeting")
    await run_other_watch(repos, tmp_path, first, "other-meeting", silent=True)
    async with api_client(first.system) as api:
        assert (await get(api, f"/tasks/{main_id}"))["status"] == "running"
        replay = await get(api, "/inbox", params={"after": cursor})
        assert len(replay["changes"]) == 2
        assert {row["type"] for row in replay["changes"]} == {"upsert"}
        assert (await get(api, "/inbox", params={"after": replay["cursor"]}))["changes"] == []


async def test_runtime_status_terminal_failure_cancel_and_data_wait(repos, tmp_path):
    case = await calendar_case(tmp_path, repos, focus=["日程更新"])
    async with api_client(case.system) as api:
        state = (await get(api, "/runtime/status"))["subscriptions"][0]
        next_at = datetime.fromisoformat(state["next_check_at"])
        assert state["checking_task_id"] == case.task.id
        response = await api.post(f"/tasks/{case.task.id}/cancel", json={"reason": "test cancellation"})
        assert response.status_code == 200, response.text
        cancelled = await case.system.tasks.get("s1", case.task.id)
        assert cancelled.status == "cancelled", cancelled
        state = (await get(api, "/runtime/status"))["subscriptions"][0]
        assert state["checking_task_id"] is None
        assert state["recent"][0]["status"] == "cancelled"
        assert state["recent"][0]["completed_at"] == cancelled.updated_at.isoformat()
        case.clock.advance((next_at - case.clock()).total_seconds())
        await case.system.scheduler.tick()
        decisions = await repos.subscriptions.decisions("s1", case.sub.id)
        trigger = await repos.subscriptions.event("s1", decisions[-1].event_id)
        assert trigger.occurred_at == next_at

        created = await api.post("/subscriptions", json={
            "goal": "Profile a data event", "subject_ref": str(case.path), "resources": [str(case.path)],
            "capability_ref": "data_card@1", "event_filter": {"source": "dataset"},
        })
        assert created.status_code == 201, created.text
        data_sub = created.json()["id"]
        data_status = next(row for row in (await get(api, "/runtime/status"))["subscriptions"] if row["id"] == data_sub)
        assert data_status["next_check_at"] is None and data_status["next_check_reason"] == "waiting_for_data"

    failed_dir = tmp_path / "failed"
    failed_dir.mkdir()
    # Give the failed run a distinct business record within the same scope.
    change, = json.loads(FIXTURE.read_text(encoding="utf-8"))["changes"]
    bad = await calendar_case(failed_dir, repos, focus=["日程更新"], changes=[change | {"item_id": "failed"}])
    failed = await bad.run(edit=lambda proposal, _obs: proposal.update(evidence_refs=[]))
    assert failed.status == "failed", failed
    async with api_client(bad.system) as api:
        failed_status = next(row for row in (await get(api, "/runtime/status"))["subscriptions"] if row["id"] == bad.sub.id)
        assert failed_status["state"] == "failed"
        item, = failed_status["recent"]
        assert item["task_id"] == failed.id and item["status"] == "failed"
        assert item["reason"] and item["completed_at"] == failed.updated_at.isoformat()


@pytest.mark.integration
async def test_inbox_cursor_survives_independent_api(pg_dsn, tmp_path):
    from ..pg import clean

    first_db, second_db = PgRepositories.from_dsn(pg_dsn), PgRepositories.from_dsn(pg_dsn)
    try:
        await clean(first_db.engine)
        first = await calendar_case(tmp_path, first_db, focus=["日程更新"])
        async with api_client(first.system) as original:
            start = await get(original, "/inbox?snapshot=true")
            assert (await first.run()).status == "succeeded"
        second = system(tmp_path, second_db, clock=first.clock)
        async with api_client(second) as restarted:
            page = await get(restarted, "/inbox", params={"after": start["cursor"]})
            assert len(page["changes"]) == 1
            forbidden = await restarted.get("/inbox", params={"after": start["cursor"]},
                                             headers={"Authorization": "Bearer other"})
            assert forbidden.status_code == 400
    finally:
        await first_db.close()
        await second_db.close()


@pytest.mark.integration
async def test_inbox_http_two_acks_cannot_commit_out_of_order(pg_dsn, tmp_path, monkeypatch):
    from ..pg import clean

    store = PgRepositories.from_dsn(pg_dsn)
    try:
        await clean(store.engine)
        case = await two_completed_watches(store, tmp_path)
        async with api_client(case.system) as api:
            start = await get(api, "/inbox?snapshot=true")
            first, second = start["items"]
            real_append = store.events._db.append_event
            earlier_appended, release = asyncio.Event(), asyncio.Event()
            marker_seq = []

            async def held_append(conn, event):
                row = await real_append(conn, event)
                if event.source == "harness:inbox-mutation" and event.payload["type"] == "ack":
                    marker_seq.append(row.seq)
                    if event.payload["id"] == first["id"]:
                        earlier_appended.set()
                        await release.wait()
                return row

            monkeypatch.setattr(store.events._db, "append_event", held_append)
            ack_one = asyncio.create_task(api.post(f"/inbox/{first['id']}/ack", json={"status": "read"}))
            await asyncio.wait_for(earlier_appended.wait(), timeout=5)
            mid = asyncio.create_task(get(api, "/inbox", params={"after": start["cursor"]}))
            ack_two = asyncio.create_task(api.post(f"/inbox/{second['id']}/ack", json={"status": "read"}))
            try:
                await asyncio.sleep(0.1)
                assert not ack_two.done() and not mid.done()
            finally:
                release.set()
            first_ack, second_ack, middle = await asyncio.wait_for(asyncio.gather(ack_one, ack_two, mid), timeout=10)
            assert first_ack.status_code == second_ack.status_code == 200
            assert len(marker_seq) == 2 and marker_seq[0] < marker_seq[1]
            final = await get(api, "/inbox", params={"after": middle["cursor"]})
            changes = middle["changes"] + final["changes"]
            assert sorted(change["id"] for change in changes) == sorted((first["id"], second["id"]))
            assert all(change["item"]["status"] == "read" and change["version"] == 2 for change in changes)
    finally:
        await store.close()
