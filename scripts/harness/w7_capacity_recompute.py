"""Independently verify a W7 capacity report against its CSV and raw JSON."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime
import json
from pathlib import Path


def moment(text):
    return datetime.fromisoformat(text)


def quantiles(values):
    ranked = sorted(values)
    size = len(values)
    return {"count": size, "p50_s": ranked[(50 * size - 1) // 100], "p95_s": ranked[(95 * size - 1) // 100]}


def compute(report_path):
    report = json.loads(report_path.read_text(encoding="utf-8"))

    def evidence(key):
        return report_path.parent / Path(report["evidence_files"][key]).name

    with evidence("tasks").open(encoding="utf-8", newline="") as stream:
        tasks = list(csv.DictReader(stream))
    samples = json.loads(evidence("samples").read_text(encoding="utf-8"))
    parsers = json.loads(evidence("parser").read_text(encoding="utf-8"))
    model = json.loads(evidence("model").read_text(encoding="utf-8"))
    admissions = json.loads(evidence("admission").read_text(encoding="utf-8"))
    uploads, decisions = admissions["uploads"], admissions["decisions"]
    completed, pending, candidate = Counter(), [], defaultdict(list)
    by_lane, per_upload = Counter(), Counter()
    for task in tasks:
        by_lane[task["lane"]] += 1
        if task["lane"] == "background" and task["trigger_ref"] in uploads:
            per_upload[task["trigger_ref"]] += 1
        if task["finished_at"] and moment(task["finished_at"]) <= moment(report["finish"]):
            completed[task["status"]] += 1
        else:
            pending.append(task["id"])
        if task["queued_at"] and task["started_at"]:
            seconds = (moment(task["started_at"]) - moment(task["queued_at"])).total_seconds()
            candidate[task["lane"]].append(seconds)
    queue = {lane: quantiles(values) for lane, values in candidate.items()}
    elapsed = [task for task in tasks if task["finished_at"] and task["started_at"]]
    processing = defaultdict(list)
    for task in elapsed:
        processing[task["lane"]].append((moment(task["finished_at"]) - moment(task["started_at"])).total_seconds())
    shortfalls = [{"scope": data["scope"], "revision": data["revision"], "event_id": event,
                   "expected": data["expected"], "admitted": per_upload[event]}
                  for event, data in uploads.items() if per_upload[event] != data["expected"]]
    min_ram = min((row["guest"]["available_bytes"] / row["guest"]["total_bytes"]
                   for row in samples if "guest" in row), default=0)
    pg = [(row["pg"]["regular_max"], row["pg"]["used"]) for row in samples if "pg" in row]
    free = min((limit - count for limit, count in pg), default=0)
    free_fraction = min((1 - count / limit for limit, count in pg), default=0)
    peaks = {}
    for sample in samples:
        for replica in sample["containers"]:
            row = peaks.setdefault(replica["id"], {"service": replica["service"], "samples": 0,
                                                   "memory_bytes": 0, "cpu_percent": 0, "pids": 0})
            row["samples"] += 1
            for key in ("memory_bytes", "cpu_percent", "pids"):
                row[key] = max(row[key], replica[key])
    refused = [record for record in model if record["granted"] is False]
    model_ledger = {"reservations": len(model), "denied": len(refused),
                    "denied_by_reason": dict(Counter(reason for row in refused for reason in row["exceeded"]))}
    kernel = report["kernel_oom_counts"]
    oom = kernel["finish"] - kernel["start"]
    expected_evidence = {
        "queue_delays_seconds": queue,
        "processing_seconds": {lane: quantiles(values) for lane, values in processing.items()},
        "min_guest_available_fraction": min_ram, "min_regular_pg_connection_reserve": free,
        "min_pg_reserve_fraction": free_fraction, "admission_shortfalls": shortfalls,
        "replica_peaks": peaks, "model_ledger": model_ledger, "kernel_oom_increment": oom,
        "watch_decisions": dict(Counter(row["decision"] + ":" + str(row["reason"]) for row in decisions)),
        "samples": len(samples), "jobs_admitted": len(tasks), "status_counts": dict(completed),
        "unfinished": sorted(pending),
    }
    errors = [key for key, value in expected_evidence.items()
              if not (abs(value - report[key]) <= 1e-12 if isinstance(value, float) else value == report[key])]
    if len({task["id"] for task in tasks}) != len(tasks):
        errors.append("duplicate task IDs")
    ledger = report["capacity_ledger"]
    if (ledger["foreground_admitted"], ledger["background_admitted"], ledger["completed"]) != (
        by_lane["foreground"], by_lane["background"], sum(completed.values())
    ):
        errors.append("task ledger")
    environment, workload = report["environment"], report["workload"]
    frozen = (workload["rows"], workload["rounds"], workload["seconds"], workload["upload_interval_s"],
              workload["drain_seconds"], workload["subscriptions_per_scope"],
              workload["concurrent_scopes"], len(uploads), by_lane["foreground"]) == (
                  50000, 12, 720, 60, 180, 2, 5, 60, 65)
    frozen = (frozen and (report["observed_load_seconds"] or 0) >= 720
              and sum(row["expected"] for row in uploads.values()) == 120
              and {(row["scope"], row["revision"]) for row in uploads.values()}
              == {(scope, n) for scope in workload["scopes"] for n in range(2, 14)})
    gates = {
        "frozen_load": not frozen,
        "foreground_queue": queue.get("foreground", {}).get("p95_s", float("inf")) > 5,
        "background_queue": queue.get("background", {}).get("p95_s", float("inf")) > 30,
        "guest_memory": min_ram < 0.20,
        "postgres_connections": free < 10 or free_fraction < 0.20,
        "oom": bool(oom or report["docker_oom_events"] or any(row["oom"] for row in parsers)),
        "tasks": bool(report["harness_error"] or report["initial_unsuccessful_scopes"] or pending or shortfalls
                      or any(status != "succeeded" for status in completed)),
        "environment": not (
            environment["guest_cpu"] == environment["affinity_cpu"] == environment["daemon_cpu"] == 4
            and environment["guest_swap_bytes"] == 0
            and 7.5 * 2**30 <= environment["guest_mem_bytes"] <= 8 * 2**30
            and abs(environment["guest_mem_bytes"] - environment["daemon_mem_bytes"]) <= 8 * 2**20
        ),
    }
    started = report["deployment"]
    fg_replicas, bg_replicas = report["expected_worker_replicas"]
    counts = Counter(row["service"] for row in started.values())
    topology = (counts == Counter(postgres=1, api=1, scheduler=1, parser=1, ingress=1,
                                 foreground=fg_replicas, background=bg_replicas, **{"capacity-model": 1})
                and started == report["deployment_at_finish"]
                and all(Counter(row["id"] for row in sample["containers"]) == Counter(started.keys())
                        for sample in samples))
    gates["sampling"] = bool(not topology or not samples or report["sampling_errors"]
                             or not report["sampling_thread_stopped"]
                             or not any(row["memory_peak_bytes"] for row in parsers))
    gates["task_timelines"] = any(
        not row["queued_at"] or (row["started_at"] and moment(row["started_at"]) < moment(row["queued_at"]))
        or (row["finished_at"] and row["started_at"] and moment(row["finished_at"]) < moment(row["started_at"]))
        or (row["status"] == "succeeded" and row["id"] not in pending and not row["started_at"]) for row in tasks
    )
    errors.extend(f"gate {name}" for name, failed in gates.items() if failed != report["gate_failures"][name])
    if report["acceptance"] != "smoke":
        if ledger["foreground_expected"] != 65 or ledger["background_expected"] != 120:
            errors.append("frozen task denominators")
        if (report["acceptance"] == "passed") != (not any(report["gate_failures"].values())):
            errors.append("acceptance")
    return {"git_sha": report["git_sha"], "acceptance": report["acceptance"], "discrepancies": errors,
            "capacity_ledger": ledger, "queues": queue, "model_ledger": model_ledger,
            "minimum_pg_slots": free, "minimum_guest_memory_fraction": min_ram, "kernel_oom_increment": oom}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("report", type=Path)
    result = compute(cli.parse_args().report)
    print(json.dumps(result, indent=2))
    return int(bool(result["discrepancies"]))


if __name__ == "__main__":
    raise SystemExit(main())
