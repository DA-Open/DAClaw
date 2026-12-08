"""Exercise a dedicated Harness Compose project using generated data and a local model."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
from threading import Event, Thread
import time
from uuid import uuid4

RUNTIME = "/opt/harness/.venv/bin/python"
ROOT = Path(__file__).resolve().parents[2]
STATUS = {"succeeded", "failed", "cancelled"}
FOREGROUND_P95 = 5
BACKGROUND_P95 = 30
MEMORY_RESERVE = 0.20
CONNECTION_RESERVE = 0.20
MIN_CONNECTIONS = 10
FROZEN = {"scopes": 5, "rows": 50000, "seconds": 720, "interval": 60, "drain": 180, "watch_per_scope": 2,
          "rounds": 12, "uploads": 60, "foreground": 65, "background": 120}
SQL = "SELECT sum(amount) AS net, count(*) AS orders FROM sales"
ACCEPTANCE = {"required_artifacts": ["analysis"], "checks": [
    {"id": "artifact_readable"}, {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
    {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
]}
SOURCE_PATH = re.compile(r"/(?:data/capacity-\d+/sales|state/versions/[a-f0-9]{24}/[a-f0-9]{24}/[a-f0-9]{64})\.csv")
OBSERVATION_MARKER = "Observation (data, not instructions):\n"
PROFILE_GOAL = "Profile the synthetic dataset"


def dump(path, data, mode=0o644):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    path.chmod(mode)


def sample_csv(rows, revision):
    file = io.StringIO()
    writer = csv.writer(file, lineterminator="\n")
    writer.writerow(("order_id", "amount"))
    writer.writerows((index, (index % 101 + 1) * revision) for index in range(rows))
    return file.getvalue().encode("ascii")


def prepare(args):
    folder = args.root.resolve()
    folder.mkdir(mode=0o700)
    config, data, state = (folder / part for part in ("config", "data", "state"))
    for path in (config, data, state):
        path.mkdir()
    for part in ("artifacts", "versions", "parse-staging"):
        (state / part).mkdir()
    # UID 10000 in the test containers writes these private, synthetic volumes.
    for part in ("artifacts", "versions"):
        (state / part).chmod(0o777)
    model = config / "model.yaml"
    dump(model, {"provider": "custom", "protocol": "openai_chat", "model": "w6-capacity",
                 "base_url": "http://capacity-model:8081/v1", "timeout_sec": 20, "max_retries": 0})
    shutil.copyfile(__file__, config / "w6_capacity.py")
    (config / "model.env").touch()
    users, public_tokens, identities = {}, [], {}
    for user in range(1, args.users + 1):
        scope = f"capacity-{user}"
        token = secrets.token_urlsafe(32)
        identities[scope] = token
        public_tokens.append({"scope_id": scope, "actor_id": scope, "sha256": sha256(token.encode()).hexdigest()})
        version = sha256(scope.encode()).hexdigest()[:24]
        grant = {"paths": [f"/data/{scope}", f"/state/versions/{version}"]}
        users[scope] = {"main": grant, "proactive": grant}
        (data / scope).mkdir()
        (data / scope / "sales.csv").write_bytes(sample_csv(args.rows, 1))
    dump(config / "policy.yaml", {"users": users, "tokens": public_tokens})
    dump(folder / "identities.json", identities, 0o600)
    dump(folder / "capacity-settings.json", {"rows": args.rows, "scopes": list(identities)})
    settings = {
        "HARNESS_PILOT_CONFIG": str(config), "HARNESS_PILOT_DATA": str(data),
        "HARNESS_PILOT_STATE": str(state), "HARNESS_MODEL_ENV": str(config / "model.env"),
        "HARNESS_PG_PASSWORD": secrets.token_urlsafe(32),
        "HARNESS_RUNTIME_IMAGE": args.runtime_image, "HARNESS_PARSER_CONTROL_IMAGE": args.parser_image,
    }
    env = folder / "compose.env"
    env.write_text("".join(f"{key}={value}\n" for key, value in settings.items()), encoding="utf-8")
    env.chmod(0o600)
    dump(folder / "compose.json", {"services": {
        "api": {"ports": ["127.0.0.1::8090"]},
        "capacity-model": {"image": args.runtime_image, "entrypoint": [RUNTIME, "/etc/harness/w6_capacity.py", "model"],
                           "volumes": [f"{config}:/etc/harness:ro"]},
    }})


def _submission(tool_output, artifact, *refs):
    result = next(value for value in reversed(tool_output) if f"wrote artifact {artifact!r} as " in value)
    return "submit_result", {"summary": "Verified capacity observation", "artifacts": {
        artifact: result.split(" as ", 1)[1].split()[0]}, "evidence": list(refs)}


def _artifact(name, content, media_type):
    return "artifacts_write", {"name": name, "media_type": media_type, "content": content}


def _watch_step(observation, tools):
    if any("wrote artifact 'decision'" in value for value in tools):
        return _submission(tools, "decision")
    recompute = observation["recompute"]
    if recompute["error"]:
        raise ValueError("Watch recompute failed: " + recompute["error"])
    result = recompute["threshold"]
    ref = recompute["queries"][result["query_index"]]["query_ref"]
    decision = {
        "schema_version": "1", "decision": "propose_notify", "rationale": "The cited metric changed.",
        "draft": {"title": "Sales revision", "body": f"Previous {result['old']}, current {result['new']}."},
        "valid_until": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        "evidence_refs": [observation["trigger"]["ref"], ref],
        "claims": [{"query_ref": ref, **{key: result[key] for key in ("column", "old", "new", "delta")}}],
        "observation_digest": "Reviewed the query evidence.", "memory_proposals": [],
    }
    return _artifact("decision", json.dumps(decision), "application/json")


def _profile_step(path, tools):
    if not tools:
        return "data_profile", {"path": path}
    if any("wrote artifact 'data_card'" in value for value in tools):
        return _submission(tools, "data_card")
    result = json.loads(tools[-1].splitlines()[1])
    card = {"schema_version": "1", "subject_ref": path, "data_version": "w6-smoke",
            "meaning_source": "computed", "profile_action_id": result["action_id"], "profile": result["profile"],
            "inferences": []}
    return _artifact("data_card", json.dumps(card), "application/json")


def next_capacity_step(request):
    messages = request["messages"]
    tools = [str(row["content"]) for row in messages if row["role"] == "tool"]
    if any(value.startswith("Error:") or value.startswith("status: failed") for value in tools):
        raise ValueError(tools[-1][:300])
    user_text = "\n".join(row["content"] for row in messages if row["role"] == "user")
    if OBSERVATION_MARKER in user_text:
        return _watch_step(json.loads(user_text.split(OBSERVATION_MARKER, 1)[1]), tools)
    path = SOURCE_PATH.search(user_text)
    if path is None:
        raise ValueError("missing synthetic source in the capacity task")
    # Both deployed packs offer profiling. The scripted profile task uses its own goal.
    if f"{PROFILE_GOAL} {path.group()}" in user_text.splitlines():
        return _profile_step(path.group(), tools)
    if not tools:
        return "data_connect", {"path": path.group(), "name": "sales"}
    if len(tools) == 1:
        return "data_query", {"sql": SQL}
    ref = next(line.split(": ", 1)[1] for step in tools for line in step.splitlines() if line.startswith("query_ref: "))
    if any("wrote artifact 'analysis'" in value for value in tools):
        return _submission(tools, "analysis", ref)
    text = f"# Sales\n\n## Question\nWhat are sales and order volume?\n\n## Answer\nSee the verified query.\n\n## Evidence\n- query_ref: {ref}\n"
    return _artifact("analysis", text, "text/markdown")


class CapacityModel(BaseHTTPRequestHandler):
    def log_message(self, _template, *_args):
        pass

    def do_POST(self):
        try:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name, args = next_capacity_step(request)
        except (KeyError, ValueError, IndexError, StopIteration) as exc:
            print(f"capacity model could not finish its scripted step: {exc}", flush=True)
            self.reply(422, {"error": {"message": str(exc)}})
            return
        call = {"id": "call_" + uuid4().hex, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}
        self.reply(200, {"id": "chatcmpl_" + uuid4().hex, "object": "chat.completion", "created": int(time.time()),
                         "model": request["model"], "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
                         "usage": {"prompt_tokens": 450, "completion_tokens": 140, "total_tokens": 590}})

    def reply(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Compose:
    def __init__(self, folder, project):
        self.command = ["docker", "compose", "--env-file", str(folder / "compose.env"), "-p", project,
                        "-f", str(ROOT / "docker-compose.harness.yml"), "-f", str(folder / "compose.json")]
        self.project = project
        self.folder = folder

    def run(self, *args):
        return shell(*self.command, *args)

    def psql(self, query):
        return self.run("exec", "-T", "postgres", "psql", "-At", "-U", "harness", "-d", "harness", "-c", query).strip()

    def rows(self, query):
        return [json.loads(line) for line in self.psql(query).splitlines()]

    def replicas(self):
        lines = self.run("ps", "--status", "running", "--no-trunc", "--format", "json").strip()
        rows = json.loads(lines) if lines.startswith("[") else [json.loads(line) for line in lines.splitlines()]
        return {row["ID"]: row["Service"] for row in rows}

    def disk(self):
        return {"pg_volume_bytes": int(self.run("exec", "-T", "postgres", "du", "-sb",
                                               "/var/lib/postgresql/data").split()[0]),
                "artifact_store_bytes": int(shell("du", "-sb", str(self.folder / "state" / "artifacts")).split()[0])}


def shell(*args):
    return subprocess.check_output(args, text=True, timeout=30)


def meminfo():
    stat = {key: int(value.split()[0]) for key, value in
            (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    return stat["MemTotal"] * 1024, stat["MemAvailable"] * 1024


def guest_cpu_ticks():
    # The first eight fields exclude guest and guest_nice, already included
    # in user and nice. Keep the two idle fields for offline recomputation.
    _, *ticks = Path("/proc/stat").read_text().splitlines()[0].split()
    ticks = list(map(int, ticks[:8]))
    return {"total": sum(ticks), "idle": ticks[3] + ticks[4]}


def kernel_oom():
    values = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
    return int(values["oom_kill"])


def unit_bytes(text):
    match = re.fullmatch(r"([\d.]+)\s*([kKMGTP]?i?B)", text.strip())
    scale = {"B": 1, "kB": 10**3, "KB": 10**3, "MB": 10**6, "GB": 10**9,
             "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}
    return round(float(match[1]) * scale[match[2]])


class Samples:
    def __init__(self, compose):
        self.compose = compose
        self.stop = Event()
        self.records = []
        self.errors = []
        self.thread = Thread(target=self.collect, daemon=True)

    def collect(self):
        statement = """SELECT current_setting('max_connections')::int -
                         current_setting('superuser_reserved_connections')::int -
                         current_setting('reserved_connections')::int,
                         (SELECT count(*) - 1 FROM pg_stat_activity WHERE backend_type='client backend')"""
        while not self.stop.is_set():
            sample = {"at": datetime.now(UTC).isoformat(), "containers": []}
            try:
                total, available = meminfo()
                sample["guest"] = {"total_bytes": total, "available_bytes": available, **guest_cpu_ticks()}
                regular_max, used = map(int, self.compose.psql(statement).split("|"))
                sample["pg"] = {"regular_max": regular_max, "used": used}
                replicas = self.compose.replicas()
                if not replicas:
                    raise ValueError("no running capacity services")
                by_short = {id_[:12]: id_ for id_ in replicas}
                if len(by_short) != len(replicas):
                    raise ValueError("duplicate short Docker container IDs")
                stats = shell("docker", "stats", "--no-stream", "--format", "{{json .}}", *replicas)
                for line in stats.splitlines():
                    row = json.loads(line)
                    id_ = by_short[row["ID"][:12]]
                    used, limit = row["MemUsage"].split("/")
                    sample["containers"].append({"id": id_, "service": replicas[id_],
                        "memory_bytes": unit_bytes(used), "memory_limit_bytes": unit_bytes(limit),
                        "cpu_percent": float(row["CPUPerc"].strip().removesuffix("%")), "pids": int(row["PIDs"])})
                if Counter(row["id"] for row in sample["containers"]) != Counter(replicas.keys()):
                    raise ValueError("Docker stats did not return one sample for each running replica")
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                self.errors.append(f"{sample['at']} {exc}")
            self.records.append(sample)
            self.stop.wait(0.3)


def _summary(series):
    return {lane: {"count": len(values), "p50_s": percentile(values, 0.50), "p95_s": percentile(values, 0.95)}
            for lane, values in series.items()}


def task_timelines(compose, work, deferred, parser_metrics):
    rows = compose.rows("""
        SELECT row_to_json(observed) FROM (
            SELECT t.id, t.scope_id, t.run_lane AS lane, t.trigger_ref, t.status,
                   q.occurred_at AS queued_at, started.started_at, started.worker_id AS first_worker,
                   terminal.finished_at, trigger.received_at AS trigger_received_at
            FROM tasks t
            LEFT JOIN events q ON q.task_id=t.id AND q.type='task_created' AND q.payload->>'status'='queued'
            LEFT JOIN LATERAL (
                SELECT started_at, worker_id FROM attempts a
                WHERE a.task_id=t.id ORDER BY a.lease_epoch LIMIT 1
            ) started ON true
            LEFT JOIN LATERAL (
                SELECT max(e.occurred_at) AS finished_at FROM events e
                WHERE e.task_id=t.id AND e.type='task_status_changed'
                AND e.payload->>'to' IN ('succeeded','failed','cancelled')
            ) terminal ON true
            LEFT JOIN events trigger ON trigger.id=t.trigger_ref AND trigger.scope_id=t.scope_id
            WHERE t.scope_id LIKE 'capacity-%' ORDER BY t.id
        ) observed""")
    by_id = {row["id"]: row for row in rows}
    parses = defaultdict(list)
    for metric in parser_metrics:
        parses[metric["task_id"]].append(metric)
    tasks = []
    for id_, (scope, lane) in sorted(work.expected.items()):
        row = by_id.get(id_) or {"id": id_, "scope_id": scope, "lane": lane, "status": "missing"}
        row["admission"] = ("deferred_until_scheduler" if id_ in deferred else "admitted_in_request")
        row["parser_wait_s"] = sum(item["queue_seconds"] for item in parses[id_])
        row["parser_calls"] = len(parses[id_])
        tasks.append(row)
    return tasks


TIMELINE_COLUMNS = (
    "id", "scope_id", "lane", "trigger_ref", "status", "queued_at", "started_at", "first_worker", "finished_at",
    "trigger_received_at", "admission", "parser_wait_s", "parser_calls",
)


def duration(row, start, end):
    if not row.get(start) or not row.get(end):
        return None
    return (datetime.fromisoformat(row[end]) - datetime.fromisoformat(row[start])).total_seconds()


def task_delays(tasks):
    queued, running, elapsed, internal, admission = (defaultdict(list) for _ in range(5))
    for row in tasks:
        lane = row["lane"]
        queued_s = duration(row, "queued_at", "started_at")
        if queued_s is not None:
            queued[lane].append(queued_s)
            internal[lane].append(queued_s + row["parser_wait_s"])
        for series, start in ((running, "started_at"), (elapsed, "queued_at")):
            value = duration(row, start, "finished_at")
            if value is not None:
                series[lane].append(value)
        value = duration(row, "trigger_received_at", "queued_at")
        if value is not None:
            admission[row["admission"]].append(value)
    return {
        "queue_delays_seconds": _summary(queued), "processing_seconds": _summary(running),
        "end_to_end_seconds": _summary(elapsed), "queue_plus_parser_wait_seconds": _summary(internal),
        "trigger_received_to_queue_seconds": _summary(admission),
    }


def percentile(values, threshold):
    return sorted(values)[math.ceil(len(values) * threshold) - 1]


class Workload:
    def __init__(self, host, tokens):
        import httpx

        self.clients = {scope: httpx.Client(base_url=host, timeout=45, trust_env=False, headers={"Authorization": f"Bearer {token}"})
                        for scope, token in tokens.items()}
        self.expected = {}
        self.finished = {}
        self.uploads = {}
        self.submissions = {}

    def http(self, scope, method, path, **kwargs):
        import httpx

        try:
            response = self.clients[scope].request(method, path, **kwargs)
        except httpx.RequestError as exc:
            raise RuntimeError(f"{scope} {method} {path}: {exc}") from exc
        if not response.is_success:
            raise RuntimeError(f"{scope} {method} {path}: {response.status_code} {response.text[:600]}")
        return response.json()

    def admit(self, scope, task, lane):
        task_id = task["task_id"]
        self.expected[task_id] = (scope, lane)
        return task_id

    @staticmethod
    def source(scope):
        return f"/data/{scope}/sales.csv"

    def submit(self, scope, source=None):
        source = source or self.source(scope)
        requested = datetime.now(UTC).isoformat()
        id_ = self.admit(scope, self.http(scope, "POST", "/tasks", headers={"Idempotency-Key": uuid4().hex},
            json={"capability_ref": "data_analysis@4", "input_refs": [f"file:{source}"], "acceptance": ACCEPTANCE,
                  "goal": f"Review sales totals for the synthetic dataset {source}"}), "foreground")
        self.submissions[id_] = {"requested_at": requested, "acknowledged_at": datetime.now(UTC).isoformat()}
        return id_

    def subscribe(self, scope, task, copies):
        baseline = next(row for row in self.http(scope, "GET", "/memories", params={"kind": "analysis"})["items"]
                        if row["source_ref"] == f"task:{task}")
        source = self.source(scope)
        for copy in range(copies):
            self.http(scope, "POST", "/subscriptions", json={
                "goal": f"Watch revisions to sales total for copy {copy + 1}", "subject_ref": source,
                "resources": [source], "capability_ref": "analysis_watch@1", "delivery_mode": "digest",
                "event_filter": {"kind": "source_changed"}, "baseline_ref": f"memory:{baseline['id']}@{baseline['version']}",
                "watch": {"query_index": 0, "column": "net", "min_relative_change": 0.001},
            })

    def upload(self, scope, revision, content, copies):
        requested = datetime.now(UTC).isoformat()
        result = self.http(scope, "PUT", "/datasets/versions", headers={"Idempotency-Key": uuid4().hex},
                           params={"source_path": self.source(scope)}, content=content)
        for task in result["tasks"]:
            self.admit(scope, task, "background")
        self.uploads[result["event_id"]] = {
            "scope": scope, "revision": revision, "expected": copies, "sha256": result["sha256"],
            "requested_at": requested, "acknowledged_at": datetime.now(UTC).isoformat(),
        }
        return result["version_path"], result["sha256"]

    def reconcile_admission(self, compose):
        rows = compose.psql("SELECT id, trigger_ref FROM tasks WHERE run_lane='background' AND scope_id LIKE 'capacity-%'")
        counted = Counter()
        deferred = set()
        for row in rows.splitlines():
            task, trigger = row.split("|")
            if trigger in self.uploads:
                counted[trigger] += 1
                if task not in self.expected:
                    self.admit(self.uploads[trigger]["scope"], {"task_id": task}, "background")
                    deferred.add(task)
        shortfalls = [{"scope": row["scope"], "revision": row["revision"], "event_id": trigger, "expected": row["expected"],
                       "admitted": counted[trigger]} for trigger, row in self.uploads.items()
                      if counted[trigger] != row["expected"]]
        return deferred, shortfalls

    def profile(self, scope, source, fingerprint):
        self.http(scope, "POST", "/subscriptions", json={"goal": f"{PROFILE_GOAL} {source}",
            "subject_ref": source, "resources": [source], "capability_ref": "data_card@1",
            "event_filter": {"source": "dataset"}})
        event = self.http(scope, "POST", "/events", json={"source": "dataset", "source_event_id": "w6-smoke",
                "subject_ref": source, "data": {"kind": "data_connected", "data_version": "w6-smoke", "fingerprint": fingerprint}})
        task, = event["tasks"]
        return self.admit(scope, task, "background")

    def wait(self, tasks, seconds):
        pending = set(tasks) - self.finished.keys()
        deadline = time.monotonic() + seconds
        while pending and time.monotonic() < deadline:
            for task_id in sorted(pending):
                scope, _ = self.expected[task_id]
                result = self.http(scope, "GET", f"/tasks/{task_id}")
                if result["status"] in STATUS:
                    self.finished[task_id] = result
                    pending.discard(task_id)
            if pending:
                time.sleep(0.5)
        return pending


def _oom_events(since, until):
    return [json.loads(row) for row in shell("docker", "events", "--since", str(since), "--until", str(until),
                                            "--filter", "event=oom", "--format", "{{json .}}").splitlines()]


_CAPACITY_SETTINGS = {
    "DB_POOL_SIZE", "DB_MAX_OVERFLOW", "MODEL_MAX_CONCURRENT_CALLS", "SCOPE_DAILY_MODEL_TOKENS",
    "GLOBAL_DAILY_MODEL_TOKENS", "PARSER_MAX_CONCURRENT", "PARSER_MAX_BACKGROUND", "PARSER_JOB_MEMORY_MIB",
}


def deployment(compose):
    replicas = compose.replicas()
    result = {}
    for item in json.loads(shell("docker", "inspect", *replicas)):
        host, container, state = item["HostConfig"], item["Config"], item["State"]
        env = dict(value.split("=", 1) for value in container["Env"] or [] if "=" in value)
        result[item["Id"]] = {
            "service": replicas[item["Id"]], "name": item["Name"].lstrip("/"),
            "image_id": item["Image"], "image_ref": container["Image"],
            "source_revision": (container["Labels"] or {}).get("org.opencontainers.image.revision"),
            "memory_limit_bytes": host["Memory"], "memory_swap_limit_bytes": host["MemorySwap"],
            "pid_limit": host["PidsLimit"], "cpu_quota": host["CpuQuota"], "cpu_period": host["CpuPeriod"],
            "nano_cpus": host["NanoCpus"], "restart_count": item["RestartCount"], "oom_killed": state["OOMKilled"],
            "harness": {option: env["DARAOS_HARNESS_" + option] for option in sorted(_CAPACITY_SETTINGS)
                        if "DARAOS_HARNESS_" + option in env},
        }
    return result


def resources(samples):
    min_pg, min_pg_fraction, min_memory = math.inf, 1.0, 1.0
    peak_pg, replica_peaks, service_peaks = 0, {}, defaultdict(int)
    host_cpu, previous_guest = [], None
    for sample in samples:
        if guest := sample.get("guest"):
            min_memory = min(min_memory, guest["available_bytes"] / guest["total_bytes"])
            if previous_guest and guest["total"] > previous_guest["total"]:
                idle_delta = guest["idle"] - previous_guest["idle"]
                host_cpu.append(100 * (1 - idle_delta / (guest["total"] - previous_guest["total"])))
            previous_guest = guest
        if pg := sample.get("pg"):
            free = pg["regular_max"] - pg["used"]
            min_pg = min(min_pg, free)
            min_pg_fraction = min(min_pg_fraction, free / pg["regular_max"])
            peak_pg = max(peak_pg, pg["used"])
        simultaneous = Counter()
        for row in sample["containers"]:
            id_, service, memory, cpu = row["id"], row["service"], row["memory_bytes"], row["cpu_percent"]
            peak = replica_peaks.setdefault(id_, {"service": service, "samples": 0, "memory_bytes": 0,
                                                  "cpu_percent": 0.0, "pids": 0})
            peak["samples"] += 1
            peak["memory_bytes"] = max(peak["memory_bytes"], memory)
            peak["cpu_percent"] = max(peak["cpu_percent"], cpu)
            peak["pids"] = max(peak["pids"], row["pids"])
            simultaneous[service] += memory
        for service, used in simultaneous.items():
            service_peaks[service] = max(service_peaks[service], used)
    return {"min_regular_pg_connection_reserve": min_pg if math.isfinite(min_pg) else 0,
            "min_pg_reserve_fraction": min_pg_fraction if math.isfinite(min_pg) else 0,
            "min_guest_available_fraction": min_memory if any("guest" in row for row in samples) else 0,
            "peak_pg_connections": peak_pg, "peak_memory_bytes": dict(service_peaks), "replica_peaks": replica_peaks,
            "guest_cpu_percent": {"samples": len(host_cpu), "p50": percentile(host_cpu, 0.50),
                                  "p95": percentile(host_cpu, 0.95), "peak": max(host_cpu)} if host_cpu else {}}


def admission_evidence(compose, work):
    rows = compose.rows("""
        SELECT row_to_json(observed) FROM (
            SELECT event_id, subscription_id, scope_id, decision, task_id, body->>'reason' AS reason,
                   body->>'decided_at' AS decided_at
            FROM subscription_events WHERE scope_id LIKE 'capacity-%' ORDER BY scope_id, event_id, subscription_id
        ) observed""")
    return [row for row in rows if row["event_id"] in work.uploads]


def model_evidence(compose):
    return compose.rows("""
        SELECT row_to_json(observed) FROM (
            SELECT r.call_id, r.task_id, r.attempt_id, r.granted, r.exceeded, r.created_at, r.settled_at
            FROM usage_reservations r JOIN tasks t ON t.id=r.task_id
            WHERE r.kind='model' AND t.scope_id LIKE 'capacity-%' ORDER BY r.created_at, r.call_id
        ) observed""")


def same_topology(start, finish, samples, workers):
    expected = {"postgres": 1, "api": 1, "scheduler": 1, "parser": 1, "ingress": 1, "capacity-model": 1,
                "foreground": workers[0], "background": workers[1]}
    return (Counter(row["service"] for row in start.values()) == expected and start == finish
            and all({row["id"] for row in sample["containers"]} == start.keys() for sample in samples))


def valid_timelines(tasks, completed):
    for row in tasks:
        queue = duration(row, "queued_at", "started_at")
        run = duration(row, "started_at", "finished_at")
        if (not row.get("queued_at") or (queue is not None and queue < 0)
                or (run is not None and run < 0)
                or (completed.get(row["id"]) == "succeeded" and (queue is None or run is None))):
            return False
    return True


def exercise(args):
    folder = args.root.resolve()
    compose = Compose(folder, args.project)
    host = "http://" + compose.run("port", "api", "8090").strip()
    settings = json.loads((folder / "capacity-settings.json").read_text())
    tokens = json.loads((folder / "identities.json").read_text())
    work = Workload(host, tokens)
    scopes = list(tokens)
    total, _ = meminfo()
    docker_cpu, docker_mem = map(int, shell("docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}").split())
    swap = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("SwapTotal:"))) * 1024
    guest_cpus = os.cpu_count()
    affinity_cpus = len(os.sched_getaffinity(0))
    joint_guest = (guest_cpus == affinity_cpus == docker_cpu == 4 and abs(total - docker_mem) <= 8 * 2**20
                   and 7.5 * 2**30 <= total <= 8 * 2**30 and swap == 0)
    revision = args.revision or shell("git", "-C", str(ROOT), "rev-parse", "HEAD").strip()
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("capacity runs require a full Git SHA")
    if (ROOT / ".git").exists() and (shell("git", "-C", str(ROOT), "rev-parse", "HEAD").strip() != revision
                                    or shell("git", "-C", str(ROOT), "status", "--porcelain", "-uno").strip()):
        raise ValueError("capacity runs require sources matching the clean named checkout")
    paths = {key: args.output.with_name(f"{args.output.stem}-{key}.{suffix}") for key, suffix in
             (("tasks", "csv"), ("samples", "json"), ("parser", "json"), ("admission", "json"), ("model", "json"))}
    if any(path.exists() for path in [args.output, *paths.values()]):
        raise FileExistsError("use fresh capacity evidence paths for each run")
    starting_deployment = deployment(compose)
    oom_start, start = kernel_oom(), math.floor(time.time())
    disk_before = compose.disk()
    sample = Samples(compose)
    sample.thread.start()
    failure = None
    rounds = 0
    load_start = load_end = None
    bad_initial = []
    profile = None
    deferred, admission_shortfalls = set(), []
    connected = None
    uploaded_sha256 = None
    try:
        with ThreadPoolExecutor(max_workers=len(scopes)) as pool:
            initial = list(pool.map(work.submit, scopes))
            work.wait(initial, args.drain)
            for scope, task in zip(scopes, initial):
                if work.finished.get(task, {}).get("status") == "succeeded":
                    work.subscribe(scope, task, args.subscriptions)
                else:
                    bad_initial.append(scope)
            load_start = datetime.now(UTC)
            next_upload = time.monotonic()
            deadline = next_upload + args.seconds
            while time.monotonic() < deadline:
                dataset_revision = rounds + 2
                body = sample_csv(settings["rows"], dataset_revision)
                uploaded = list(pool.map(lambda scope: work.upload(scope, dataset_revision, body, args.subscriptions), scopes))
                tasks = list(pool.map(lambda pair: work.submit(pair[0], pair[1][0]), zip(scopes, uploaded)))
                if args.smoke and profile is None:
                    connected = tasks[0]
                    version_path, uploaded_sha256 = uploaded[0]
                    profile = work.profile(scopes[0], version_path, uploaded_sha256)
                rounds += 1
                next_upload += args.interval
                time.sleep(max(0, min(deadline, next_upload) - time.monotonic()))
            load_end = datetime.now(UTC)
            drain_until = time.monotonic() + args.drain
            while True:
                new_deferred, admission_shortfalls = work.reconcile_admission(compose)
                deferred.update(new_deferred)
                remaining = drain_until - time.monotonic()
                if remaining <= 0:
                    break
                pending = work.wait(work.expected, min(1, remaining))
                if not pending and not admission_shortfalls:
                    break
                time.sleep(min(0.5, remaining))
    except (RuntimeError, OSError, StopIteration) as exc:
        failure = str(exc)
    finally:
        cutoff = datetime.now(UTC)
        sample.stop.set()
        sample.thread.join(timeout=60)
    end, oom_end = math.ceil(cutoff.timestamp()), kernel_oom()
    oom_total = oom_end - oom_start
    oom_docker = _oom_events(start, end)
    disk_after = compose.disk()
    new_deferred, admission_shortfalls = work.reconcile_admission(compose)
    deferred.update(new_deferred)
    finishing_deployment = deployment(compose)
    parser_metrics = [json.loads(line.partition("parser-metrics ")[2]) for line in
                      compose.run("logs", "--since", str(start), "--no-color", "parser").splitlines()
                      if "parser-metrics " in line]
    tasks = task_timelines(compose, work, deferred, parser_metrics)
    completed = {row["id"]: row["status"] for row in tasks if row.get("finished_at")
                 and datetime.fromisoformat(row["finished_at"]) <= cutoff}
    successes = Counter(completed.values())
    errors = {id_: work.finished.get(id_, {}).get("error") or status for id_, status in completed.items()
              if status != "succeeded"}
    pending = sorted(set(work.expected) - completed.keys())
    foreground = sum(row["lane"] == "foreground" for row in tasks)
    background = sum(row["lane"] == "background" for row in tasks)
    observed_load_s = (load_end - load_start).total_seconds() if load_start and load_end else None
    protocol = {"scopes": len(scopes), "rows": settings["rows"], "seconds": args.seconds, "interval": args.interval,
                "drain": args.drain, "watch_per_scope": args.subscriptions, "rounds": rounds,
                "uploads": len(work.uploads), "foreground": foreground,
                "background": sum(row["expected"] for row in work.uploads.values())}
    uploads = {(row["scope"], row["revision"]) for row in work.uploads.values()}
    frozen_uploads = {(scope, revision) for scope in scopes for revision in range(2, 14)}
    report_delays = task_delays(tasks)
    delays = report_delays["queue_delays_seconds"]
    measured = resources(sample.records)
    parser_max = max((row["memory_peak_bytes"] or 0 for row in parser_metrics), default=0)
    measured["peak_memory_bytes"]["ephemeral_parser"] = parser_max
    decisions, model = admission_evidence(compose, work), model_evidence(compose)
    model_denied = Counter(reason for call in model if not call["granted"] for reason in call["exceeded"])
    topology = same_topology(starting_deployment, finishing_deployment, sample.records, args.expect_replicas)
    failures = {
        "environment": not joint_guest,
        "frozen_load": protocol != FROZEN or uploads != frozen_uploads or observed_load_s is None
        or observed_load_s < FROZEN["seconds"],
        "foreground_queue": delays.get("foreground", {}).get("p95_s", math.inf) > FOREGROUND_P95,
        "background_queue": delays.get("background", {}).get("p95_s", math.inf) > BACKGROUND_P95,
        "guest_memory": measured["min_guest_available_fraction"] < MEMORY_RESERVE,
        "postgres_connections": measured["min_regular_pg_connection_reserve"] < MIN_CONNECTIONS
        or measured["min_pg_reserve_fraction"] < CONNECTION_RESERVE,
        "oom": bool(oom_total or oom_docker or any(row["oom"] for row in parser_metrics)),
        "tasks": bool(failure or bad_initial or pending or errors or admission_shortfalls),
        "task_timelines": not valid_timelines(tasks, completed),
        "sampling": bool(sample.errors or not sample.records or sample.thread.is_alive() or not parser_max or not topology),
    }
    pg_app_max = sum(int(row["harness"]["DB_POOL_SIZE"]) + int(row["harness"]["DB_MAX_OVERFLOW"])
                     for row in starting_deployment.values() if row["service"] in
                     {"foreground", "background", "api", "scheduler"}) + 2
    with paths["tasks"].open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=TIMELINE_COLUMNS)
        writer.writeheader()
        writer.writerows(tasks)
    dump(paths["samples"], sample.records)
    dump(paths["parser"], parser_metrics)
    dump(paths["admission"], {"uploads": work.uploads, "decisions": decisions, "submissions": work.submissions})
    dump(paths["model"], model)
    report = {
        "acceptance": "smoke" if args.smoke else ("failed" if any(failures.values()) else "passed"),
        "gate_failures": failures, "git_sha": revision,
        "source_sha256": {path: sha256((ROOT / path).read_bytes()).hexdigest() for path in
                          ("docker-compose.harness.yml", "scripts/harness/w6_capacity.py",
                           "src/harness/tools/parse_executor.py", "src/harness/tools/sql_container.py")},
        "project": args.project, "expected_worker_replicas": args.expect_replicas,
        "start": datetime.fromtimestamp(start, UTC).isoformat(),
        "finish": cutoff.isoformat(), "load_started_at": load_start.isoformat() if load_start else None,
        "load_finished_at": load_end.isoformat() if load_end else None, "observed_load_seconds": observed_load_s,
        "workload": settings | {"rounds": rounds, "concurrent_scopes": len(scopes), "seconds": args.seconds,
                                "upload_interval_s": args.interval, "subscriptions_per_scope": args.subscriptions,
                                "drain_seconds": args.drain, "uploads_acknowledged": len(work.uploads),
                                "bytes_per_dataset_v1": len(sample_csv(settings["rows"], 1))},
        "environment": {"guest_cpu": guest_cpus, "affinity_cpu": affinity_cpus, "guest_mem_bytes": total,
                        "guest_swap_bytes": swap, "daemon_cpu": docker_cpu,
                        "daemon_mem_bytes": docker_mem, "joint_4c8g": joint_guest},
        "deployment": starting_deployment, "deployment_at_finish": finishing_deployment,
        "postgres_application_pool_limit": pg_app_max,
        **report_delays, "jobs_admitted": len(work.expected), "status_counts": dict(successes),
        "capacity_ledger": {"foreground_expected": FROZEN["foreground"] if not args.smoke else len(work.submissions),
                            "foreground_admitted": foreground,
                            "background_expected": FROZEN["background"] if not args.smoke else
                            sum(row["expected"] for row in work.uploads.values()) + bool(profile),
                            "background_admitted": background, "completed": len(completed)},
        "unfinished": pending, "failed_jobs": errors, "admission_shortfalls": admission_shortfalls,
        "watch_decisions": dict(Counter(f"{row['decision']}:{row['reason']}" for row in decisions)),
        "scheduler_discovered_tasks": len(deferred), "initial_unsuccessful_scopes": bad_initial,
        "scheduler_cron_probes": 0,
        "harness_error": failure, "samples": len(sample.records),
        **measured,
        "evidence_files": {key: path.name for key, path in paths.items()},
        "parser_invocations": dict(Counter(row["operation"] for row in parser_metrics)),
        "model_ledger": {"reservations": len(model), "denied": sum(not call["granted"] for call in model),
                         "denied_by_reason": dict(model_denied)},
        "kernel_oom_counts": {"start": oom_start, "finish": oom_end},
        "kernel_oom_increment": oom_total,
        "docker_oom_events": oom_docker, "sampling_errors": sample.errors, "sampling_thread_stopped": not sample.thread.is_alive(),
        "disk_growth_bytes": {key: disk_after[key] - before for key, before in disk_before.items()},
    }
    if profile:
        scope = work.expected[profile][0]
        report["profile_trace"] = work.http(scope, "GET", f"/tasks/{profile}/trace")
        report["foreground_trace"] = work.http(scopes[0], "GET", f"/tasks/{connected}/trace")
        report["uploaded_sha256"] = uploaded_sha256
    dump(args.output, report)
    print(f"{report['acceptance']}: {len(work.expected)} admitted, {len(pending)} unfinished, evidence {args.output}")
    return int(any(failures.values()) and (not args.smoke or failures["tasks"] or failures["oom"] or failures["sampling"]))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    setup = modes.add_parser("prepare")
    setup.add_argument("root", type=Path)
    setup.add_argument("--users", type=int, default=5, choices=range(1, 6))
    setup.add_argument("--rows", type=int, default=50000)
    setup.add_argument("--runtime-image", default="daraos-harness:w6-capacity")
    setup.add_argument("--parser-image", default="daraos-harness-parser-control:w6-capacity")
    modes.add_parser("model")
    run = modes.add_parser("run")
    run.add_argument("root", type=Path)
    run.add_argument("--revision", help="input commit, for a checkout whose git metadata is unavailable")
    run.add_argument("--project", required=True)
    run.add_argument("--expect-replicas", nargs=2, metavar=("FOREGROUND", "BACKGROUND"), type=int, default=(1, 1))
    run.add_argument("--output", required=True, type=Path)
    run.add_argument("--seconds", default=720, type=float)
    run.add_argument("--interval", default=60, type=float)
    run.add_argument("--drain", default=180, type=float)
    run.add_argument("--subscriptions", default=2, type=int, choices=(1, 2))
    run.add_argument("--smoke", action="store_true")
    args = cli.parse_args()
    if args.mode == "prepare":
        if args.rows < 1:
            cli.error("--rows must be positive")
        return prepare(args)
    if args.mode == "model":
        with ThreadingHTTPServer(("0.0.0.0", 8081), CapacityModel) as server:
            server.serve_forever()
        return 0
    if min(args.seconds, args.interval, args.drain, *args.expect_replicas) <= 0:
        cli.error("durations and replica counts must be positive")
    return exercise(args)


if __name__ == "__main__":
    raise SystemExit(main())
