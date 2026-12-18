"""R8 recommendation selection through normal authenticated scheduled-task APIs."""
import asyncio
from base64 import urlsafe_b64encode
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from harness.personal.scheduled_preferences import ManualPaperPreference, paper_preferences
from harness.storage.scheduled_tasks import paper_choice
from scripts.harness.sim_pilot import LoopbackFeishu
from ..fakes import Clock
from .test_scheduled_tasks import BASE, NOW, PAPER, TestAdapter, TestPage, inputs, run_list
from .test_w4_http_ops import ApiPilot, backend, response_json  # noqa: F401
from .test_web_watch_delivery import configure


pytestmark = pytest.mark.asyncio
TARGET = "2501.00006"
PREF = {"kind": "preference", "text": "我的研究方向是持续遗忘", "summary": "研究方向"}


def candidates(*, reverse=False):
    topics = ["Retrieval", "Planning", "Survey", "Reasoning", "Dialogue", "Selective unlearning", "Audits", "Efficiency"]
    papers = [{"id": f"2501.{i:05}", "title": f"{topic} for agents", "summary": f"An evaluation of {topic}.",
               "url": f"https://arxiv.org/abs/2501.{i:05}", "published": "2030-06-30"}
              for i, topic in enumerate(topics, 1)]
    return papers[::-1] if reverse else papers


def wires(runner, *, reverse=False):
    history = []

    async def search(query, *, lookback_days, limit):
        history.append((query, lookback_days, limit))
        return candidates(reverse=reverse)[:limit]

    runner.search = search
    return history


def arrange(data, *, failure=None):
    papers = data["papers"]
    if not (data["preferences"] or data.get("only") or data.get("exclude")):
        return {p["id"]: p["title"] for p in papers}
    target = "2501.00001" if "检索" in data["preferences"] else TARGET
    prioritized = [p for p in papers if p["id"] == target] + [p for p in papers if p["id"] != target]
    picks = [{"id": p["id"], "evidence": p["title"]} for p in prioritized[:5]]
    if failure == "outside":
        picks[0]["id"] = "wrong-id"
    elif failure == "duplicate":
        picks[1] = picks[0]
    elif failure == "unsupported":
        picks[0]["evidence"] = "Imaginary outstanding findings"
    return {"picks": picks}


class PapersModel(TestAdapter):
    def __init__(self, failure=None):
        super().__init__()
        self.failure = failure

    async def complete_text(self, system, user, *, max_output_tokens):
        data = json.loads(user)
        self.calls.append((system, data, max_output_tokens))
        if self.failure == "timeout":
            raise TimeoutError
        return json.dumps(arrange(data, failure=self.failure), ensure_ascii=False)


@pytest.fixture
def paper_endpoint():
    calls = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            model = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = json.loads(model["messages"][-1]["content"])
            calls.append(model)
            body = json.dumps({"id": "papers-fixture", "object": "chat.completion", "created": 1, "model": "paper-fixture",
                               "choices": [{"index": 0, "finish_reason": "stop", "message": {
                                   "role": "assistant", "content": json.dumps(arrange(data))}}],
                               "usage": {"prompt_tokens": 117, "completion_tokens": 31, "total_tokens": 148}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            thread.join()


def ids(row):
    return [item["id"] for item in row["sources"]]


@pytest.mark.parametrize("reverse", [False, True])
async def test_semantic_prefilter_uses_eight_candidates_once_and_keeps_the_unshown(backend, tmp_path, paper_endpoint, reverse):
    url, calls = paper_endpoint
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        pilot.config = replace(pilot.config, actor_model_key=urlsafe_b64encode(b"test-material-32-bytes-for-vault").decode(),
                               actor_model_test_endpoint=url)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/me/model/profiles", json={"name": "test", "base_url": url,
                "model": "paper-fixture", "api_key": "fixture-scheduled-paper-fixture"}))
            await response_json(api.post("/memories", json=PREF))
            runner = pilot.system.scheduler.scheduled_tasks
            history = wires(runner, reverse=reverse)
            rule = await response_json(api.post(BASE, json=PAPER))
            await asyncio.gather(runner.tick(), runner.tick())
            first, = (await run_list(api, rule["id"]))["items"]
            assert ids(first)[0] == TARGET and len(ids(first)) == 5
            assert "Selective unlearning" in first["summary"] and all("_paper" not in row for row in first["sources"])
            assert len(calls) == 1 and calls[0]["max_tokens"] == 420
            payload = json.loads(calls[0]["messages"][-1]["content"])
            assert payload["preferences"] == ["持续遗忘"] and len(payload["papers"]) == 8
            async with runner.store.store.transaction() as tx:
                row = await tx.get("scheduled_runs", first["id"])
                audit = paper_choice(row)
                usage = audit["provider_usage"]
                assert usage["status"] == "observed"
                assert usage["fields"]["prompt_tokens"]["value"] == 117
                assert usage["fields"]["completion_tokens"]["value"] == 31
                assert audit["input_chars"] <= 3800 and audit["model_requests"] == 1
            clock.advance(901)
            await runner.tick()
            second, first = (await run_list(api, rule["id"]))["items"]
            assert set(ids(second)) == {p["id"] for p in candidates()} - set(ids(first))
            assert len(calls) == 2 and history == [("long term memory", 3, 8)] * 2
            assert not peer.requests


