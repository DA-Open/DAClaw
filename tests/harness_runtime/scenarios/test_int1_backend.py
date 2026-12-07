"""Exercise INT-1 through authenticated task creation, real SQL and both stores."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from harness.api import TokenAuth, create_app, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import EventType, RunLane
from harness.personal.habits import query_fingerprint

from ..fakes import Clock
from ..int1_kit import ANALYSIS_ACCEPTANCE, PilotScript, sales_csv, sales_queries
from ..unit.test_repositories import repos

pytestmark = pytest.mark.asyncio
START = datetime(2026, 11, 2, 9, tzinfo=timezone.utc)


class Pilot:
    def __init__(self, tmp_path, repos, *, fast_forward=False):
        self.clock = Clock(START)
        self.script = PilotScript()
        self.path = tmp_path / "sales.csv"
        self.path.write_bytes(sales_csv(1))
        self.time_file = tmp_path / "business-time.txt"
        self.step_to(1)
        env = {"DARAOS_HARNESS_ARTIFACT_ROOT": str(tmp_path / "artifacts"),
               "DARAOS_HARNESS_DATA_VERSION_ROOT": str(tmp_path / "versions")}
        if fast_forward:
            env.update(DARAOS_HARNESS_PILOT_CLOCK_SCOPE_ID="s1", DARAOS_HARNESS_PILOT_CLOCK_ACTOR_ID="u1",
                       DARAOS_HARNESS_PILOT_CLOCK_FILE=str(self.time_file))
        config = HarnessConfig.from_env(env)
        paths = [str(self.path), str(tmp_path / "versions")]
        spec = {"users": {"s1": {role: {"paths": paths} for role in ("main", "proactive")}}}
        self.system = build_system(config, self.script.model, repos=repos, policy_spec=spec, clock=self.clock)
        self.repos = repos

    def step_to(self, day):
        business = START + timedelta(days=day)
        self.time_file.write_text(business.isoformat() + "\n", encoding="utf-8")
        return business

    def client(self, who="u1"):
        tokens = [{"sha256": token_digest(user), "scope_id": scope, "actor_id": user}
                  for user, scope in (("u1", "s1"), ("peer", "s1"), ("other", "s2"))]
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.system, TokenAuth(tokens))),
                                 base_url="http://harness", headers={"Authorization": f"Bearer {who}"})

    async def submit(self, api, key, question, conversation, *, background=False):
        payload = {
            "goal": question, "capability_ref": "data_analysis@2",
            "input_refs": [f"file:{self.path}"], "acceptance": ANALYSIS_ACCEPTANCE.model_dump(mode="json"),
            "prefer_background": background,
        }
        if conversation is not None:
            payload["conversation_id"] = conversation
        response = await api.post("/tasks", headers={"Idempotency-Key": key}, json=payload)
        assert response.status_code == 202, response.text
        return response.json()["task_id"]

    async def analyze(self, api, day, question, conversation, queries):
        self.script.analysis([self.path], queries)
        task_id = await self.submit(api, f"main-{day}", question, conversation)
        run = await self.system.worker().run_once()
        assert run.task_id == task_id
        task = await self.repos.tasks.get("s1", task_id)
        assert task.status == "succeeded", task.error
        record, = await self.repos.memories.list("s1", now=self.clock(), kinds=["analysis"], source_ref=f"task:{task_id}")
        response = await api.get(f"/memories/{record.id}")
        response.raise_for_status()
        return task, record, json.loads(response.json()["text"])


@pytest.mark.parametrize("layout", ["combined", "reversed-columns", "separate", "reversed-queries"])
async def test_watch_metric_stays_selected_when_query_or_column_order_changes(repos, tmp_path, layout):
    pilot = Pilot(tmp_path, repos)
    sql = sales_queries("sales", layout)
    goal = "订单数与净销售额分别是多少？"
    async with pilot.client() as api:
        for day, session in [(1, "first"), (4, "first"), (7, "second")]:
            pilot.clock.now = START + timedelta(days=day - 1)
            _, baseline, body = await pilot.analyze(api, day, goal, session, sql)
            await pilot.system.scheduler.tick()

        listing = await api.get("/suggestions", params={"status": "pending"})
        listing.raise_for_status()
        suggestion, = listing.json()
        url = f"/suggestions/{suggestion['id']}/accept"
        blind = await api.post(url, json={})
        assert blind.status_code == 400, blind.text
        assert "watch" in blind.json()["message"]
        assert (await api.get("/suggestions", params={"status": "pending"})).json() == [suggestion]
        assert (await api.get("/subscriptions")).json() == []

        baseline_ref = f"memory:{baseline.id}@{baseline.version}"
        candidates = (await api.get("/subscriptions/watch-candidates", params={"baseline_ref": baseline_ref})).json()
        assert suggestion["watch_candidates"] == candidates
        assert suggestion["draft"]["watch"] is None
        assert {column for row in candidates for column in row["numeric_columns"]} == {"net_revenue", "order_count"}
        assert [row["monitorable"] for row in candidates[-2:]] == [False, False]
        selected, = [row for row in candidates if "net_revenue" in row["numeric_columns"]]
        assert "net_revenue" in body["queries"][selected["query_index"]]["columns"]
        watch = {"query_index": selected["query_index"], "column": "net_revenue", "min_relative_change": 0.05}
        manual = {"subject_ref": str(pilot.path), "resources": [str(pilot.path)], "goal": goal,
                  "capability_ref": "analysis_watch@1", "baseline_ref": baseline_ref,
                  "event_filter": {"kind": "source_changed"}}
        for index, column in ((len(sql) - 1, "channel_code"), (len(sql) - 2, "net")):
            wrong = {**watch, "query_index": index, "column": column}
            assert (await api.post("/subscriptions", json={**manual, "watch": wrong})).status_code == 400
            assert (await api.post(url, json={"watch": wrong})).status_code == 400

        response = await api.post(url, json={"watch": watch})
        assert response.status_code == 200, response.text
        assert response.json()["subscription"]["watch"] == watch
        upload = await api.put("/datasets/versions", params={"source_path": str(pilot.path)},
                               headers={"Idempotency-Key": "test-v2"}, content=sales_csv(2))
        assert upload.status_code == 202, upload.text
        pilot.script.watch(pilot.clock)
        assert await pilot.system.worker(lanes=[RunLane.BACKGROUND]).run_once() is not None
        threshold = pilot.script.observations[-1]["recompute"]["threshold"]
        assert (threshold["query_index"], threshold["column"], threshold["old"], threshold["new"]) == (
            watch["query_index"], "net_revenue", 50, 69,
        )
        item, = (await api.get("/inbox")).json()
        result = (await api.get(f"/inbox/{item['id']}/result")).json()["decision"]
        assert result["claims"][0]["column"] == "net_revenue"
        assert "net_revenue 从 50.0 变为 69.0" in result["draft"]["body"]


@pytest.mark.parametrize("conversation", ["one", None], ids=["same-conversation", "omitted-conversation"])
async def test_habit_suggestion_without_changing_conversations(repos, tmp_path, conversation):
    pilot = Pilot(tmp_path, repos, fast_forward=True)
    task_ids, requests = [], []
    days = (1, 4, 7)
    question = "订单净销售额是多少？"
    sql = ["SELECT sum(net) AS net_revenue FROM sales"]

    async def capture_task_request(request):
        if request.method == "POST" and request.url.path == "/tasks":
            requests.append(json.loads(request.content))

    async with pilot.client() as api:
        api.event_hooks["request"].append(capture_task_request)
        for day in days:
            pilot.step_to(day)
            task, baseline, body = await pilot.analyze(api, day, question, conversation, sql)
            assert task.created_at == baseline.created_at == START + timedelta(days=day)
            assert task.conversation_id == body["conversation_id"] == conversation
            task_ids.append(task.id)
            await pilot.system.scheduler.tick()

        assert len(requests) == 3
        for payload in requests:
            assert ("conversation_id" in payload) == (conversation is not None)
            assert payload.get("conversation_id") == conversation

        listing = await api.get("/suggestions", params={"status": "pending"})
        listing.raise_for_status()
        suggestions = listing.json()
        assert len(suggestions) == 1, f"expected one pending suggestion, got {len(suggestions)}"
        suggestion, = suggestions
        assert [row["task_id"] for row in suggestion["evidence"]] == task_ids
        assert [datetime.fromisoformat(row["created_at"]) for row in suggestion["evidence"]] == [
            START + timedelta(days=day) for day in days
        ]
        assert "问了 3 次" in suggestion["text"]


async def test_conversation_id_is_retained_in_the_task_and_analysis_baseline(repos, tmp_path):
    pilot = Pilot(tmp_path, repos)
    async with pilot.client() as api:
        task, record, body = await pilot.analyze(api, 1, "净销售额是多少？", "c-a", ["SELECT sum(net) FROM sales"])
        assert task.conversation_id == "c-a"
        assert body["conversation_id"] == "c-a"
        assert (await api.get(f"/tasks/{task.id}")).json()["conversation_id"] == "c-a"
        assert task.created_at == record.created_at == START


async def test_manual_watch_rejects_numeric_looking_text(repos, tmp_path):
    pilot = Pilot(tmp_path, repos)
    async with pilot.client() as api:
        _, baseline, _ = await pilot.analyze(api, 1, "查看渠道编码", "c-a", ["SELECT '007' AS channel_code"])
        response = await api.post("/subscriptions", json={
            "goal": "留意渠道编码", "subject_ref": str(pilot.path), "resources": [str(pilot.path)],
            "capability_ref": "analysis_watch@1", "baseline_ref": f"memory:{baseline.id}@{baseline.version}",
            "event_filter": {"kind": "source_changed"},
            "watch": {"query_index": 0, "column": "channel_code", "min_relative_change": 0.05},
        })
        assert response.status_code == 400, response.text
        assert "numeric" in response.json()["message"]
        assert (await api.get("/subscriptions")).json() == []


@pytest.mark.parametrize("same_sql", [True, False], ids=["same-normalized-sql", "different-sql"])
async def test_pilot_clock_repeated_questions_and_lease_are_independent(repos, tmp_path, same_sql):
    pilot = Pilot(tmp_path, repos, fast_forward=True)
    base_sql = "SELECT sum(net) AS net_revenue FROM sales"
    alternatives = [base_sql, base_sql.lower(), base_sql if same_sql else "SELECT sum(net) AS total FROM sales"]
    questions = ["净销售额是多少？", "请汇总订单净销售额", "把订单的净销售额加起来"]
    async with pilot.client("peer") as peer:
        peer_task = await pilot.submit(peer, "in-flight", "后台分析", "peer-conversation", background=True)
    lease = await pilot.system.tasks.claim("another-worker", [RunLane.BACKGROUND])
    assert lease.task_id == peer_task
    original = await repos.tasks.get("s1", peer_task)
    assert original.created_at == START
    assert lease.lease_expires_at == START + timedelta(seconds=pilot.system.config.lease_ttl_sec)
    assert lease.deadline == START + timedelta(seconds=original.limits.timeout_sec)

    async with pilot.client() as api:
        tasks, fingerprints = [], []
        for day, conv, question, sql in zip((1, 4, 7), ("one", "one", "two"), questions, alternatives, strict=True):
            business = pilot.step_to(day)
            await pilot.system.scheduler.tick()  # The worker may finish after this day's scheduler tick.
            task, baseline, body = await pilot.analyze(api, day, question, conv, [sql])
            assert task.created_at == baseline.created_at == business
            assert task.updated_at == START
            assert task.conversation_id == body["conversation_id"] == conv
            events = await repos.events.list("s1", task_id=task.id)
            calls = [event for event in events if event.type is EventType.MODEL_CALL]
            assert len(calls) == task.usage.model_calls > 0
            assert all(event.occurred_at == START for event in calls)
            fingerprints.append(query_fingerprint([str(pilot.path)], [query["sql"] for query in body["queries"]]))
            tasks.append(task.id)
            await pilot.system.scheduler.tick()
        rows = (await api.get("/suggestions", params={"status": "pending"})).json()
        assert len(set(fingerprints)) == (1 if same_sql else 2)
        if same_sql:
            suggestion, = rows
            assert [row["task_id"] for row in suggestion["evidence"]] == tasks
            assert [datetime.fromisoformat(row["created_at"]) for row in suggestion["evidence"]] == [
                START + timedelta(days=day) for day in (1, 4, 7)
            ]
        else:
            assert rows == []

    assert (await repos.tasks.get("s1", lease.task_id)).status == "running"
    assert await repos.tasks.claim("second-worker", [RunLane.BACKGROUND], 60, START) is None
    pilot.clock.advance(1)
    assert (await pilot.system.tasks.heartbeat(lease)).status == "running"
    attempt = await repos.tasks.get_attempt("s1", lease.attempt_id)
    assert attempt.ended_at is None and attempt.lease_expires_at == lease.lease_expires_at + timedelta(seconds=1)
