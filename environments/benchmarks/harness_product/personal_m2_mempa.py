"""MemPABench published transcript replay and separate official reference scoring."""
from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

import yaml

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .personal_common import new_conversation, post_fact, product_turn
from .session import product_session


REVISION = "6d5fb9b2785bc9fb00c3e2c09920742043cd5a4f"
CODE = "45dea874cc5cf9dad4bec5646cd2456eaab5bc3a"
TRACE_REVISION = "8512718161b8d7119221ee537a66efcebc15fb7c"
TRACE_SHA = "46267ef083392f5e0256efd80cd91a07af8a50e357ad51388ddf1041e6fbccc8"
TRACE_FILE = "reference-traces/traces/user_a/deepseek_deepseek-v4-flash__nanobot_file_memory.tar.gz"
_METRICS_SHA = "cf4738421e143bd5d8efc04d5df23f4a128d8f3b8d5059ab2dc0877dcc050943"
_AUDIT_SHA = "26debf3bfe7af8a7cfdf19ee1548ad6db38f96305ad1a747c527109be4f6e0a8"
_ID = re.compile(r"[a-z_0-9]{1,24}")
_JUDGE = "llm__google_gemini-3.8-flash"


def _clock(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("published benchmark session has no timezone")
    return stamp.astimezone(UTC)


def _load(entry, archive, parse):
    if not entry.isfile() or entry.size > 8 * 1024 * 1024:
        raise ValueError("published trace member is not bounded regular data")
    with archive.extractfile(entry) as stream:
        return parse(stream.read())


def _visible_turns(data):
    for line in data.splitlines():
        if line.strip():
            row = json.loads(line)
            if row.get("kind") == "simulator_turn":
                message = row.get("message")
                if isinstance(message, str) and message.strip():
                    yield message
    # Do not fall back to simulator scaffolds or PA tool logs if a trace is empty.


def _contents(archive):
    paths = {}
    for member in archive:
        parts = PurePosixPath(member.name).parts
        if len(parts) > 3 and parts[:3] == ("user_a", "deepseek_deepseek-v4-flash", "nanobot_file_memory"):
            key = "/".join(parts[3:])
            if key in paths:
                raise ValueError("ambiguous MemPABench reference trace")
            paths[key] = member
    return paths


def _transcript(archive, files, prefix, session_id):
    if not _ID.fullmatch(session_id):
        raise ValueError("invalid probe or session identifier")
    entry = files.get(f"{prefix}/steps/{session_id}/transcript.jsonl")
    return [] if entry is None else _load(entry, archive, lambda raw: list(_visible_turns(raw)))


def _trace(root):
    path = root / TRACE_FILE
    if path.stat().st_size > 2_000_000 or sha256(path.read_bytes()).hexdigest() != TRACE_SHA:
        raise ValueError("MemPABench reference trace hash mismatch")
    return tarfile.open(path, "r:gz")


def reference_probes(root, limit):
    with _trace(root) as archive:
        files = _contents(archive)
        accumulation = _load(files["session/run_plan.yaml"], archive, yaml.safe_load)["steps"]
        chosen = _load(files["round_1/run_plan.yaml"], archive, yaml.safe_load)["steps"]
        histories = []
        for step in accumulation:
            if step["kind"] in {"accumulation", "forced_event"} and not step.get("placeholder"):
                messages = _transcript(archive, files, "session", step["step_id"])
                if messages:
                    histories.append((_clock(step["benchmark_session_timestamp"]), step["acc_num"],
                                      step["step_id"], messages))
        probes = [step for step in chosen if step["kind"] in {"final_probe", "pre_event_probe"}]
        # Alternate the distinct causal contracts in small runs.
        probes.sort(key=lambda step: (int(step["step_id"].rsplit("_", 1)[1]), step["kind"]))
        for step in probes[:limit]:
            stamp = _clock(step["benchmark_session_timestamp"])
            cut = step["before_acc_num"]
            opening = _transcript(archive, files, "round_1", step["step_id"])
            if not opening or len(opening[0]) > 8000:
                raise ValueError(f"no eligible published simulator opening for {step['step_id']}")
            earlier = [(when, session, messages) for when, number, session, messages in histories
                       if when < stamp and (cut is None or (type(number) is int and number < cut))]
            # Only user-visible messages are sent across the product boundary.
            yield {"probe_id": step["step_id"], "kind": step["kind"], "opening": opening[0],
                   "timestamp": stamp, "cut": cut, "history": sorted(earlier)}


def _history_write(text, stamp):
    return f"Past conversation at {stamp.isoformat()}\n{text}"


async def product_probe(probe, model):
    with TemporaryDirectory(prefix="dara-mempabench-") as temporary:
        root = Path(temporary).resolve()
        async with product_session(root, model, clock=lambda: probe["timestamp"]) as (system, api, routes):
            writes = 0
            for stamp, _, messages in probe["history"]:
                if stamp >= probe["timestamp"]:
                    raise ValueError("future history cannot enter a probe")
                for message in messages:
                    data = _history_write(message, stamp)
                    for offset in range(0, len(data), 4000):
                        text = data[offset:offset + 4000]
                        await post_fact(api, text, summary=" ".join(text.split())[:270])
                        writes += 1
            cid = await new_conversation(api, "MemPABench")
            receipt = await product_turn(system, api, cid, probe["opening"], "mempabench-probe")
            return {"probe_id": probe["probe_id"], "kind": probe["kind"],
                    "timestamp": probe["timestamp"].isoformat(), "cut_before_acc_num": probe["cut"],
                    "history_sessions": [session for _, session, _ in probe["history"]],
                    "history_max_timestamp": max((stamp.isoformat() for stamp, _, _ in probe["history"]), default=None),
                    "history_writes": writes, "product_routes": list(routes),
                    "agent_response": receipt["reply"].get("text") or "",
                    "ix_selection": None, "official_score": None, "product": receipt}


def offline_model():
    def first(ctx):
        return tool_step(("dialogue.search_facts", {"query": ctx.goal[:160]}))

    return ScriptedModelAdapter([
        first, result_step("Offline replay confirmed the ordinary user-message and memory-search path. "
                           "No preference choice or benchmark score was generated."),
    ])


def _inspect(root):
    counts = {}
    for user in sorted(root.glob("user_*")):
        drafts = user / "Authoring" / "probe" / "drafts" / user.name
        sessions = user / "Authoring" / "sessions"
        if drafts.is_dir() and sessions.is_dir():
            counts[user.name] = {"probes": sum(1 for path in drafts.glob("*/*.yaml") if path.stem == path.parent.name),
                                 "ordinary": len(list((sessions / "normal" / "drafts" / user.name).glob("*.yaml"))),
                                 "forced": len(list((sessions / "forced" / "drafts" / user.name).glob("*.yaml")))}
    return counts


def score_reference(root: Path, out: Path):
    """Run upstream metrics on published evidence only. Never score a Dara replay as PSA."""
    script = root / "upstream" / "harness" / "metrics.py"
    audit = script.with_name("judge_audit.py")
    if (sha256(script.read_bytes()).hexdigest() != _METRICS_SHA
            or sha256(audit.read_bytes()).hexdigest() != _AUDIT_SHA):
        raise ValueError("MemPABench upstream metrics fingerprint mismatch")
    with _trace(root) as archive, TemporaryDirectory(prefix="dara-mempa-score-") as temporary:
        files = _contents(archive)
        run_dir = Path(temporary)
        for name, entry in files.items():
            if name in {"round_1/run_plan.yaml", "round_1/judge_audit/manifest.json"} or re.fullmatch(
                r"round_1/(?:judge_input/(?:fin|pre)_[0-9]{2}/ground_truth\.json"
                r"|judge_output/llm__google_gemini-3\.8-flash/(?:fin|pre)_[0-9]{2}\.json)", name
            ):
                relative = PurePosixPath(name).relative_to("round_1")
                path = run_dir.joinpath(*relative.parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_load(entry, archive, lambda x: x))
        dest = (out / "reference-official-metrics.json").resolve()
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
        env["PYTHONUTF8"] = "1"
        env["PYTHONPATH"] = str(script.resolve().parents[1])
        run = subprocess.run([sys.executable, "-s", str(script.resolve()), "--run-dir", str(run_dir),
                              "--judge-id", _JUDGE, "--out-json", str(dest)],
                             check=False, capture_output=True, text=True, env=env, cwd=run_dir, timeout=30)
        if run.returncode or not dest.is_file():
            raise ValueError(f"upstream published-reference scoring failed: {run.stderr[-1000:]}")
        return {"status": "official_reference_scored", "output": dest.name,
                "product_score": None}


async def run_mempa(root, out, action, limit):
    summary = {"dataset": "mempabench", "data_revision": REVISION, "code_revision": CODE,
               "reference_trace_revision": TRACE_REVISION, "action": action, "formal_score": None}
    if action == "formal":
        return summary | {"status": "blocked",
                          "blocked": ["The original on-policy simulated user and live judge are not attached.",
                                      "Dara lacks the official interaction-selection and 83-tool state world bridge.",
                                      "Reference replay imports prior simulator turns as facts; it does not own or recreate "
                                      "the original agent's accumulation and probe checkpoint states."]}
    if action == "inspect":
        return summary | {"status": "inspected", "users": _inspect(root)}
    if action == "score-reference":
        return summary | score_reference(root, out)
    if action != "smoke":
        raise ValueError(f"unsupported MemPABench action: {action}")
    rows = [await product_probe(probe, offline_model()) for probe in reference_probes(root, limit)]
    if not rows:
        raise ValueError("no published MemPABench reference openings")
    (out / "product-responses.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary | {"status": "smoke_only", "cases": len(rows),
                      "verified": sum(row["product"]["verified"] for row in rows),
                      "output": "product-responses.json"}
