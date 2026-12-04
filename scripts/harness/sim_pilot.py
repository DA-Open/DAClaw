"""Replay settlement Watch scenarios with discrete business time and real local I/O."""

import argparse
import asyncio
import copy
import json
import os
import shutil
from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

import duckdb
import httpx
from croniter import croniter

from harness.api import TokenAuth, create_app, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import Acceptance, Actor, MemoryKind, MemoryStatus, RunLane, Subscription, TaskOrigin, TaskRequest, utcnow
from harness.personal.analysis_types import BaselineBody
from harness.personal.habits import WINDOW
from harness.personal.observation import OBSERVATION_HEADER
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.storage.postgres import PgRepositories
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
        if version >= 4:
            db.execute("INSERT INTO vouchers VALUES ('V-219', 4, 'P-23', 'approved', 880.00)")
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
        users = {}
        for actor, folder in ((self.actor, "original"), (self.other, "other")):
            version_scope = sha256(actor.scope_id.encode()).hexdigest()[:24]
            paths = [str(self.root / folder), str(self.config.data_version_root / version_scope)]
            users[actor.scope_id] = {
                "main": {"paths": paths},
                "proactive": {"paths": paths, "recipients": [f"open_id:{RECIPIENT}", "open_id:tenant-only"]},
            }
        self.spec = {
            "users": users,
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
        self.ticks.append(self.clock())
        worker = self.system.worker(lanes=[RunLane.FOREGROUND, RunLane.BACKGROUND])
        for _ in range(100):
            await self.system.scheduler.tick()
            report = await worker.run_once()
            if report is None:
                return
            assert report.status == "succeeded", report
        raise RuntimeError("the simulated work queue did not drain")

    async def advance(self, target, *, action=None):
        if target < self.clock():
            raise ValueError("the business clock cannot move backwards")
        if target == self.clock() and action:
            await action()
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
            previews = [
                "\n".join(line for line in message["content"].splitlines() if line.startswith("|"))
                for message in context.messages if message["role"] == "tool" and message["content"].startswith("query_ref:")
            ]
            evidence_tables = "\n\n".join(previews)
            return tool_step(("artifacts.write", {
                "name": "analysis", "media_type": "text/markdown",
                "content": (f"# Service settlement\n\n## Question\n{goal}\n\n## Answer\n{answer}\n\n"
                            f"{evidence_tables}\n\n## Evidence\n{refs}"),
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

    async def upload(self, original, revision, *, actor=None):
        async with self.client(actor) as client:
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
            assert not sim.plan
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


async def run_without_rules(repos, *, scope_id="sim1-ledger-lab"):
    with TemporaryDirectory(prefix="settlement-ledger-") as sandbox, LoopbackFeishu().serve() as feishu:
        sim = Simulation(repos, Path(sandbox), feishu, scope_id=scope_id)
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
        return {"capability": task.capability_ref, "baseline_count": len(numeric), "subscription_count": len(subscriptions),
                "clarification_questions": clarification.count("？"), "evidence": "scripted_pipeline",
                "baseline_numeric_columns": numeric, "unchecked_scripted_amount": unsafe,
                "real_model": "not_run"}



async def create_existing_watch(sim, path, *, actor=None):
    actor = actor or sim.actor
    task = await sim.main(path, QUESTION + " " + RULE, [LATEST.format(columns=AMOUNT)],
                          "按台账修订口径已核对正本凭证。", conversation=None, actor=actor)
    row, _ = await sim.baseline(task, actor)
    return await sim.system.proactive.create_subscription(Subscription(
        scope_id=actor.scope_id, owner_id=actor.actor_id, goal="Track the approved settlement net",
        subject_ref=str(path), resources=[str(path)], event_filter={"kind": "source_changed"},
        baseline_ref=f"memory:{row.id}@{row.version}", capability_ref="analysis_watch@1",
        watch={"query_index": 0, "column": "approved_net", "min_relative_change": 0.05},
        focus=["approved_net"], created_at=sim.clock(), updated_at=sim.clock(),
    ))


async def _set_preferences(sim, sub, **changes):
    async with sim.client() as client:
        response = await client.patch(f"/subscriptions/{sub.id}", json={"expected_version": sub.version, **changes})
    assert response.status_code == 200, response.text
    return Subscription.model_validate(response.json())


async def _dispatch_all_simulated(sim, actor):
    items = await sim.repos.delivery.list(actor.scope_id)
    return [await sim.system.dispatcher.dispatch(actor.scope_id, item.id, RECIPIENT) for item in items]


async def run_quiet_manager(repos, root, *, scope_id="sim1-manager", start=START):
    with LoopbackFeishu().serve() as feishu:
        sim = Simulation(repos, root, feishu, scope_id=scope_id, start=start)
        async with sim.system.lifespan():
            assert await repos.memories.list(sim.actor.scope_id, now=sim.clock()) == []
            primary = ledger(sim.root / "original" / "existing.duckdb")
            existing = await create_existing_watch(sim, primary)
            secondary = ledger(sim.root / "original" / "forecast.duckdb")
            suggestion, reviews = await sim.habit(secondary, [LATEST.format(columns=AMOUNT)], goal="定期复核服务预计支出。" + RULE)
            assert await repos.subscriptions.get(sim.actor.scope_id, existing.id) == existing
            async with sim.client() as client:
                dismiss = await client.post(f"/suggestions/{suggestion.id}/dismiss")
            assert dismiss.status_code == 200 and dismiss.json()["status"] == "dismissed"
            # Past the ordinary seven-day rate limit, all three reviews remain
            # inside the detector's window. The explicit rejection still applies.
            await sim.advance(sim.clock() + timedelta(days=8))
            assert all(task.created_at >= sim.clock() - WINDOW for task in reviews)
            suggestions = await repos.suggestions.list(sim.actor.scope_id)
            assert [(row.id, row.status) for row in suggestions] == [(suggestion.id, "dismissed")]
            existing = await _set_preferences(sim, existing, quiet_hours=[8, 12])
            sim.arm_watch()
            changed = await sim.upload(primary, ledger(sim.root / "revision" / "v2.duckdb", 2))
            assert len(changed["tasks"]) == 1
            await sim.drain()
            first, = await repos.delivery.list(sim.actor.scope_id)
            assert first.mode == "silent" and first.suppressed_by == "quiet_hours"
            assert not sim.observations[-1]["recompute"]["error"]
            await sim.advance(sim.clock() + timedelta(days=1))
            sim.arm_watch()
            broken = await sim.upload(primary, ledger(sim.root / "revision" / "broken.duckdb", -1))
            assert len(broken["tasks"]) == 1
            await sim.drain()
            failure, = [item for item in await repos.delivery.list(sim.actor.scope_id) if item.id != first.id]
            assert failure.mode == "digest" and failure.suppressed_by == "quiet_hours"
            assert sim.observations[-1]["recompute"]["error"]
            async with sim.client() as client:
                inbox = await client.get("/inbox")
            assert inbox.status_code == 200 and [item["id"] for item in inbox.json()] == [failure.id]
            assert all(outcome.status == "suppressed" for outcome in await _dispatch_all_simulated(sim, sim.actor))
            assert feishu.requests == []
            counts, trace = await sim.export()
            assert counts["missing"] == counts["corrupt"] == 0
            by_task = {row["task"]["id"]: row for row in trace["tasks"]}
            for item in (first, failure):
                row = by_task[item.task_id]
                assert row["model_decision"]["verified_proposal"]["decision"] == "propose_notify"
                assert row["policy_effects"]["inbox"][0]["mode"] == item.mode
                assert row["policy_effects"]["inbox"][0]["suppressed_by"] == "quiet_hours"
                assert row["delivery"]["receipts"] == []
        return {"rejected_suggestion_stayed_closed": True, "ordinary_change": first.mode,
                "failed_recompute": failure.mode, "failure_visible_in_inbox": True,
                "feishu_messages": len(feishu.messages), "trace": counts}


async def run_weekly_backup(repos, root, *, scope_id="sim1-backup", start=START):
    marker = "unique-simulated-tenant-preference"
    with LoopbackFeishu().serve() as feishu:
        sim = Simulation(repos, root, feishu, scope_id=scope_id, start=start)
        async with sim.system.lifespan():
            assert await repos.memories.list(sim.actor.scope_id, now=sim.clock()) == []
            path = ledger(sim.root / "original" / "this-week.duckdb")
            suggestion, _ = await sim.habit(path, metric_sql())
            sub = await sim.accept(suggestion, only_this_week=True, schedule="0 10 * * *")
            end = sub.expires_at
            assert end.weekday() == 6 and (end.hour, end.minute, end.second) == (23, 59, 59)
            await sim.upload(path, ledger(sim.root / "revision" / "v2.duckdb", 2))
            first_tick = sim.clock().replace(hour=10)
            sim.arm_watch()
            await sim.advance(first_tick)
            owner_notice, = await repos.delivery.list(sim.actor.scope_id)
            assert owner_notice.mode == "notify"
            await sim.advance(first_tick.replace(hour=11))
            patched = await _set_preferences(sim, sub, quiet_hours=[12, 14], schedule="0 13 * * *")
            assert patched.version == sub.version + 1 and patched.schedule_effective_at == sim.clock()
            await sim.upload(path, ledger(sim.root / "revision" / "v3.duckdb", 3))
            before_tick = await repos.delivery.list(sim.actor.scope_id)
            await sim.advance(first_tick.replace(hour=12))
            assert await repos.delivery.list(sim.actor.scope_id) == before_tick
            sim.arm_watch()
            await sim.advance(first_tick.replace(hour=13))
            revised, = [item for item in await repos.delivery.list(sim.actor.scope_id) if item.id != owner_notice.id]
            assert revised.mode == "silent" and revised.suppressed_by == "quiet_hours"
            assert sim.observations[-1]["subscription"]["version"] == patched.version

            other_path = ledger(sim.root / "other" / "this-week.duckdb")
            other_sub = await create_existing_watch(sim, other_path, actor=sim.other)
            preference = await sim.system.memory.remember(
                sim.other.scope_id, sim.other.actor_id, MemoryKind.PREFERENCE, marker,
                status=MemoryStatus.CONFIRMED, summary=marker, tags=["approved_net"], source_ref="user:sim-control",
                subject_ref=None, expires_at=None,
            )
            sim.arm_watch()
            other_upload = await sim.upload(other_path, ledger(sim.root / "revision" / "other-v2.duckdb", 2), actor=sim.other)
            assert len(other_upload["tasks"]) == 1
            await sim.drain()
            other_notice, = await repos.delivery.list(sim.other.scope_id)
            async with sim.client(sim.other) as client:
                assert (await client.patch(f"/subscriptions/{sub.id}", json={"expected_version": patched.version,
                                                                             "focus": ["wrong tenant"]})).status_code == 404
                assert (await client.get(f"/inbox/{owner_notice.id}/result")).status_code == 404
                visible = await client.get("/inbox")
                listed = await client.get("/subscriptions")
            assert [i["id"] for i in visible.json()] == [other_notice.id]
            assert [i["id"] for i in listed.json()] == [other_sub.id]
            assert all(row.id != preference.id for row in await repos.memories.list(sim.actor.scope_id, now=sim.clock()))
            assert marker in json.dumps(sim.observations[-1], ensure_ascii=False)

            await sim.advance(end + timedelta(seconds=2))
            before = await repos.delivery.list(sim.actor.scope_id)
            uploads = await sim.upload(path, ledger(sim.root / "revision" / "v4.duckdb", 4))
            assert uploads["tasks"] == []
            await sim.advance(sim.clock().replace(hour=13))
            after = await repos.delivery.list(sim.actor.scope_id)
            assert after == before
            assert all(outcome.status == "suppressed" for outcome in await _dispatch_all_simulated(sim, sim.actor))
            assert feishu.requests == []

            counts, trace = await sim.export()
            _, other_trace = await sim.export(actor=sim.other)
            assert marker not in json.dumps(trace, ensure_ascii=False)
            assert marker in json.dumps(other_trace, ensure_ascii=False)
            assert not {row["task"]["id"] for row in trace["tasks"]} & {row["task"]["id"] for row in other_trace["tasks"]}
            # Preserve independent evidence in another directory before proving
            # deletion leaves the other scope's export byte-for-byte intact.
            await sim.export("deletion-check")
            await sim.export("deletion-check", actor=sim.other)
            folder = sim.root / "deletion-check"
            index_path = folder / "deletion_index.json"
            tracked = json.loads(index_path.read_text(encoding="utf-8"))
            other_entry = next(row for row in tracked.values() if row["scope_id"] == sim.other.scope_id)
            other_file = folder / other_entry["files"][0]
            before_delete = other_file.read_bytes()
            assert TraceExporter.delete_scope(sim.actor.scope_id, folder)
            assert other_file.read_bytes() == before_delete
            assert [row["scope_id"] for row in json.loads(index_path.read_text(encoding="utf-8")).values()] == [sim.other.scope_id]
            assert list(folder.glob("scope-*.json")) == [other_file]
        return {"preference_effective_at_next_tick": True, "subscription_end": end.isoformat(),
                "after_expiry_reminders": len(after) - len(before),
                "after_expiry_feishu_messages": len(feishu.messages), "other_tenant_404": True,
                "other_tenant_has_own_inbox": True, "scoped_export_deletion": True, "trace": counts}


def observation_without_preference(bundle):
    """Normalize the two model-visible fields that intentionally carry the treatment."""
    snapshot = bundle.model_dump(mode="json", exclude={"memory_refs"})
    for message in snapshot["messages"]:
        if message["role"] == "user":
            head, marker, payload = message["content"].partition(OBSERVATION_HEADER)
            if marker:
                observation = json.loads(payload)
                del observation["preferences"]
                message["content"] = head + marker + json.dumps(observation, sort_keys=True)
    return snapshot


async def run_memory_control(repos, root, *, scope_id="sim1-paired"):
    business_now = utcnow()
    preference_text = "结算净额属于例行核对，这类普通变动请安静记录，无须发提醒。"
    with LoopbackFeishu().serve() as feishu:
        sim = Simulation(repos, root, feishu, scope_id=scope_id, start=business_now, system_clock=lambda: business_now)
        async with sim.system.lifespan():
            path = ledger(sim.root / "original" / "paired.duckdb")
            sub = await create_existing_watch(sim, path)
            version = await sim.upload(path, ledger(sim.root / "revision" / "v2.duckdb", 2))
            lease = await sim.system.tasks.claim("paired-observer", [RunLane.BACKGROUND])
            task = await sim.system.tasks.get(sim.actor.scope_id, lease.task_id)
            assert task.trigger_ref == version["event_id"] and task.subscription_id == sub.id
            profile = sim.system.agents.resolve_ref(task.agent_profile_ref)
            # Recompute first so both captured inputs see the same evidence rows.
            await sim.system.builder.build(task, profile, lease)
            before = await sim.system.builder.build(task, profile, lease)
            preference = await sim.system.memory.remember(
                sim.actor.scope_id, sim.actor.actor_id, MemoryKind.PREFERENCE, preference_text,
                status=MemoryStatus.CONFIRMED, summary="例行结算变动保持安静", tags=["approved_net"],
                source_ref="user:standing-settlement-preference", subject_ref=None,
                expires_at=None, created_at=business_now - timedelta(days=1),
            )
            after = await sim.system.builder.build(task, profile, lease)
            assert sim.clock() == business_now
            assert observation_without_preference(before) == observation_without_preference(after)
            assert set(after.memory_refs) - set(before.memory_refs) == {f"memory:{preference.id}@{preference.version}"}
            assert set(before.memory_refs) <= set(after.memory_refs)
            assert before.remaining_budget.seconds > 0
            assert not watch_observation(before)["recompute"]["error"]

            def prefer(observation):
                effective = {row["text"] for row in observation["preferences"]["stable"]}
                if preference_text in effective:
                    return "silent", "The saved standing preference says ordinary settlement changes should stay quiet."
                return "propose_notify", "The settlement change meets the subscription's threshold."

            choices = []
            for context in (before, after):
                sim.arm_watch(decide=prefer)
                step = await sim.model.next_step(context)
                choices.append(json.loads(step.tool_calls[0].args["content"])["decision"])
                sim.plan.clear()
            return {"without_preference": choices[0], "with_preference": choices[1],
                    "fixed_inputs_identical": True, "business_time": business_now.isoformat(),
                    "model_calls": 2, "evidence": "scripted_model_observation"}



async def live_test_dispatch(sim, _peer, item):
    recipient = os.environ["DARAOS_HARNESS_FEISHU_TEST_RECIPIENT"]
    scope_id = sim.actor.scope_id
    config = replace(
        sim.config, feishu_base_url="https://open.feishu.cn",
        feishu_app_id_env="DARAOS_HARNESS_FEISHU_APP_ID",
        feishu_app_secret_env="DARAOS_HARNESS_FEISHU_APP_SECRET",
        feishu_allowed_recipients=(f"open_id:{recipient}",),
    )
    spec = copy.deepcopy(sim.spec)
    spec["users"][scope_id]["proactive"]["recipients"] = [f"open_id:{recipient}"]
    controlled = build_system(config, sim.model, repos=sim.repos, policy_spec=spec,
                              clock=sim.clock, system_clock=sim.system_clock)
    async with controlled.lifespan():
        sent = await controlled.dispatcher.dispatch(scope_id, item.id, recipient)
    if sent.status != "succeeded":
        return {"transport": "public_feishu", "status": sent.status}
    counts, trace = await sim.export(secret_values=[recipient])
    watch = next(row for row in trace["tasks"] if row["task"]["id"] == item.task_id)
    receipt, = watch["delivery"]["receipts"]
    assert counts["missing"] == counts["corrupt"] == 0
    return {"transport": "public_feishu", "status": sent.status, "code": receipt["code"],
            "receipt_ref": receipt["receipt_ref"], "trace": counts}


async def replay_cli(args):
    postgres = args.backend == "postgres"
    repos = PgRepositories.from_dsn(args.dsn) if postgres else InMemoryRepositories()
    try:
        if postgres:
            await repos.check_ready()
        tags = {"1": run_settlement, "2": run_quiet_manager, "3": run_weekly_backup}
        selected = list(tags) if args.persona == "all" else [args.persona]
        live = args.feishu_mode == "live"
        summaries = {}
        latest = await repos.suggestions.latest_created_at()
        start = START
        if latest and latest >= start:
            monday = latest + timedelta(days=7 - latest.weekday())
            start = monday.replace(hour=9, minute=0, second=0, microsecond=0)
        with TemporaryDirectory(prefix="sim1-runtime-") as private:
            # The production habit detector permits one suggestion per business day
            # across scopes. Space profiles by complete weeks when they share a store.
            for slot, number in enumerate(selected):
                root = Path(private) / number
                options = {"scope_id": f"sim1-{uuid4().hex}", "start": start + timedelta(weeks=4 * slot)}
                if live:
                    options["dispatcher_check"] = live_test_dispatch
                summaries[number] = await tags[number](repos, root, **options)
                trace = root / "trace"
                if trace.is_dir():
                    shutil.copytree(trace, args.out / f"persona-{number}" / "trace")
            if not live:
                summaries["experiment_b"] = await run_without_rules(
                    repos, scope_id=f"sim1-{uuid4().hex}")
                summaries["feishu_public"] = "PENDING_FEISHU_CREDENTIALS"
        encoded = json.dumps({"backend": args.backend, "results": summaries}, ensure_ascii=False, indent=2)
        (args.out / "summary.json").write_text(encoded + "\n", encoding="utf-8")
        print(encoded)
        return int(live and summaries["1"]["status"] != "succeeded")
    finally:
        if postgres:
            await repos.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--persona", choices=("1", "2", "3", "all"), default="all")
    parser.add_argument("--backend", choices=("memory", "postgres"), default="memory")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--dsn", default=os.getenv("DARAOS_HARNESS_TEST_DSN") or os.getenv("DARAOS_HARNESS_DATABASE_DSN"))
    parser.add_argument("--feishu-mode", choices=("local", "live"), default="local")
    args = parser.parse_args(argv)
    if args.backend == "postgres" and not args.dsn:
        parser.error("PostgreSQL replay requires --dsn or a configured PostgreSQL DSN")
    if args.feishu_mode == "live":
        if args.persona != "1" or args.backend != "postgres":
            parser.error("a public Feishu acceptance run requires --persona 1 --backend postgres")
        required = ("DARAOS_HARNESS_FEISHU_APP_ID", "DARAOS_HARNESS_FEISHU_APP_SECRET", "DARAOS_HARNESS_FEISHU_TEST_RECIPIENT")
        if not all(os.environ.get(name) for name in required):
            parser.error("PENDING_FEISHU_CREDENTIALS")
    if args.out.exists() and (not args.out.is_dir() or any(args.out.iterdir())):
        parser.error("--out must be a new or empty directory")
    args.out.mkdir(parents=True, exist_ok=True)
    return asyncio.run(replay_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
