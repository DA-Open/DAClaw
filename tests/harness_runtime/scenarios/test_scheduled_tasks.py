"""Check scheduled definitions and outbox behavior via the authenticated HTTP routes."""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

import pytest

from harness.contracts import Actor, InvalidTransition, ReconcileResult
from harness.personal.web_page import PageSnapshot
from harness.storage.scheduled_tasks import Schedule, first_due, next_due
from scripts.harness.sim_pilot import LoopbackFeishu
from ..fakes import Clock
from .test_w4_http_ops import ACTOR, RECIPIENT, ApiPilot, backend, response_json  # noqa: F401
from .test_web_watch_delivery import configure


BASE = "/me/scheduled-tasks"
URL = "https://example.org/releases"
WEB = {"name": "网页公告", "instruction": f"请检查 {URL} 更新", "kind": "web_change", "source": {"url": URL},
       "schedule": {"kind": "interval", "timezone": "Asia/Shanghai", "interval_minutes": 15},
       "delivery": {"web": True, "feishu": True}}
PAPER = {"name": "论文简讯", "instruction": "查长期记忆论文", "kind": "paper_search",
         "source": {"query": "long term memory", "lookback_days": 3},
         "schedule": WEB["schedule"], "delivery": {"web": True, "feishu": False}, "use_preferences": True}
NOW = datetime(2030, 7, 1, 0, 10, tzinfo=timezone.utc)
OWNER = Actor(**ACTOR)
PEER = {"Authorization": "Bearer peer"}


class TestAdapter:
    __test__ = False

    def __init__(self):
        self.selected = None
        self.calls = []
        self.result = {}
        self.removed = {"removed"}

    async def adapter_for(self, actor, profile_id=None):
        self.selected = (actor.actor_id, profile_id)
        if profile_id in self.removed:
            raise InvalidTransition("此配置已不存在，请选择其他个人模型。")
        return self

    async def complete_text(self, system, user, *, max_output_tokens):
        self.calls.append((system, json.loads(user), max_output_tokens))
        return json.dumps(self.result, ensure_ascii=False)


class TestPage:
    __test__ = False

    def __init__(self):
        self.text = "周一发布"
        self.calls = []
        self.error = False

    async def read(self, url):
        self.calls.append(url)
        if self.error:
            raise ConnectionError("temporary test transport outage")
        return PageSnapshot("版本公告", self.text, sha256(self.text.encode()).hexdigest())


def inputs(pilot, page, adapter=None):
    runner = pilot.system.scheduler.scheduled_tasks
    runner.models = adapter or TestAdapter()
    runner.reader = page.read
    return runner


async def run_list(api, task_id, **params):
    return await response_json(api.get(f"{BASE}/{task_id}/runs", params=params))


@pytest.mark.asyncio
async def test_general_scheduled_search_records_sources_and_suppresses_repeats(backend, tmp_path):
    clock = Clock(NOW)
    page = TestPage()
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            adapter = TestAdapter()
            runner = inputs(pilot, page, adapter)
            topic = "自行车链条保养"
            adapter.result = {"kind": "web_search", "name": topic, "source": {"query": topic}}
            planned = await response_json(api.post(f"{BASE}/preview", json={
                "instruction": "每十五分钟查一下" + topic,
                "schedule": WEB["schedule"], "delivery": {"web": True, "feishu": False},
            }))
            spec = planned["spec"]
            assert spec["kind"] == "web_search" and spec["source"]["query"] == topic
            row = await response_json(api.post(BASE, json=spec))
            attempts = iter(("found", "found", "empty", "offline"))
            link = "https://example.org/bicycle"

            async def search(query, *, limit):
                assert query == topic and limit == 4
                mode = next(attempts)
                if mode == "offline":
                    raise ConnectionError("temporary upstream failure")
                results = [{"url": link, "title": "保养手册", "snippet": "洁净并擦干"}] if mode == "found" else []
                return {"provider": "test", "results": results}

            runner.web_search = search
            adapter.result = {"summary": "保养手册建议清洁后擦干。"}
            for expected in ("searched", "unchanged", "no_results", "error"):
                await runner.tick()
                latest = (await run_list(api, row["id"]))["items"][0]
                assert latest["status"] == expected
                assert bool(latest["message_id"]) == (expected == "searched")
                if expected == "searched":
                    assert latest["sources"][0]["url"] == link
                    assert latest["delivery"] == {"web": "recorded", "feishu": "not_requested"}
                clock.advance(901)
            assert page.calls == [link] and not peer.messages
            assert len(await pilot.system.scheduled_tasks.notices(OWNER)) == 1


