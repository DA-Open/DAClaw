"""Replay settlement Watch scenarios with discrete business time and real local I/O."""

import asyncio
import json
import os
from collections import deque
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

import duckdb
import httpx
from croniter import croniter

from harness.api import TokenAuth, create_app, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import Acceptance, Actor, MemoryKind, RunLane, Subscription, TaskOrigin, TaskRequest, utcnow
from harness.personal.analysis_types import BaselineBody
from harness.personal.observation import OBSERVATION_HEADER
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tasks.proactive_controller import active
from harness.trace_export import TraceExporter, TraceMetadata

START = datetime(2030, 1, 7, 9, tzinfo=UTC)
RECIPIENT = "sim1-loopback-recipient"
AUTH_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
SEND_PATH = "/open-apis/im/v1/messages"
APP_ORIGIN = TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user")
ACCEPTANCE = Acceptance(required_artifacts=["analysis"], checks=[
    {"id": "artifact_readable"},
    {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
    {"id": "query_evidence"},
])
QUESTION = "服务结算台账里目前有多少有效的结算净额和凭证？"
RULE = ("凭证编号标识同一次结算，每个编号取最高修订版。仅统计该最新修订已批准"
        "且项目仍纳入结算的凭证，用修订金额汇总。")
LATEST = """
WITH latest AS (
    SELECT *, row_number() OVER (PARTITION BY voucher_id ORDER BY revision_no DESC) AS position
    FROM projects_vouchers
)
SELECT {columns}
FROM latest JOIN projects USING (project_id)
WHERE position = 1 AND approval = 'approved' AND eligible
"""
AMOUNT = "sum(amount) AS approved_net"
COUNT = "count(*) AS voucher_count"
PROJECTS = "SELECT count(*) AS project_count FROM projects WHERE eligible"
CONFLICTS = "SELECT voucher_id FROM projects_vouchers GROUP BY voucher_id HAVING count(*) > 1 ORDER BY voucher_id"
UNCONFIRMED_SUM = "SELECT sum(amount) AS unconfirmed_net FROM projects_vouchers WHERE approval = 'approved'"
METADATA = TraceMetadata(user_kind="simulated", model_kind="scripted", provider="local", model="scripted")


def ledger(path: Path, version=1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE projects (project_id VARCHAR, eligible BOOLEAN)")
        db.executemany("INSERT INTO projects VALUES (?, ?)", [("P-14", True), ("P-23", True), ("P-94", False)])
        if version == -1:
            db.execute("CREATE TABLE vouchers (voucher_id VARCHAR, revision_no INT)")
            return path
        db.execute("""CREATE TABLE vouchers (
            voucher_id VARCHAR, revision_no INT, project_id VARCHAR, approval VARCHAR, amount DECIMAL(12, 2)
        )""")
        db.executemany("INSERT INTO vouchers VALUES (?, ?, ?, ?, ?)", [
            ("V-201", 1, "P-14", "approved", "350.00"),
            ("V-201", 2, "P-14", "approved", "500.00"),
            ("V-219", 1, "P-23", "approved", "340.00"),
            ("V-230", 1, "P-94", "draft", "999.00"),
        ])
        if version >= 2:
            db.execute("INSERT INTO vouchers VALUES ('V-219', 2, 'P-23', 'approved', 600.00)")
        if version >= 3:
            db.execute("INSERT INTO vouchers VALUES ('V-219', 3, 'P-23', 'approved', 720.00)")
    return path


class LoopbackFeishu:
    """An HTTP service for the documented token and send routes."""

    def __init__(self):
        self.requests = []
        self.messages = []
        self.code = 0
        self.app_id_env = f"SIM1_FEISHU_APP_ID_{uuid4().hex}"
        self.app_secret_env = f"SIM1_FEISHU_APP_SECRET_{uuid4().hex}"

    @contextmanager
    def serve(self):
        peer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                path = urlsplit(self.path).path
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                peer.requests.append(path)
                if path == AUTH_PATH:
                    expected = {"app_id": "sim1-loopback-id", "app_secret": "sim1-loopback-secret"}
                    reply = {"code": 0, "tenant_access_token": "sim1-loopback-token"} if body == expected else {"code": 1}
                elif path == SEND_PATH and self.headers.get("Authorization") == "Bearer sim1-loopback-token":
                    peer.messages.append(body)
                    reply = {"code": peer.code}
                    if peer.code == 0:
                        reply["data"] = {"message_id": f"sim1-http-receipt-{len(peer.messages)}"}
                else:
                    reply = {"code": 1}
                payload = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        os.environ[self.app_id_env] = "sim1-loopback-id"
        os.environ[self.app_secret_env] = "sim1-loopback-secret"
        try:
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                self.base_url = f"http://127.0.0.1:{server.server_port}"
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                thread.start()
                try:
                    yield self
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            del os.environ[self.app_id_env]
            del os.environ[self.app_secret_env]


class BusinessClock:
    def __init__(self, at=START):
        self.now = at

    def __call__(self):
        return self.now

    def move(self, target):
        if target < self.now:
            raise ValueError("the business clock cannot move backwards")
        self.now = target


def query_refs(context):
    return [
        line.split(": ", 1)[1].strip()
        for message in context.messages if message["role"] == "tool"
        for line in message["content"].splitlines() if line.startswith("query_ref: ")
    ]


def written_ref(context):
    output = next(message["content"] for message in reversed(context.messages)
                  if message["role"] == "tool" and "wrote artifact" in message["content"])
    return output.split(" as ", 1)[1].split()[0]


def watch_observation(context):
    for message in context.messages:
        if message["role"] == "user":
            _, marker, value = message["content"].partition(OBSERVATION_HEADER)
            if marker:
                return json.loads(value)
    raise AssertionError("Watch observation is missing")


class Simulation:
    def __init__(self, repos, root, feishu, *, start=START, scope_id="sim1-owner", system_clock=utcnow):
        self.root, self.repos = root.resolve(), repos
        self.clock, self.system_clock = BusinessClock(start), system_clock
        self.actor = Actor(scope_id=scope_id, actor_id="sim-owner")
        self.other = Actor(scope_id=f"{scope_id}-other", actor_id="sim-other")
        self.plan = deque()
        self.observations = []
        self.ticks = []
        self.model = ScriptedModelAdapter([lambda context: self.plan.popleft()(context)], repeat_last=True)
        self.config = HarnessConfig(
            artifact_root=self.root / "artifacts", data_version_root=self.root / "versions",
            feishu_base_url=feishu.base_url, feishu_app_id_env=feishu.app_id_env,
            feishu_app_secret_env=feishu.app_secret_env, feishu_allowed_recipients=(f"open_id:{RECIPIENT}", "open_id:deployment-only"),
        )
        self.spec = {
            "users": {actor.scope_id: {"main": {"paths": [str(self.root)]},
                                      "proactive": {"paths": [str(self.root)], "recipients": [f"open_id:{RECIPIENT}", "open_id:tenant-only"]}}
                      for actor in (self.actor, self.other)},
            "features": {self.actor.scope_id: {"main_preferences_in_context": True, "guided_actions": True}},
        }
        self.system = self.build()
        self.tokens = {actor.scope_id: uuid4().hex for actor in (self.actor, self.other)}

    def build(self):
        return build_system(self.config, self.model, repos=self.repos, policy_spec=self.spec,
                            clock=self.clock, system_clock=self.system_clock)

    def client(self, actor=None):
        actor = actor or self.actor
        auth = TokenAuth([{"scope_id": user.scope_id, "actor_id": user.actor_id,
                           "sha256": token_digest(self.tokens[user.scope_id])} for user in (self.actor, self.other)])
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.system, auth)),
                                 base_url="http://sim1", headers={"Authorization": f"Bearer {self.tokens[actor.scope_id]}"})

    async def drain(self):
        await self.system.scheduler.tick()
        self.ticks.append(self.clock())
        worker = self.system.worker(lanes=[RunLane.FOREGROUND, RunLane.BACKGROUND])
        for _ in range(100):
            report = await worker.run_once()
            if report is None:
                return
            assert report.status == "succeeded", report
        raise RuntimeError("the simulated work queue did not drain")

    async def advance(self, target, *, action=None):
        if target < self.clock():
            raise ValueError("the business clock cannot move backwards")
        await self.drain()
        while self.clock() < target:
            due = []
            for sub in await self.repos.subscriptions.list_for_scope(self.actor.scope_id):
                if sub.schedule and active(sub, self.clock()):
                    lower_bound = max(self.clock(), sub.schedule_effective_at or sub.created_at)
                    next_due = croniter(sub.schedule, lower_bound).get_next(datetime)
                    if sub.expires_at is None or next_due < sub.expires_at:
                        due.append(next_due)
            self.clock.move(min([target, *due]))
            if self.clock() == target and action:
                await action()
            await self.drain()

    async def main(self, path, goal, queries, answer, *, conversation="review-a", actor=None):
        actor = actor or self.actor

        def report(context):
            refs = "\n".join(f"- query_ref: {ref}" for ref in query_refs(context))
            return tool_step(("artifacts.write", {
                "name": "analysis", "media_type": "text/markdown",
                "content": f"# Service settlement\n\n## Question\n{goal}\n\n## Answer\n{answer}\n\n## Evidence\n{refs}",
            }))

        def submit(context):
            return result_step("Settlement evidence prepared", {"analysis": written_ref(context)}, query_refs(context))

        self.plan.append(lambda _: tool_step(("data.connect", {"path": str(path), "name": "projects"})))
        for sql in queries:
            self.plan.append(lambda _, sql=sql: tool_step(("data.query", {"sql": sql})))
        self.plan.extend([report, submit])
        task = await self.system.tasks.create(TaskRequest(
            request_key=f"settlement-{uuid4().hex}", goal=goal, input_refs=[str(path)],
            acceptance=ACCEPTANCE, capability_ref="data_analysis@2", conversation_id=conversation,
        ), actor, APP_ORIGIN)
        result = await self.system.worker(lanes=[RunLane.FOREGROUND]).run_once()
        assert result.task_id == task.id and result.status == "succeeded", result
        return await self.system.tasks.get(actor.scope_id, task.id)

    def arm_watch(self, *, decide=None):
        def write(context):
            packets = watch_observation(context)
            self.observations.append(packets)
            recompute = packets["recompute"]
            refs = [packets["trigger"]["ref"]]
            claims = []
            if recompute["error"]:
                title, body = "Settlement recompute failed", "The new ledger could not be compared."
            else:
                evidence = recompute["threshold"]
                ref = recompute["queries"][evidence["query_index"]]["query_ref"]
                refs.append(ref)
                claims.append({"query_ref": ref, **{key: evidence[key] for key in ("column", "old", "new", "delta")}})
                title, body = "Settlement revision", f"The metric changed from {evidence['old']} to {evidence['new']}."
            choice, rationale = decide(packets) if decide else ("propose_notify", "The cited settlement metric changed.")
            propose = choice == "propose_notify"
            decision = {
                "schema_version": "1", "decision": choice, "rationale": rationale,
                "draft": {"title": title, "body": body} if propose else None,
                "valid_until": (self.clock() + timedelta(minutes=20)).isoformat() if propose else None,
                "evidence_refs": refs, "claims": claims if propose else [],
                "observation_digest": "Reviewed settlement evidence.", "memory_proposals": [],
            }
            return tool_step(("artifacts.write", {
                "name": "decision", "media_type": "application/json", "content": json.dumps(decision),
            }))

        self.plan.extend([write, lambda context: result_step(
            "Settlement watch reviewed", {"decision": written_ref(context)})])

    async def upload(self, original, revision):
        async with self.client() as client:
            reply = await client.put("/datasets/versions", params={"source_path": str(original)},
                                     headers={"Idempotency-Key": uuid4().hex}, content=revision.read_bytes())
        assert reply.status_code == 202, reply.text
        return reply.json()

    async def baseline(self, task, actor=None):
        actor = actor or self.actor
        rows = await self.repos.memories.list(actor.scope_id, now=self.clock(),
                                              kinds=[MemoryKind.ANALYSIS], source_ref=f"task:{task.id}")
        row, = rows
        _, body = await self.system.memory.read(actor.scope_id, actor.actor_id, row.id)
        return row, BaselineBody.model_validate_json(body)

    async def pending(self):
        return await self.system.suggestions.pending(self.actor.scope_id, self.actor)

    async def habit(self, path, queries, *, goal=QUESTION + " " + RULE):
        async def analyze(day):
            return await self.main(path, goal, queries, "已执行凭证修订核算，查询证据给出可复核数值。",
                                   conversation=f"review-{1 + day % 2}")

        tasks = [await analyze(0)]
        start = self.clock()
        for day in (3, 6):
            async def run_analysis():
                tasks.append(await analyze(day))

            await self.advance(start + timedelta(days=day), action=run_analysis)
        suggestion, = await self.pending()
        assert {record["task_id"] for record in suggestion.body["evidence"]} == {task.id for task in tasks}
        return suggestion, tasks

    async def accept(self, suggestion, *, only_this_week=False, schedule=None):
        options = await self.system.suggestions.watch_options(suggestion)
        index, = [row["query_index"] for row in options["watch_candidates"] if "approved_net" in row["numeric_columns"]]
        async with self.client() as client:
            response = await client.post(f"/suggestions/{suggestion.id}/accept", json={
                "watch": {"query_index": index, "column": "approved_net", "min_relative_change": 0.05},
                "only_this_week": only_this_week, "schedule": schedule,
            })
        assert response.status_code == 200, response.text
        return Subscription.model_validate(response.json()["subscription"])

    async def export(self, name="trace", actor=None, *, secret_values=()):
        actor = actor or self.actor
        exporter = TraceExporter(self.repos, self.system.artifacts, secret_values=secret_values)
        folder = self.root / name
        counts = await exporter.export_scope(actor.scope_id, folder, METADATA)
        index = json.loads((folder / "deletion_index.json").read_text(encoding="utf-8"))
        entry = next(row for row in index.values() if row["scope_id"] == actor.scope_id)
        trace = json.loads((folder / entry["files"][0]).read_text(encoding="utf-8"))
        return counts, trace


