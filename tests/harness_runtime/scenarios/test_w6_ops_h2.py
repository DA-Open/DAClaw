"""The UI-facing Inbox synchronizes the authorized view on both stores."""
import asyncio
import json
from dataclasses import replace

import pytest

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



async def run_second_watch(repos, tmp_path, first):
    directory = tmp_path / "two"
    directory.mkdir()
    change, = json.loads(FIXTURE.read_text(encoding="utf-8"))["changes"]
    second = await calendar_case(directory, repos, focus=["日程更新"],
                                 changes=[change | {"item_id": "project-meeting"}])
    assert (await second.run()).status == "succeeded"
    for role, grant in first.system.policy.users["s1"].items():
        first.system.policy.users["s1"][role] = replace(grant, paths=(str(tmp_path),))


async def two_completed_watches(repos, tmp_path):
    directory = tmp_path / "one"
    directory.mkdir()
    first = await calendar_case(directory, repos, focus=["日程更新"])
    assert (await first.run()).status == "succeeded"
    await run_second_watch(repos, tmp_path, first)
    return first


async def test_inbox_crosses_obsolete_events_at_page_boundary(repos, tmp_path):
    (tmp_path / "one").mkdir()
    # Keep one API instance for the entire read/write flow for this pagination
    # regression. A separate test exercises restart.
    first = await calendar_case(tmp_path / "one", repos, focus=["日程更新"])
    async with api_client(first.system) as api:
        cursor = (await get(api, "/inbox?snapshot=true"))["cursor"]
        assert (await first.run()).status == "succeeded"
        await run_second_watch(repos, tmp_path, first)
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