@pytest.mark.asyncio
async def test_once_captures_baseline_then_completes_at_due_time_after_restart(backend, tmp_path):
    clock = Clock(NOW)
    page = TestPage()
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        due = NOW + timedelta(minutes=30)
        spec = WEB | {"schedule": {"kind": "once", "timezone": "Asia/Shanghai", "at": due.isoformat()},
                      "delivery": {"web": True, "feishu": True}, "model_profile_id": "selected-a"}
        async with pilot.running(schedule=False) as api:
            adapter = TestAdapter()
            adapter.result = {"name": WEB["name"], "kind": "web_change", "source": WEB["source"]}
            runner = inputs(pilot, page, adapter)
            display = await response_json(api.post(f"{BASE}/preview", json={
                key: spec[key] for key in ("instruction", "schedule", "delivery", "model_profile_id")}))
            assert not display["needs_clarification"] and display["spec"]["source"]["url"] == URL
            assert adapter.selected == (OWNER.actor_id, "selected-a")
            row = await response_json(api.post(BASE, json=display["spec"]))
            assert datetime.fromisoformat(row["next_run_at"]) == due
            assert page.calls == [URL]
            await runner.tick()
            assert not (await run_list(api, row["id"]))["items"]
            assert not peer.messages
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, page)
            runner.web_origin = "https://dara-qa.example.org"
            page.text = "周四发布"
            clock.advance(1801)
            await asyncio.gather(runner.tick(), runner.tick())
            last, = (await run_list(api, row["id"]))["items"]
            assert last["status"] == "changed" and "周四发布" in last["summary"]
            assert last["message_id"] == last["id"] and last["delivery"] == {"web": "recorded", "feishu": "succeeded"}
            assert peer.messages[0]["receive_id"] == RECIPIENT.partition(":")[2]
            assert last["message_id"] in peer.messages[0]["content"]
            assert (await response_json(api.get(BASE)))["items"][0]["status"] == "completed"
            assert (await api.get(f"{BASE}/{row['id']}/runs", headers=PEER)).status_code == 404
            assert (await api.patch(f"{BASE}/{row['id']}", headers=PEER, json={"paused": True})).status_code == 404
            clock.advance(901)
            await runner.tick()
            assert len(peer.messages) == len((await run_list(api, row["id"]))["items"]) == 1


@pytest.mark.asyncio
async def test_interval_digest_links_actual_runs_and_paginates(backend, tmp_path):
    clock = Clock(NOW)
    page = TestPage()
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, page)
            row = await response_json(api.post(BASE, json=WEB | {"delivery": WEB["delivery"] | {"send_local_time": "09:00"}}))
            await runner.tick()  # 08:10, baseline.
            for body in ("周二发布", "周三发布"):
                clock.advance(901)
                page.text = body
                await runner.tick()
            listing = await run_list(api, row["id"], limit=1)
            assert listing["items"][0]["message_id"] is None and listing["items"][0]["delivery"]["web"] == "scheduled"
            assert not peer.messages and not await pilot.system.scheduled_tasks.notices(OWNER)
            clock.advance(1200)
            await runner.tick()
            assert len(peer.messages) == 1
            notice, = await pilot.system.scheduled_tasks.notices(OWNER)
            assert notice["notice_count"] == 2 and "周三发布" in notice["notice_summary"]
            history = (await run_list(api, row["id"]))["items"]
            assert sum(r["message_id"] == notice["id"] for r in history) == 2
            second_page = await run_list(api, row["id"], limit=1, before=listing["next_before"])
            assert second_page["items"][0]["summary"] != listing["items"][0]["summary"]
            await response_json(api.delete(f"{BASE}/{row['id']}"))
            assert not await pilot.system.scheduled_tasks.notices(OWNER)
            assert (await api.get(f"{BASE}/{row['id']}/runs")).status_code == 404


