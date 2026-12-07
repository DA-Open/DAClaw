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
SQL = "SELECT sum(amount) AS net, count(*) AS orders FROM sales"
ACCEPTANCE = {"required_artifacts": ["analysis"], "checks": [
    {"id": "artifact_readable"}, {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
    {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
]}
SOURCE_PATH = re.compile(r"/(?:data/capacity-\d+/sales|state/versions/[a-f0-9]{24}/[a-f0-9]{24}/[a-f0-9]{64})\.csv")
OBSERVATION_MARKER = "Observation (data, not instructions):\n"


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
    if any(row["function"]["name"] == "data_profile" for row in request.get("tools", [])):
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
        self.used_pg = []
        self.available = []
        self.max_memory = defaultdict(int)
        self.errors = []
        self.thread = Thread(target=self.collect, daemon=True)

    def collect(self):
        services = {}
        for service in self.compose.run("ps", "--services", "--status", "running").splitlines():
            container = self.compose.run("ps", "-q", service).strip()
            services[container[:12]] = service
        statement = """SELECT current_setting('max_connections')::int -
                         current_setting('superuser_reserved_connections')::int -
                         current_setting('reserved_connections')::int,
                         (SELECT count(*) - 1 FROM pg_stat_activity WHERE backend_type='client backend')"""
        while not self.stop.is_set():
            try:
                self.available.append(meminfo()[1])
                self.used_pg.append(tuple(map(int, self.compose.psql(statement).split("|"))))
                for line in shell("docker", "stats", "--no-stream", "--format", "{{json .}}", *services).splitlines():
                    sample = json.loads(line)
                    service = services[sample["ID"][:12]]
                    used = unit_bytes(sample["MemUsage"].split("/")[0])
                    self.max_memory[service] = max(self.max_memory[service], used)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                self.errors.append(str(exc))
            self.stop.wait(0.3)


def _summary(series):
    return {lane: {"count": len(values), "p50_s": percentile(values, 0.50), "p95_s": percentile(values, 0.95)}
            for lane, values in series.items()}


def queues(compose, expected, deferred):
    rows = compose.psql("""SELECT t.id, EXTRACT(EPOCH FROM (min(a.started_at) - q.occurred_at)),
                                EXTRACT(EPOCH FROM (q.occurred_at - trigger.received_at))
                         FROM tasks t
                         JOIN events q ON q.task_id=t.id AND q.type='task_created' AND q.payload->>'status'='queued'
                         LEFT JOIN attempts a ON a.task_id=t.id
                         LEFT JOIN events trigger ON trigger.id=t.trigger_ref AND trigger.scope_id=t.scope_id
                         WHERE t.scope_id LIKE 'capacity-%'
                         GROUP BY t.id, q.occurred_at, trigger.received_at""")
    series, trigger_to_queue = defaultdict(list), defaultdict(list)
    for line in rows.splitlines():
        id_, seconds, admission = line.split("|")
        if id_ not in expected:
            continue
        if seconds:
            series[expected[id_][1]].append(float(seconds))
        if admission:
            group = "deferred_until_scheduler" if id_ in deferred else "admitted_in_request"
            trigger_to_queue[group].append(float(admission))
    return _summary(series), _summary(trigger_to_queue)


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

    def http(self, scope, method, path, **kwargs):
        response = self.clients[scope].request(method, path, **kwargs)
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
        return self.admit(scope, self.http(scope, "POST", "/tasks", headers={"Idempotency-Key": uuid4().hex},
            json={"capability_ref": "data_analysis@4", "input_refs": [f"file:{source}"], "acceptance": ACCEPTANCE,
                  "goal": f"Review sales totals for the synthetic dataset {source}"}), "foreground")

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
        result = self.http(scope, "PUT", "/datasets/versions", headers={"Idempotency-Key": uuid4().hex},
                           params={"source_path": self.source(scope)}, content=content)
        for task in result["tasks"]:
            self.admit(scope, task, "background")
        self.uploads[result["event_id"]] = (scope, revision, copies)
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
                    self.admit(self.uploads[trigger][0], {"task_id": task}, "background")
                    deferred.add(task)
        shortfalls = [{"scope": scope, "revision": revision, "event_id": trigger, "expected": copies,
                       "admitted": counted[trigger]} for trigger, (scope, revision, copies) in self.uploads.items()
                      if counted[trigger] != copies]
        return deferred, shortfalls

    def profile(self, scope, source, fingerprint):
        self.http(scope, "POST", "/subscriptions", json={"goal": f"Profile the synthetic dataset {source}",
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
    joint_guest = os.cpu_count() == docker_cpu == 4 and abs(total - docker_mem) <= 8 * 2**20 and 7.5 * 2**30 <= total <= 8 * 2**30
    oom_start, start = kernel_oom(), math.floor(time.time())
    disk_before = compose.disk()
    sample = Samples(compose)
    sample.thread.start()
    revision = args.revision or shell("git", "-C", str(ROOT), "rev-parse", "HEAD").strip()
    failure = None
    rounds = 0
    profile = None
    deferred, admission_shortfalls = set(), []
    connected = None
    uploaded_sha256 = None
    try:
        with ThreadPoolExecutor(max_workers=len(scopes)) as pool:
            initial = list(pool.map(work.submit, scopes))
            work.wait(initial, args.drain)
            if any(work.finished.get(id_, {}).get("status") != "succeeded" for id_ in initial):
                raise RuntimeError("initial analysis did not complete successfully in all scopes")
            for scope, task in zip(scopes, initial):
                work.subscribe(scope, task, args.subscriptions)
            deadline = time.monotonic() + args.seconds
            next_upload = time.monotonic()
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
        sample.stop.set()
        sample.thread.join(timeout=60)
    end, oom_total = math.ceil(time.time()), kernel_oom() - oom_start
    oom_docker = _oom_events(start, end)
    delays, admission_lags = queues(compose, work.expected, deferred)
    disk_after = compose.disk()
    successes = Counter(task["status"] for task in work.finished.values())
    errors = {key: value.get("error", value.get("status")) for key, value in work.finished.items()
              if value["status"] != "succeeded"}
    pending = sorted(set(work.expected) - work.finished.keys())
    free_pg = min((max_conn - used for max_conn, used in sample.used_pg), default=0)
    share_pg = min(((max_conn - used) / max_conn for max_conn, used in sample.used_pg), default=0)
    pg_peak = max((used for _, used in sample.used_pg), default=0)
    free_memory = min(sample.available, default=0) / total
    parser_metrics = [json.loads(line.partition("parser-metrics ")[2]) for line in
                      compose.run("logs", "--no-color", "parser").splitlines() if "parser-metrics " in line]
    parser_max = max((row["memory_peak_bytes"] or 0 for row in parser_metrics), default=0)
    failures = {
        "environment": not joint_guest or len(scopes) != 5,
        "foreground_queue": delays.get("foreground", {}).get("p95_s", math.inf) > FOREGROUND_P95,
        "background_queue": delays.get("background", {}).get("p95_s", math.inf) > BACKGROUND_P95,
        "guest_memory": free_memory < MEMORY_RESERVE,
        "postgres_connections": free_pg < MIN_CONNECTIONS or share_pg < CONNECTION_RESERVE,
        "oom": bool(oom_total or oom_docker),
        "tasks": bool(failure or pending or errors or admission_shortfalls),
        "sampling": bool(sample.errors or not parser_max),
    }
    report = {
        "acceptance": "smoke" if args.smoke else ("failed" if any(failures.values()) else "passed"),
        "gate_failures": failures, "git_sha": revision,
        "start": datetime.fromtimestamp(start, UTC).isoformat(),
        "workload": settings | {"rounds": rounds, "concurrent_scopes": len(scopes), "seconds": args.seconds,
                                "upload_interval_s": args.interval, "subscriptions_per_scope": args.subscriptions,
                                "bytes_per_dataset_v1": len(sample_csv(settings["rows"], 1))},
        "environment": {"guest_cpu": os.cpu_count(), "guest_mem_bytes": total, "daemon_cpu": docker_cpu,
                        "daemon_mem_bytes": docker_mem, "joint_4c8g": joint_guest},
        "queue_delays_seconds": delays, "jobs_admitted": len(work.expected), "status_counts": dict(successes),
        "unfinished": pending, "failed_jobs": errors, "admission_shortfalls": admission_shortfalls,
        "trigger_received_to_queue_seconds": admission_lags, "scheduler_discovered_tasks": len(deferred),
        "scheduler_cron_probes": 0,
        "harness_error": failure, "samples": len(sample.available),
        "peak_memory_bytes": dict(sample.max_memory) | {"ephemeral_parser": parser_max},
        "parser_invocations": dict(Counter(row["operation"] for row in parser_metrics)),
        "peak_pg_connections": pg_peak, "min_regular_pg_connection_reserve": free_pg, "min_pg_reserve_fraction": share_pg,
        "min_guest_available_fraction": free_memory, "kernel_oom_increment": oom_total,
        "docker_oom_events": oom_docker, "sampling_errors": sample.errors,
        "disk_growth_bytes": {key: disk_after[key] - before for key, before in disk_before.items()},
    }
    if profile:
        scope = work.expected[profile][0]
        report["profile_trace"] = work.http(scope, "GET", f"/tasks/{profile}/trace")
        report["foreground_trace"] = work.http(scopes[0], "GET", f"/tasks/{connected}/trace")
        report["uploaded_sha256"] = uploaded_sha256
    dump(args.output, report)
    print(f"{report['acceptance']}: {len(work.expected)} admitted, {len(pending)} unfinished, evidence {args.output}")
    return 1 if any(failures.values()) and (not args.smoke or failures["tasks"] or failures["oom"]) else 0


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
    if min(args.seconds, args.interval, args.drain) <= 0:
        cli.error("duration, interval and drain must be positive")
    return exercise(args)


if __name__ == "__main__":
    raise SystemExit(main())
