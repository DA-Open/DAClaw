"""Normal HTTP entry points with the real scheduler and worker loops."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import socket

import httpx
import pytest
from uvicorn import Config, Server

from harness.api import TokenAuth, create_app, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import RunLane, utcnow
from harness.runtime.models import result_step, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.storage.postgres import PgRepositories
from scripts.harness.sim_pilot import LoopbackFeishu

from ..int1_kit import ANALYSIS_ACCEPTANCE, PilotScript, sales_csv
from ..pg import clean
from ..watch_kit import observation
from .test_p2_acceptance import submit_watch

pytestmark = pytest.mark.asyncio
ACTOR = {"scope_id": "w4-ledger", "actor_id": "w4-owner"}
TOKEN = "w4-local-api"
RECIPIENT = "open_id:w4-loopback"
BUSINESS_NOW = datetime(2031, 2, 12, 12, tzinfo=timezone.utc)
QUESTION = "统计当前结算台账所有行的 net 合计。"
SQL = "SELECT sum(net) AS settled_net FROM settlements"


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.integration)])
def backend(request):
    if request.param == "memory":
        return "", InMemoryRepositories()
    return request.getfixturevalue("pg_dsn"), None


async def eventually(read, ready=bool, *, timeout=8):
    async with asyncio.timeout(timeout):
        while True:
            result = await read()
            if ready(result):
                return result
            await asyncio.sleep(0.03)


async def response_json(request):
    return (await request).raise_for_status().json()


class ApiPilot:
    def __init__(self, root, peer, backend, *, model=None, clock=lambda: BUSINESS_NOW, runtime_clock=utcnow):
        self.dsn, self.memory = backend
        self.root = root
        self.path = root / "settlements.csv"
        self.path.write_bytes(sales_csv(1))
        self.clock = clock
        self.runtime_clock = runtime_clock
        self.script = PilotScript()
        self.model = self.script.model if model is None else model
        self.config = HarnessConfig.from_env({
            "DARAOS_HARNESS_DATABASE_DSN": self.dsn,
            "DARAOS_HARNESS_ARTIFACT_ROOT": str(root / "artifacts"),
            "DARAOS_HARNESS_DATA_VERSION_ROOT": str(root / "versions"),
            "DARAOS_HARNESS_FEISHU_BASE_URL": peer.base_url,
            "DARAOS_HARNESS_FEISHU_APP_ID_ENV": peer.app_id_env,
            "DARAOS_HARNESS_FEISHU_APP_SECRET_ENV": peer.app_secret_env,
            "DARAOS_HARNESS_FEISHU_ALLOWED_RECIPIENTS": RECIPIENT,
            "DARAOS_HARNESS_FEISHU_AUTO_DISPATCH": "1",
        })
        paths = [str(self.path), str(root / "versions")]
        self.policy = {"users": {ACTOR["scope_id"]: {
            "main": {"paths": paths},
            "proactive": {"paths": paths, "recipients": [RECIPIENT]},
        }}}

    async def reset_database(self):
        if self.dsn:
            storage = PgRepositories.from_dsn(self.dsn)
            try:
                await clean(storage.engine)
            finally:
                await storage.close()

    @asynccontextmanager
    async def running(self, *, schedule=True):
        system = build_system(self.config, self.model, repos=self.memory, policy_spec=self.policy,
                              clock=self.clock, system_clock=self.runtime_clock)
        self.system = system
        auth = TokenAuth(self.policy.get("tokens", [{"sha256": token_digest(TOKEN), **ACTOR}]))
        server = Server(Config(create_app(system, auth), log_config=None, access_log=False, lifespan="off"))
        stop = asyncio.Event()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            async with system.lifespan():
                serving = asyncio.create_task(server.serve(sockets=[listener]))
                scheduler = asyncio.create_task(system.scheduler.run_forever(stop=stop, interval=0.04)) if schedule else None
                worker = asyncio.create_task(system.worker(lanes=(RunLane.FOREGROUND, RunLane.BACKGROUND))
                                             .run_forever(stop=stop, idle_sleep_sec=0.04))
                try:
                    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                                                 headers={"Authorization": f"Bearer {TOKEN}"}) as api:
                        async def started():
                            if serving.done():
                                await serving
                                raise RuntimeError("HTTP server exited before startup")
                            return server.started

                        await eventually(started)
                        yield api
                finally:
                    server.should_exit = True
                    stop.set()
                    loops = (serving, worker, scheduler) if schedule else (serving, worker)
                    await asyncio.wait_for(asyncio.gather(*loops), timeout=5)

    async def upload(self, api, key, data):
        return await response_json(api.put("/datasets/versions", params={"source_path": str(self.path)},
                                           headers={"Idempotency-Key": key}, content=data))

    async def wait_task(self, api, task_id):
        task = await eventually(
            lambda: response_json(api.get(f"/tasks/{task_id}")),
            lambda row: row["status"] in {"succeeded", "failed", "waiting", "cancelled"},
        )
        return task

    async def task(self, api, key, *, goal=QUESTION, limits=None):
        body = {"goal": goal, "capability_ref": "data_analysis@2",
                "input_refs": [f"file:{self.path}"], "acceptance": ANALYSIS_ACCEPTANCE.model_dump(mode="json")}
        if limits is not None:
            body["limits"] = limits
        response = await response_json(api.post("/tasks", headers={"Idempotency-Key": key}, json=body))
        return await self.wait_task(api, response["task_id"])

    async def baseline(self, api, main_id):
        async def current():
            listing = await response_json(api.get("/memories", params={"kind": "analysis"}))
            return next((row for row in listing["items"] if row["source_ref"] == f"task:{main_id}"), None)

        record = await eventually(current)
        body = await response_json(api.get(f"/artifacts/{record['content_ref']}"))
        return f"memory:{record['id']}@{record['version']}", body

    async def subscribe(self, api, baseline, *, column="settled_net", quiet_hours=(0, 0)):
        candidates = await response_json(api.get("/subscriptions/watch-candidates", params={"baseline_ref": baseline}))
        picked, = [candidate for candidate in candidates if column in candidate["numeric_columns"]]
        return await response_json(api.post("/subscriptions", json={
            "goal": "留意已确认结算净额", "subject_ref": str(self.path), "resources": [str(self.path)],
            "event_filter": {"kind": "source_changed"}, "capability_ref": "analysis_watch@1", "baseline_ref": baseline,
            "watch": {"query_index": picked["query_index"], "column": column, "min_relative_change": 0.05},
            "delivery_mode": "notify", "quiet_hours": quiet_hours,
        }))

    async def verified_watch(self, api, upload, expected):
        queued, = upload["tasks"]
        task = await self.wait_task(api, queued["task_id"])
        assert task["status"] == "succeeded", task["error"]
        trace = await response_json(api.get(f"/tasks/{task['task_id']}/trace"))
        assert any(step["type"] == "recompute_recorded" for step in trace["steps"]), trace["steps"]
        assert any(step["type"] == "verification_recorded" and step["status"] == "passed"
                   and step["result_ref"] == task["result_ref"] for step in trace["steps"])
        decision = await response_json(api.get(f"/artifacts/{task['result_ref']}"))
        assert decision["decision"] == expected
        return decision


async def test_http_api_watch_has_automatic_delivery_and_verified_silence(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running() as api:
            v1 = await pilot.upload(api, "ledger-v1", sales_csv(1))
            pilot.script.analysis([pilot.path], [SQL])
            main = await pilot.task(api, "main-ledger")
            assert main["status"] == "succeeded", main["error"]
            assert datetime.fromisoformat(main["created_at"]) == BUSINESS_NOW
            trace = await response_json(api.get(f"/tasks/{main['task_id']}/trace"))
            wrong_clock = [(step["type"], step["t"]) for step in trace["steps"] if not 0 <= step["t"] < 60]
            assert not wrong_clock, wrong_clock
            baseline_ref, baseline = await pilot.baseline(api, main["task_id"])
            assert baseline["queries"][0]["sql"] == SQL
            assert baseline["queries"][0]["values"] == [["50"]]
            sub = await pilot.subscribe(api, baseline_ref)
            pilot.script.watch(pilot.clock)
            v2 = await pilot.upload(api, "ledger-v2-large", sales_csv(2))
            assert v2["sha256"] != v1["sha256"]
            proposed = await pilot.verified_watch(api, v2, "propose_notify")
            assert (proposed["claims"][0]["old"], proposed["claims"][0]["new"]) == (50, 69)
            watch_id = v2["tasks"][0]["task_id"]
            trace = await response_json(api.get(f"/tasks/{watch_id}/trace"))
            wrong_clock = [(step["type"], step["t"]) for step in trace["steps"] if not 0 <= step["t"] < 60]
            assert not wrong_clock, wrong_clock

            async def received():
                return len(peer.messages)

            try:
                await eventually(received, timeout=2)
            except TimeoutError:
                pytest.fail("The running Scheduler did not deliver the verified notification")
            item, = await response_json(api.get("/inbox"))
            assert (await response_json(api.get(f"/inbox/{item['id']}/result")))["decision"] == proposed
            assert peer.messages[0]["receive_id"] == "w4-loopback"
            duplicate = await pilot.upload(api, "ledger-v2-large", sales_csv(2))
            assert duplicate["event_id"] == v2["event_id"]
            events_url = f"/subscriptions/{sub['id']}/decisions"
            previous = (await api.get(events_url)).raise_for_status().text
            event = {"source": "w4-source", "source_event_id": "repeated-v2", "subject_ref": str(pilot.path),
                     "data": {"kind": "source_changed", "path": str(pilot.path), "sha256": v2["sha256"],
                              "size_bytes": v2["size_bytes"]}}
            await response_json(api.post("/events", json=event))
            recorded = (await api.get(events_url)).raise_for_status().text
            await response_json(api.post("/events", json=event))
            assert (await api.get(events_url)).raise_for_status().text == recorded
            assert sum('"decision":"admit"' in line for line in recorded.splitlines()) == sum(
                '"decision":"admit"' in line for line in previous.splitlines()
            )

        async with pilot.running() as api:
            assert (await pilot.baseline(api, main["task_id"])) == (baseline_ref, baseline)
            assert [row["id"] for row in await response_json(api.get("/inbox"))] == [item["id"]]
            small = b"net\n20\n31\n"
            pilot.script.watch(pilot.clock)
            v2_small = await pilot.upload(api, "ledger-v2-small", small)
            assert v2_small["sha256"] not in {v1["sha256"], v2["sha256"]}
            silent = await pilot.verified_watch(api, v2_small, "silent")
            assert (silent["claims"][0]["old"], silent["claims"][0]["new"]) == (50, 51)
            assert all(row["task_id"] != v2_small["tasks"][0]["task_id"]
                       for row in await response_json(api.get("/inbox")))
            assert len(peer.messages) == 1

async def test_http_failure_reasons_survive_and_worker_continues(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running() as api:
            pilot.script.analysis([pilot.path], [SQL])
            main = await pilot.task(api, "failure-main")
            assert main["status"] == "succeeded", main["error"]
            baseline_ref, _ = await pilot.baseline(api, main["task_id"])
            await pilot.subscribe(api, baseline_ref, quiet_hours=(10, 16))

            def explain_recompute(context):
                seen = observation(context)
                reason = seen["recompute"]["error"]
                assert reason
                body = {"schema_version": "1", "decision": "propose_notify",
                        "rationale": "Read the recorded recomputation failure.",
                        "evidence_refs": [seen["trigger"]["ref"]], "claims": [],
                        "draft": {"title": "监测复算失败", "body": reason[:800]},
                        "valid_until": (pilot.clock() + timedelta(hours=1)).isoformat(),
                        "observation_digest": "The recompute failed.", "memory_proposals": []}
                return tool_step(("artifacts.write", {"name": "decision", "media_type": "application/json",
                                                      "content": json.dumps(body, ensure_ascii=False)}))

            pilot.script.steps.extend((explain_recompute, submit_watch))
            invalid = await pilot.upload(api, "ledger-missing-column", b"unrelated\n5\n")
            alert = await pilot.verified_watch(api, invalid, "propose_notify")
            item, = await response_json(api.get("/inbox"))
            assert item["mode"] == "digest" and item["suppressed_by"] == "quiet_hours"
            assert item["task_id"] == invalid["tasks"][0]["task_id"]
            assert "net" in alert["draft"]["body"].lower()
            assert (await response_json(api.get(f"/inbox/{item['id']}/result")))["decision"] == alert
            assert not peer.requests

            pilot.script.steps.append(result_step("Cannot provide evidence.", {}))
            invalid_result = await pilot.task(api, "invalid-result")
            assert invalid_result["status"] == "failed"
            assert invalid_result["error"]["code"] == "verification_failed"
            trace = await response_json(api.get(f"/tasks/{invalid_result['task_id']}/trace"))
            assert any(step["type"] == "verification_recorded" and step["status"] == "failed"
                       for step in trace["steps"])

            pilot.script.steps.append(tool_step(("data.connect", {"path": str(pilot.path)})))
            limited = await pilot.task(api, "budget-exhausted", limits={"max_model_calls": 1})
            assert limited["status"] == "failed"
            assert "budget" in limited["error"]["message"]
            limited_trace = await response_json(api.get(f"/tasks/{limited['task_id']}/trace"))
            assert limited_trace["task"]["error"] == limited["error"]

            pilot.script.analysis([pilot.path], [SQL])
            following = await pilot.task(api, "worker-still-available")
            assert following["status"] == "succeeded", following["error"]