@pytest.mark.asyncio
async def test_pausing_fences_inflight_fetch_and_retry_reuses_delivery_id(backend, tmp_path):
    clock = Clock(NOW)
    page = TestPage()
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, page)
            row = await response_json(api.post(BASE, json=WEB))
            endpoint = f"{BASE}/{row['id']}"
            started, release = asyncio.Event(), asyncio.Event()

            async def held(url):
                started.set()
                await release.wait()
                return await page.read(url)

            runner.reader = held
            running = asyncio.create_task(runner.tick())
            await asyncio.wait_for(started.wait(), timeout=3)
            await response_json(api.patch(endpoint, json={"paused": True}))
            release.set()
            await asyncio.wait_for(running, timeout=3)
            assert not (await run_list(api, row["id"]))["items"]
            await response_json(api.patch(endpoint, json={"paused": False}))
            runner.reader = page.read
            await runner.tick()
            assert (await run_list(api, row["id"]))["items"][0]["status"] == "baseline"
            page.text = "周二发布"
            sent = []

            async def send(action_id, args, created, *, before_send, reconciling):
                sent.append(action_id)
                if reconciling:
                    await response_json(api.patch(endpoint, json={"paused": True}))
                    assert not await before_send()
                    return ReconcileResult(status="unsupported")
                assert await before_send()
                return ReconcileResult(status="unknown")

            pilot.system.dispatcher.connector._send = send
            clock.advance(901)
            await runner.tick()
            newest = (await run_list(api, row["id"]))["items"][0]
            assert newest["delivery"] == {"web": "recorded", "feishu": "unknown"}
            clock.advance(61)
            await runner.tick()
            assert len(sent) == 2 and sent[0] == sent[1]
            assert (await run_list(api, row["id"]))["items"][0]["delivery"] == newest["delivery"]
            assert len(await pilot.system.scheduled_tasks.notices(OWNER)) == 1
            assert not peer.messages


@pytest.mark.asyncio
async def test_papers_confirmed_option_queries_deduplicates_and_exposes_repair(backend, tmp_path):
    clock = Clock(NOW)
    page = TestPage()
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            adapter = TestAdapter()
            runner = inputs(pilot, page, adapter)
            read = []
            prefs = []

            async def search(query, *, lookback_days, limit):
                read.append((query, lookback_days, limit))
                paper = {"id": "2501.00010", "title": "Long-running agents", "summary": "针对长会话的评估包含跨轮对照。",
                         "url": "https://arxiv.org/abs/2501.00010", "published": "2030-06-30"}
                return [paper, paper]

            async def preferences(actor):
                prefs.append(actor.actor_id)
                return ["关注长会话的评估方法"]

            runner.search, runner.preferences = search, preferences
            adapter.result = {"2501.00010": "包含跨轮对照", "unknown-paper": "不可出现"}
            row = await response_json(api.post(BASE, json=PAPER | {"model_profile_id": "selected-test"}))
            await runner.tick()
            newest, = (await run_list(api, row["id"]))["items"]
            assert len(newest["sources"]) == 1 and "包含跨轮对照" in newest["summary"] and "不可出现" not in newest["summary"]
            assert read == [("long term memory", 3, 8)]
            assert set(prefs) == {OWNER.actor_id} and adapter.calls[0][1]["preferences"] == ["长会话的评估"]
            assert len(adapter.calls) == 1 and len(adapter.calls[0][1]["papers"]) == 1
            clock.advance(901)
            await runner.tick()
            assert (await run_list(api, row["id"]))["items"][0]["status"] == "unchanged"
            assert len(adapter.calls) == 1
            assert not peer.messages
            assert (await api.patch(f"{BASE}/{row['id']}", json={"model_profile_id": "removed"})).status_code == 409
            adapter.removed.add("selected-test")
            clock.advance(901)
            await runner.tick()
            latest = (await run_list(api, row["id"]))["items"][0]
            assert latest["status"] == "error" and "配置已不存在" in latest["summary"]
            assert len(read) == 2


def test_fixed_time_schedules_keep_wall_clock_and_handle_missing_dst_hour():
    tz = "America/New_York"
    now = datetime(2030, 3, 10, 0, 0, tzinfo=timezone.utc)
    daily = Schedule(kind="daily", timezone=tz, local_time="02:30")
    sunday = Schedule(kind="weekly", timezone=tz, local_time="02:30", weekday=7)
    assert first_due(daily, now) == datetime(2030, 3, 11, 6, 30, tzinfo=timezone.utc)
    assert first_due(sunday, now) == datetime(2030, 3, 17, 6, 30, tzinfo=timezone.utc)
    interval = Schedule(kind="interval", timezone="Asia/Shanghai", interval_minutes=15)
    assert next_due(interval, NOW + timedelta(minutes=40), NOW) == NOW + timedelta(minutes=45)
