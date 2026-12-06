"""The UI-facing Inbox synchronizes the authorized view on both stores."""
import asyncio

import pytest

from harness.contracts import Event, EventType
from harness.storage.postgres import PgRepositories

from ..unit.test_repositories import repos
from ..watch_kit import calendar_case
from .test_delivery_feedback import api_client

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


@pytest.mark.integration
async def test_inbox_http_watermark_waits_for_earlier_commit(pg_dsn, tmp_path):
    from ..pg import clean

    store = PgRepositories.from_dsn(pg_dsn)
    try:
        await clean(store.engine)
        case = await calendar_case(tmp_path, store, focus=["日程更新"])
        async with api_client(case.system) as api:
            start = await get(api, "/inbox?snapshot=true")
            async with store.engine.begin() as conn:
                earlier = await store.events._db.append_event(
                    conn, Event(scope_id="s1", type=EventType.TASK_CREATED)
                )
                poll = asyncio.create_task(get(api, "/inbox", params={"after": start["cursor"]}))
                await asyncio.sleep(0.1)
                assert not poll.done()
            await asyncio.wait_for(poll, timeout=5)
            assert (await case.run()).status == "succeeded"
            page = await get(api, "/inbox", params={"after": start["cursor"]})
            assert len(page["changes"]) == 1
            assert (await store.events.list("s1", after_seq=earlier.seq))
    finally:
        await store.close()
