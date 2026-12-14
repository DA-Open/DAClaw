"""PARE and HALO discovery plus an isolated Dara scheduled-notice replay."""
import ast
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from harness.personal.web_page import PageSnapshot
from harness.runtime.models import ScriptedModelAdapter

from .events import ENDPOINT, SOURCE
from .session import product_session

PARE_REV = "261149914a9e9dcacb12de620575c691d50e3c2e"
HALO_REV = "696b8e8f3f2cb27b1b43583e15c4a6ba7827fd7a"
HALO_HF_REV = "bff0ae1442640f7bb5fb7630f5b8e20f09a90b0a"
PARE_FIXTURES = Path("tests/trajectory/fixtures")
_MAX_TRACES = 5
_MAX_EVENTS = 12
_MAX_JSON_BYTES = 4_000_000
_PARE_FIELDS = ("title", "subject", "content", "message", "description", "start_datetime", "end_datetime")
_HALO_FIELDS = ("title", "subject", "body", "description", "message", "text", "start_time", "end_time", "status")


@dataclass(frozen=True)
class Observation:
    event: str
    timestamp: str
    action: str
    fields: dict[str, str]


def _load(path):
    if path.stat().st_size > _MAX_JSON_BYTES:
        raise ValueError("replay input exceeds the JSON size bound")
    return json.loads(path.read_text(encoding="utf-8"))


def _projection(payload, keys):
    return {key: payload[key][:800] for key in keys if isinstance(payload.get(key), str)}


def pare_observations(raw):
    """Record only environment events, excluding user/agent proposals, actions and labels."""
    observations = []
    for item in raw["world_logs"]:
        row = json.loads(item) if isinstance(item, str) else item
        if row.get("event_type") == "ENV":
            observations.append(Observation(
                event=row["id"], timestamp=datetime.fromtimestamp(row["timestamp"], tz=timezone.utc).isoformat(),
                action=row["content"], fields=_projection(row["input"] or {}, _PARE_FIELDS),
            ))
    return sorted(observations, key=lambda event: event.timestamp)


def halo_observations(raw):
    """Select event-prefix facts without scenario descriptions or prior model/action labels."""
    return [
        Observation(event=key, timestamp=row["time"], action=row["app"] + "." + row["function"],
                    fields=_projection(row["parameter"], _HALO_FIELDS))
        for key, row in raw["events"].items()
    ]


def _pinned_source(dataset, data):
    leaf = ("pare-" + PARE_REV) if dataset == "pare" else ("HALO-" + HALO_REV)
    identity = "LICENSE" if dataset == "pare" else "benchmark_plan.json"
    for parent in (data, data / dataset, data / "official" / dataset):
        candidate = parent if parent.name == leaf else parent / leaf
        if (candidate / identity).is_file():
            return candidate
    raise FileNotFoundError(f"missing extracted official snapshot {leaf} under {data}")


def _halo_cases(path):
    return sorted(path.glob("domains/*/instances/*/scenarios/*/*.json"))


def _inspect(dataset, path):
    if dataset == "pare":
        split = (path / "data/splits/full.txt").read_text(encoding="utf-8").splitlines()
        tasks = [name.strip() for name in split if name.strip()]
        module_root = path / "pare/scenarios/benchmark"
        registrations = Counter()
        for module in module_root.glob("*.py"):
            parsed = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
            for node in ast.walk(parsed):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "register_scenario" and node.args
                        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                    registrations[node.args[0].value] += 1
        if (len(tasks) != len(set(tasks)) or any(registrations[name] != 1 for name in tasks)):
            raise ValueError("official PARE split and scenario registrations do not match")
        return {"snapshot": PARE_REV, "license": "MIT", "official_cases": len(tasks),
                "recorded_trace_fixtures": len(list(path.joinpath(PARE_FIXTURES).glob("*.json")))}
    cases = _halo_cases(path)
    return {"snapshot": HALO_REV, "annotations_snapshot": HALO_HF_REV,
            "license": "unspecified in published GitHub and Hugging Face metadata",
            "official_cases": len(cases), "official_checkpoints": sum(len(_load(file)["events"]) for file in cases)}


def _formal_block(dataset):
    if dataset == "pare":
        return {"status": "blocked", "formal": False, "model_calls": 0,
                "reason": "Dara has no connection to the PARE mobile-app state machines, live simulated-user "
                          "proposal/accept/execute loop, or their final state oracle. The fixture replay only "
                          "checks Dara's existing opt-in scheduling/notification path.",
                "upstream_command": "pare benchmark run --split full --observe-model <model> "
                                    "--execute-model <model> --user-model <simulator-model> --runs 3",
                "official_metrics": ["task success", "proposed actions", "user accepts/rejects",
                                     "proactive execution success", "intervention/read costs"]}
    return {"status": "blocked", "formal": False, "model_calls": 0,
            "reason": "The live Arena inspection/action tools are not part of Dara's scheduled observation API, "
                      "and HALO-8K labels historical responses only. New action/timing/acceptability annotation "
                      "requires the Arena interaction bridge and independent human evaluation.",
            "upstream_command": "python -B -m evaluation.runner --model <model-id>",
            "official_metrics": ["action level", "acceptability", "timing", "intensity", "retrieval rounds",
                                 "reasoning tokens"]}


def _render_prefix(events):
    # Test transport receives public projected facts only. The scheduler compares
    # snapshots and makes its actual delivery decision without score labels.
    return json.dumps(
        [{"event": row.event, "time": row.timestamp, "action": row.action, "fields": row.fields} for row in events],
        ensure_ascii=False, sort_keys=True,
    )