def metric_sql(*, net_first=False):
    columns = f"{AMOUNT}, {COUNT}" if net_first else f"{COUNT}, {AMOUNT}"
    settlement = LATEST.format(columns=columns)
    return [settlement, PROJECTS] if net_first else [PROJECTS, settlement]


async def run_settlement(repos, root, *, net_first=False, scope_id="sim1-owner", dispatcher_check=None,
                         start=START, system_clock=utcnow):
    with LoopbackFeishu().serve() as feishu:
        sim = Simulation(repos, root, feishu, scope_id=scope_id, start=start, system_clock=system_clock)
        async with sim.system.lifespan():
            assert await repos.memories.list(sim.actor.scope_id, now=sim.clock()) == []
            path = ledger(sim.root / "original" / "service.duckdb")
            suggestion, tasks = await sim.habit(path, metric_sql(net_first=net_first))
            _, baseline = await sim.baseline(tasks[-1])
            sub = await sim.accept(suggestion, schedule="0 10 * * *")
            selected = baseline.queries[sub.watch["query_index"]]
            baseline_amount = Decimal(selected.values[0][selected.columns.index(sub.watch["column"])])
            sim.arm_watch()
            revision = ledger(sim.root / "revision" / "v2.duckdb", 2)
            uploaded = await sim.upload(path, revision)
            assert uploaded["tasks"] == []
            tick = sim.clock().replace(hour=10)
            await sim.advance(tick)
            v2_obs, = sim.observations
            assert not v2_obs["recompute"]["error"], v2_obs["recompute"]["error"]
            threshold = v2_obs["recompute"]["threshold"]
            updated_amount = Decimal(str(threshold["new"]))
            item, = await repos.delivery.list(sim.actor.scope_id)
            assert item.mode == "notify" and threshold["column"] == sub.watch["column"] == "approved_net"
            dispatch = sim.system.dispatcher.dispatch
            for denied in ("tenant-only", "deployment-only"):
                assert (await dispatch(sim.actor.scope_id, item.id, denied)).status == "denied"
            async with sim.client() as client:
                pause = f"/subscriptions/{sub.id}/pause"
                assert (await client.put(pause, json={"paused": True})).status_code == 200
                assert (await dispatch(sim.actor.scope_id, item.id, RECIPIENT)).status == "suppressed"
                assert (await client.put(pause, json={"paused": False})).status_code == 200
            main_grant = sim.system.policy.users[sim.actor.scope_id].pop("main")
            try:
                assert (await dispatch(sim.actor.scope_id, item.id, RECIPIENT)).status == "suppressed"
            finally:
                sim.system.policy.users[sim.actor.scope_id]["main"] = main_grant
            assert feishu.requests == []
            if dispatcher_check:
                return await dispatcher_check(sim, feishu, item)
            receipts = await asyncio.gather(*(dispatch(sim.actor.scope_id, item.id, RECIPIENT) for _ in range(2)))
            assert sorted(outcome.status for outcome in receipts) == ["deduplicated", "succeeded"]
            send = next(outcome for outcome in receipts if outcome.status == "succeeded")
            assert send.status == "succeeded" and send.receipt_ref == "sim1-http-receipt-1", send
            assert feishu.requests == [AUTH_PATH, SEND_PATH]
            persisted, = [event for event in await repos.events.list(sim.actor.scope_id, task_id=item.task_id)
                          if event.source == "delivery.feishu"]
            assert persisted.payload["receipt_ref"] == send.receipt_ref and persisted.payload["code"] == 0
            message, = feishu.messages
            assert message["receive_id"] == RECIPIENT and message["uuid"]
            text = json.loads(message["content"])["text"]
            assert str(updated_amount) in text
            async with sim.client() as client:
                result = await client.post(f"/inbox/{item.id}/ack", json={"label": "useful", "expected_feedback_version": 0})
                assert result.status_code == 200, result.text
                assert result.json()["feedback_version"] == 1

        sim.system = sim.build()
        async with sim.system.lifespan():
            previous = len(feishu.messages)
            retry = await sim.system.dispatcher.dispatch(sim.actor.scope_id, item.id, RECIPIENT)
            assert retry.status == "deduplicated" and feishu.requests == [AUTH_PATH, SEND_PATH]
            restart_resends = len(feishu.messages) - previous
            secret = "sim1_fake_secret_completely_synthetic"
            leaked_path = r"X:\synthetic\local\fixture.sql"
            sim.plan.clear()
            revision2 = ledger(sim.root / "revision" / "v3.duckdb", 3)
            # Inspect feedback while forming the next real Watch task. The V2
            # inbox has become superseded, but its authorized history survives.
            await sim.upload(path, revision2)
            sim.arm_watch(decide=lambda _: ("silent", f"No repeat notice. {secret} {leaked_path}"))
            await sim.advance(tick + timedelta(days=1))
            observation = sim.observations[-1]
            assert any(row["label"] == "useful" and row["label_source"] == "explicit"
                       for row in observation["recent_notices"]), observation["recent_notices"]
            counts, trace = await sim.export(secret_values=[secret])
            serialized = json.dumps(trace, ensure_ascii=False)
            assert all(value not in serialized for value in (secret, "fixture.sql", str(sim.root), send.receipt_ref))
            watch = next(row for row in trace["tasks"] if row["task"]["id"] == item.task_id)
            assert watch["model_decision"]["verified_proposal"]["decision"] == "propose_notify"
            assert watch["model_decision"]["calls"][0]["input"]["content"]["context"]["messages"]
            assert watch["model_decision"]["calls"][0]["output"]["content"]
            assert watch["context"]["visible_memory"] and watch["context"]["calls"][0]["features"]["guided_actions"]
            assert watch["source_versions"] and watch["verifications"]
            assert all(action["args"] and action["result"] for action in watch["tools"])
            receipt, = watch["delivery"]["receipts"]
            assert receipt["receipt_ref"].startswith("sha256:") and receipt["code"] == 0
            assert watch["feedback"]["feedback_status"] == "recorded" and watch["feedback"]["backfill_label"] == "useful"
            assert any(row["feedback"]["feedback_status"] == "unknown" for row in trace["tasks"])
            assert counts["redactions"] > 0 and counts["missing"] == counts["corrupt"] == 0, counts
        return {"baseline_amount": str(baseline_amount), "updated_amount": str(updated_amount.quantize(Decimal("0.01"))),
                "feishu_messages": len(feishu.messages), "restart_resends": restart_resends, "trace": counts,
                "receipt_ref": receipt["receipt_ref"], "source_tasks": len(tasks), "query_index": sub.watch["query_index"],
                "feedback_readback": True, "concurrent_attempts": 2}