@pytest.mark.parametrize("mode", ["off", "memory-off", "cold", "third-party"])
async def test_preference_boundaries_preserve_current_topic_and_ground_legacy_mapping(backend, tmp_path, mode):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            definition = dict(PAPER)
            if mode != "cold":
                await response_json(api.post("/memories", json=PREF))
            if mode == "off":
                definition["use_preferences"] = False
            if mode == "memory-off":
                await response_json(api.patch("/me", json={"use_memory": False}))
            if mode == "third-party":
                definition["instruction"] = "给同事查长期记忆论文。"
                await response_json(api.patch("/me", json={"nickname": "Alex"}))
                await response_json(api.patch("/me", headers={"Authorization": "Bearer peer"}, json={"nickname": "Alex"}))
            adapter = PapersModel()
            runner = inputs(pilot, TestPage(), adapter)
            history = wires(runner)
            rule = await response_json(api.post(BASE, json=definition))
            await runner.tick()
            row, = (await run_list(api, rule["id"]))["items"]
            assert ids(row) == [p["id"] for p in candidates()[:5]]
            assert len(adapter.calls) == 1 and adapter.calls[0][1]["preferences"] == []
            assert "标题或摘要提到「Retrieval for agents」" in row["summary"]
            assert TARGET not in json.dumps(adapter.calls[0][1])
            assert history == [("long term memory", 3, 8)] and not peer.requests


@pytest.mark.parametrize("failure", ["outside", "duplicate", "unsupported", "timeout"])
async def test_faulty_model_falls_back_once_with_explicit_exclusion(backend, tmp_path, failure):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/memories", json=PREF | {"text": "关注持续遗忘方向的论文；排除 Survey 论文"}))
            adapter = PapersModel(failure)
            runner = inputs(pilot, TestPage(), adapter)
            wires(runner)
            rule = await response_json(api.post(BASE, json=PAPER))
            await runner.tick()
            row, = (await run_list(api, rule["id"]))["items"]
            expected = [p["id"] for p in candidates() if "Survey" not in p["title"]][:5]
            assert len(adapter.calls) == 1 and ids(row) == expected
            assert "Imaginary" not in row["summary"] and "标题或摘要" not in row["summary"] and not peer.requests