async def replay(root, observations):
    """Exercise ordinary schedule creation, event polling, dedup and inbox delivery."""
    if not observations or len(observations) > _MAX_EVENTS:
        raise ValueError("Dara replay needs one to twelve public observations")
    now = datetime(2030, 7, 1, 0, 10, tzinfo=timezone.utc)
    snapshots = [_render_prefix(())]
    for index in range(1, len(observations) + 1):
        value = _render_prefix(observations[:index])
        snapshots.extend((value, value))
    reads, counts = [], []
    text = snapshots[0]
    model = ScriptedModelAdapter()

    async def reader(url):
        if url != SOURCE:
            raise AssertionError("only the staged replay source may be read")
        fingerprint = sha256(text.encode()).hexdigest()
        reads.append(fingerprint)
        return PageSnapshot("Benchmark event feed", text, fingerprint)

    async def model_for(actor, profile_id=None):
        return model

    async with product_session(root, model, clock=lambda: now) as (system, api, routes):
        scheduler = system.scheduler.scheduled_tasks
        scheduler.reader = reader
        scheduler.models = SimpleNamespace(adapter_for=model_for)
        cid = (await api.get("/conversations/dara")).raise_for_status().json()["id"]
        task = (await api.post(ENDPOINT, json={
            "name": "公开样例的事件变更",
            "instruction": f"检查 {SOURCE} 的事件更新",
            "kind": "web_change", "source": {"url": SOURCE},
            "schedule": {"kind": "interval", "timezone": "UTC", "interval_minutes": 15},
            "delivery": {"web": True, "feishu": False},
        })).raise_for_status().json()
        for text in snapshots:
            await system.scheduler.tick()
            timeline = (await api.get(f"/conversations/{cid}/messages")).raise_for_status().json()["items"]
            notices = [row["id"] for row in timeline if row["kind"] == "reminder"]
            counts.append(len(notices))
            now += timedelta(seconds=901)
        history = (await api.get(f"{ENDPOINT}/{task['id']}/runs")).raise_for_status().json()["items"]
        delivery = []
        for row in reversed(history):
            delivery.append({key: row.get(key) for key in ("status", "message_id", "delivery")})
        for notice in notices:
            detail = await api.get(f"/conversations/{cid}/reminders/{notice}")
            detail.raise_for_status()
            if not detail.json()["decision"]["summary"]:
                raise AssertionError("a recorded notice must have readable decision text")
        changed = [row for row in delivery if row["status"] == "changed"]
        expected = ["baseline", *(status for _ in observations for status in ("changed", "unchanged"))]
        if ([row["status"] for row in delivery] != expected or len(reads) != len(snapshots)
                or len(notices) != len(observations) or set(notices) != {row["message_id"] for row in changed}
                or len(model.calls)
                or any(row["delivery"] != {"web": "recorded", "feishu": "not_requested"} for row in changed)):
            raise AssertionError("Dara schedule changes, dedup or inbox receipt do not match the actual replay")
        paused = (await api.patch(f"{ENDPOINT}/{task['id']}", json={"paused": True})).raise_for_status().json()
        text += " paused source changed"
        await system.scheduler.tick()
        if paused["status"] != "paused" or len(reads) != len(snapshots):
            raise AssertionError("a paused Dara schedule unexpectedly checked the source")
    matches = [
        {"checkpoint_id": obs.event, "source_time": obs.timestamp, "web_message_id": row["message_id"]}
        for obs, row in zip(observations, changed, strict=True)
    ]
    return {"route_templates": routes, "source_reads_sha256": reads, "visible_notice_counts": counts,
            "runs": delivery, "checkpoint_receipts": matches, "paused": paused["status"],
            "model_calls": len(model.calls)}


def _smoke_cases(dataset, source, limit):
    if dataset == "pare":
        path = source / PARE_FIXTURES
        return [(file, pare_observations(_load(file))) for file in sorted(path.glob("*.json"))[:min(limit, _MAX_TRACES)]]
    # Use the work domain for the bounded transport smoke. Formal inspection covers every domain.
    paths = _halo_cases(source)
    files = [p for p in paths if p.relative_to(source).parts[1] == "work_and_professional_life"]
    return [(file, halo_observations(_load(file))) for file in files[:limit]]


async def run(dataset: str, data: Path, out: Path, *, action: str, limit: int) -> dict:
    if dataset not in {"pare", "halo"} or action not in {"inspect", "smoke", "formal"}:
        raise ValueError("unknown proactive benchmark or action")
    if limit < 1:
        raise ValueError("case limit must be positive")
    source = _pinned_source(dataset, data)
    suite = _inspect(dataset, source)
    if action == "inspect":
        return {"dataset": dataset, "status": "inspected", "formal": False, **suite}
    if action == "formal":
        return {"dataset": dataset, **suite, **_formal_block(dataset)}
    cases = _smoke_cases(dataset, source, limit)
    if not cases:
        raise ValueError("no published inputs are available for the Dara replay")
    with (out / "dara-notice-replay.jsonl").open("x", encoding="utf-8") as evidence:
        for index, (file, observed) in enumerate(cases, start=1):
            root = (out / f"runtime-{index:05d}").resolve()
            root.mkdir()
            selected = observed[:_MAX_EVENTS]
            trace = await replay(root, selected)
            row = {"source": file.relative_to(source).as_posix(), "source_sha256": sha256(file.read_bytes()).hexdigest(),
                   "observations_in_source": len(observed), "observations_replayed": len(selected), **trace}
            evidence.write(json.dumps(row, ensure_ascii=False) + "\n")
            evidence.flush()
    return {"dataset": dataset, "status": "verified_replay", "formal": False, "model_calls": 0,
            "cases_replayed": len(cases), "evidence": "dara-notice-replay.jsonl", **suite}