async def run_without_rules(repos, root, *, scope_id="sim1-ambiguity"):
    with LoopbackFeishu().serve() as feishu:
        sim = Simulation(repos, root, feishu, scope_id=scope_id)
        async with sim.system.lifespan():
            path = ledger(sim.root / "original" / "service.duckdb")
            clarification = "V-201 有多个修订版。净额应以最高版本、最后审批版，还是另一个结算版本为准？"
            task = await sim.main(path, QUESTION, [CONFLICTS], clarification)
            row, baseline = await sim.baseline(task)
            assert baseline.queries[0].values == [["V-201"]]
            async with sim.client() as client:
                response = await client.get("/subscriptions/watch-candidates",
                                            params={"baseline_ref": f"memory:{row.id}@{row.version}"})
                assert response.status_code == 200, response.text
                candidates = response.json()
            numeric = [col for candidate in candidates for col in candidate["numeric_columns"]]
            assert numeric == []
            subscriptions = await repos.subscriptions.list_for_scope(sim.actor.scope_id)
            assert subscriptions == []
            probe = await sim.main(path, QUESTION, [UNCONFIRMED_SUM], "按所有已批准行直接汇总。", conversation="unchecked")
            _, unsupported = await sim.baseline(probe)
            unsafe = {"baseline_written": True, "amount": unsupported.queries[0].values[0][0]}
        return {"capability": task.capability_ref, "baseline_count": 0, "subscription_count": len(subscriptions),
                "clarification_questions": clarification.count("？"), "evidence": "scripted_pipeline",
                "baseline_numeric_columns": numeric, "unchecked_scripted_amount": unsafe,
                "real_model": "not_run"}