async def test_revised_preference_fences_delayed_web_and_feishu_then_releases_unselected(backend, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            saved = await response_json(api.post("/memories", json=PREF))
            runner = inputs(pilot, TestPage(), PapersModel())
            wires(runner)
            rule = await response_json(api.post(BASE, json=PAPER | {
                "delivery": {"web": True, "feishu": True, "send_local_time": "08:20"}
            }))
            await runner.tick()
            row, = (await run_list(api, rule["id"]))["items"]
            assert not row["sources"] and row["delivery"]["web"] == "scheduled"
            async with runner.store.store.transaction() as tx:
                assert (await tx.get("scheduled_rules", rule["id"]))["seen"] == []
            revision = await response_json(api.post(f"/memories/{saved['id']}/revise", json={
                "text": "研究方向是检索", "summary": "研究方向", "tags": []
            }))
            clock.advance(601)
            await runner.tick()
            suppressed, = (await run_list(api, rule["id"]))["items"]
            assert not suppressed["sources"] and suppressed["delivery"] == {"web": "suppressed", "feishu": "suppressed"}
            assert not peer.requests
            await response_json(api.post(f"/memories/{revision['id']}/forget"))
            await response_json(api.patch(f"{BASE}/{rule['id']}", json={"delivery": PAPER["delivery"]}))
            clock.advance(300)
            await runner.tick()
            latest = (await run_list(api, rule["id"]))["items"][0]
            assert ids(latest) == [p["id"] for p in candidates()[:5]] and not peer.requests


async def test_one_time_instruction_does_not_change_saved_research_direction():
    values = ["我的研究方向是持续遗忘"]
    temporary = "仅本次优先检索"
    assert paper_preferences(values, instruction=temporary, once=True).preferred == ("检索",)
    assert paper_preferences(values, instruction=temporary, once=False).preferred == ("持续遗忘",)
    assert paper_preferences(values, instruction="日常论文检索", once=False).preferred == ("持续遗忘",)


async def test_identical_recreated_memory_does_not_reauthorize_old_delivery():
    first = ManualPaperPreference(PREF["text"], "first-record@1")
    replacement = ManualPaperPreference(PREF["text"], "replacement-record@1")
    old = paper_preferences([first], instruction="日常论文检索", once=False)
    new = paper_preferences([replacement], instruction="日常论文检索", once=False)
    assert old.preferred == new.preferred
    assert old.digest != new.digest


async def test_negative_research_preference_is_not_promoted():
    result = paper_preferences(["我不喜欢综述论文，也关注检索评估论文"], instruction="日常论文", once=False)
    assert result.preferred == ("检索评估",)
    assert result.excluded == ("综述",)


async def test_one_time_override_then_revised_preference_uses_current_saved_direction(backend, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            saved = await response_json(api.post("/memories", json=PREF))
            adapter = PapersModel()
            runner = inputs(pilot, TestPage(), adapter)
            wires(runner, reverse=True)
            temporary = await response_json(api.post(BASE, json=PAPER | {
                "instruction": "仅本次优先检索",
                "schedule": {"kind": "once", "timezone": "UTC", "at": (clock() + timedelta(minutes=5)).isoformat()}
            }))
            clock.advance(301)
            await runner.tick()
            result, = (await run_list(api, temporary["id"]))["items"]
            assert ids(result)[0] == "2501.00001"
            assert (await response_json(api.get(f"/memories/{saved['id']}")))["text"] == PREF["text"]
            await response_json(api.post(f"/memories/{saved['id']}/revise", json={
                "text": "研究方向是检索", "summary": "研究方向", "tags": []
            }))
            default = await response_json(api.post(BASE, json=PAPER))
            await runner.tick()
            result, = (await run_list(api, default["id"]))["items"]
            assert ids(result)[0] == "2501.00001"
            assert [call[1]["preferences"] for call in adapter.calls] == [["检索"], ["检索"]]
            assert not peer.requests


@pytest.mark.parametrize("update", ["memory-off", "rule-paused"])
async def test_preference_or_rule_changes_while_ranker_is_running(backend, tmp_path, update):
    ready, released = asyncio.Event(), asyncio.Event()

    class WaitingModel(PapersModel):
        async def complete_text(self, system, user, *, max_output_tokens):
            ready.set()
            await released.wait()
            return await super().complete_text(system, user, max_output_tokens=max_output_tokens)

    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/memories", json=PREF))
            model = WaitingModel()
            runner = inputs(pilot, TestPage(), model)
            wires(runner)
            rule = await response_json(api.post(BASE, json=PAPER))
            in_progress = asyncio.create_task(runner.tick())
            try:
                await asyncio.wait_for(ready.wait(), 5)
                if update == "memory-off":
                    await response_json(api.patch("/me", json={"use_memory": False}))
                else:
                    await response_json(api.patch(f"{BASE}/{rule['id']}", json={"paused": True}))
            finally:
                released.set()
                await in_progress
            rows = (await run_list(api, rule["id"]))["items"]
            if update == "rule-paused":
                assert not rows
            else:
                row, = rows
                assert ids(row) == [p["id"] for p in candidates()[:5]]
                assert "标题或摘要提到" not in row["summary"]
            assert len(model.calls) == 1 and not peer.requests
