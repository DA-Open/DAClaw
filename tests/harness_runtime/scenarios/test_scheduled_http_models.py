"""Normal authentication and real HTTP transports for scheduled model selection and delivery."""
from base64 import urlsafe_b64encode
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from harness.personal.web_page import PageSnapshot
from scripts.harness.sim_pilot import LoopbackFeishu
from ..fakes import Clock
from .test_w4_http_ops import ApiPilot, backend, eventually, response_json  # noqa: F401
from .test_web_watch_delivery import configure


pytestmark = pytest.mark.asyncio
BASE = "/me/scheduled-tasks"
URL = "https://example.org/releases"


@pytest.fixture
def selected_model_service():
    calls = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = request["model"]
            key_matches = self.headers["Authorization"] == f"Bearer fixture-scheduled-{model}"
            data = json.loads(request["messages"][-1]["content"])
            operation = "recommend" if "papers" in data else "compile"
            calls.append((self.path, model, key_matches, operation))
            if operation == "recommend":
                result = {paper["id"]: "研究模型如何回读历史信息" for paper in data["papers"]}
            elif URL in data["instruction"]:
                result = {"name": "公开公告", "kind": "web_change", "source": {"url": URL}}
            else:
                result = {"name": "记忆论文", "kind": "paper_search",
                          "source": {"query": "agent memory", "lookback_days": 7}}
            body = json.dumps({"id": "scheduled-fixture", "object": "chat.completion", "created": 1, "model": model,
                               "choices": [{"index": 0, "message": {"role": "assistant",
                                            "content": json.dumps(result, ensure_ascii=False)}, "finish_reason": "stop"}]}).encode()
            self.send_response(200 if key_matches else 401)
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


async def test_scheduled_jobs_use_selected_model_and_reopen_the_feishu_message(backend, selected_model_service, tmp_path):
    endpoint, model_calls = selected_model_service
    clock = Clock(datetime(2030, 4, 1, 1, 0, tzinfo=timezone.utc))
    headline = "Release moves from Monday to Tuesday"

    async def read(url):
        assert url == URL
        return PageSnapshot("Release", headline, sha256(headline.encode()).hexdigest())

    async def search(query, *, lookback_days, limit):
        assert query == "agent memory" and lookback_days == 7 and limit <= 10
        return [{"id": "arxiv:2401.12345", "title": "Synthetic retrieval study",
                 "url": "https://arxiv.org/abs/2401.12345", "published": clock().isoformat(),
                 "summary": "An isolated search result."}]

    with LoopbackFeishu().serve() as feishu:
        pilot = ApiPilot(tmp_path, feishu, backend, runtime_clock=clock)
        pilot.config = replace(pilot.config,
            actor_model_key=urlsafe_b64encode(b"test-material-32-bytes-for-vault").decode(),
            actor_model_test_endpoint=endpoint, public_web_origin="https://dara.example.test")
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            ids = {}
            for model in ("a", "b"):
                result = await response_json(api.post("/me/model/profiles", json={
                    "name": model, "base_url": endpoint, "model": model, "api_key": f"fixture-scheduled-{model}"}))
                ids[model] = next(row["id"] for row in result["items"] if row["model"] == model)
            web = await response_json(api.post(BASE + "/preview", json={
                "instruction": f"帮我盯一下这个公告，变更时通知我。{URL}",
                "schedule": {"kind": "interval", "timezone": "Asia/Shanghai", "interval_minutes": 15},
                "delivery": {"web": True, "feishu": True}}))
            paper = await response_json(api.post(BASE + "/preview", json={
                "instruction": "找最近一周关于 agent memory 的论文。",
                "schedule": {"kind": "once", "timezone": "Asia/Shanghai",
                             "at": (clock() + timedelta(minutes=15)).isoformat()},
                "delivery": {"web": True, "feishu": False}, "model_profile_id": ids["b"]}))
            assert web["spec"]["kind"] == "web_change" and paper["spec"]["kind"] == "paper_search"
            web_rule = await response_json(api.post(BASE, json=web["spec"]))
            paper_rule = await response_json(api.post(BASE, json=paper["spec"]))
            pilot.system.scheduler.scheduled_tasks.reader = read
            await pilot.system.scheduler.scheduled_tasks.tick()
            assert not feishu.messages

        async with pilot.running() as api:
            pilot.system.scheduler.scheduled_tasks.reader = read
            pilot.system.scheduler.scheduled_tasks.search = search
            headline = "Release moves from Tuesday to Wednesday"
            clock.advance(901)

            async def sent():
                return len(feishu.messages)

            await eventually(sent)
            web_runs = (await response_json(api.get(f"{BASE}/{web_rule['id']}/runs")))["items"]
            async def paper_runs():
                return (await response_json(api.get(f"{BASE}/{paper_rule['id']}/runs")))["items"]

            reports = await eventually(paper_runs)
            assert reports[0]["sources"][0]["url"] == "https://arxiv.org/abs/2401.12345"
            anchor = web_runs[0]["message_id"]
            assert anchor and anchor == web_runs[0]["id"]
            assert f"https://dara.example.test/chat/dara?message={anchor}" in feishu.messages[0]["content"]
            cid = (await response_json(api.get("/conversations/dara")))["id"]
            payload = await response_json(api.get(f"/conversations/{cid}/messages", params={"around": anchor, "limit": 5}))
            assert any(item["id"] == anchor for item in payload["items"])
            listing = (await response_json(api.get(BASE)))["items"]
            assert next(row for row in listing if row["id"] == paper_rule["id"])["status"] == "completed"
            history = await response_json(api.get("/me/feishu/deliveries"))
            assert any(row["id"] == anchor and row["status"] == "succeeded" for row in history["items"])
            assert (await api.get(f"{BASE}/{web_rule['id']}/runs", headers={"Authorization": "Bearer peer"})).status_code == 404
            assert [(model, action) for _, model, key, action in model_calls if key] == [
                ("a", "compile"), ("b", "compile"), ("b", "recommend")]
