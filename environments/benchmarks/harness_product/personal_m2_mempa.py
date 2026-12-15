"""MemPABench published replay and bounded product dialogue behaviour pilots."""
from __future__ import annotations

import asyncio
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
from uuid import uuid4

import yaml

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .personal_common import new_conversation, post_fact, product_turn
from .personal_m2_mempa_roles import MeteredSolver, RoleLimit, native_call, separate_models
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
            yield {"persona_id": "user_a", "probe_id": step["step_id"], "kind": step["kind"], "opening": opening[0],
                   "timestamp": stamp, "cut": cut, "history": sorted(earlier)}


def _history_write(text, stamp):
    return f"Past conversation at {stamp.isoformat()}\n{text}"


async def _ingest_history(api, probe):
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
    return writes


async def product_probe(probe, model):
    with TemporaryDirectory(prefix="dara-mempabench-") as temporary:
        root = Path(temporary).resolve()
        async with product_session(root, model, clock=lambda: probe["timestamp"]) as (system, api, routes):
            writes = await _ingest_history(api, probe)
            cid = await new_conversation(api, "MemPABench")
            receipt = await product_turn(system, api, cid, probe["opening"], "mempabench-probe")
            return {"probe_id": probe["probe_id"], "kind": probe["kind"],
                    "timestamp": probe["timestamp"].isoformat(), "cut_before_acc_num": probe["cut"],
                    "history_sessions": [session for _, session, _ in probe["history"]],
                    "history_max_timestamp": max((stamp.isoformat() for stamp, _, _ in probe["history"]), default=None),
                    "history_writes": writes, "product_routes": list(routes),
                    "agent_response": receipt["reply"].get("text") or "",
                    "ix_selection": None, "official_score": None, "product": receipt}


async def product_behavior(probe, model, simulator, source, out, *, budget, solver_model, simulator_model,
                           require_followup=True, allow_same_backbone=False):
    """Exercise live product replies with an externally provided simulator role.

    The trusted async role performs at most one request per call. It consumes
    only public (role, text) pairs and returns upstream simulator XML, or None
    for an explicit end from its session driver. The latter isn't a score or
    a consent signal. Production must keep the role backend separate.
    """
    from .product import write_json

    opening = probe["opening"]
    if (not isinstance(opening, str) or not 0 < len(opening.strip()) <= 8000 or not _ID.fullmatch(probe["persona_id"])
            or not _ID.fullmatch(probe["probe_id"]) or probe["kind"] not in {"final_probe", "pre_event_probe"}):
        raise ValueError("invalid public behavior probe")
    model_relation = separate_models(solver_model, simulator_model, allow_same_backbone=allow_same_backbone)
    if getattr(simulator, "model", simulator_model) != simulator_model:
        raise ValueError("simulator registration does not match the requested model")
    root = Path(out)
    root.mkdir(exist_ok=True, parents=True)
    if (root / "run.json").exists() or (root / "behavior-transcript.json").exists():
        raise ValueError("use a fresh output directory for behavior probes")
    initial = budget.snapshot()
    run_id = "mempa-" + uuid4().hex
    report = {"dataset": "mempabench", "run_id": run_id, "kind": probe["kind"], "probe_id": probe["probe_id"],
              "persona_id": probe["persona_id"], "data_revision": REVISION,
              "solver_model": solver_model, "simulator_model": simulator_model, "simulator_model_relation": model_relation,
              "official_score": None,
              "ix_selection": None, "behavior_score": None, "status": "incomplete", "reason": "interrupted", "turns": []}
    with (root / "run.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream)
    transcript = []
    try:
        if simulator is None or not budget.remaining("simulator"):
            report["reason"] = "independent_simulator_required"
            return report
        with TemporaryDirectory(prefix="dara-mempa-behavior-") as work:
            async with product_session(Path(work), MeteredSolver(model, budget), clock=lambda: probe["timestamp"]) as (
                system, api, routes,
            ):
                report["history_writes"] = await _ingest_history(api, probe)
                cid = await new_conversation(api, "MemPABench behavior pilot")
                message = opening
                for step in range(budget.remaining("solver")):
                    if not budget.remaining("solver"):
                        report["reason"] = "solver_limit"
                        break
                    receipt = await product_turn(system, api, cid, message, f"mempa-behavior-{step}")
                    reply = receipt["reply"]
                    answer = reply.get("text")
                    verified = (receipt["verified"] and reply.get("status") == "succeeded" and not reply.get("preview_truncated")
                                and isinstance(answer, str) and 0 < len(answer.strip()) <= 8000)
                    report["turns"].append({"task_id": receipt["receipt"]["task_id"], "verified": verified})
                    if not verified:
                        report["reason"] = "solver_limit" if not budget.remaining("solver") else "unverified_product_reply"
                        break
                    transcript.extend([("user", message), ("assistant", answer)])
                    try:
                        budget.use("simulator")
                        raw = await simulator(tuple(transcript))
                    except RoleLimit:
                        report["reason"] = "simulator_limit"
                        break
                    except (OSError, TimeoutError, RuntimeError, ValueError):
                        report["reason"] = "simulator_unconfirmed"
                        break
                    if raw is None:
                        if len(transcript) == 2 and require_followup:
                            report["reason"] = "no_behavior_followup"
                            break
                        content = {key: report[key] for key in ("run_id", "persona_id", "probe_id", "kind", "data_revision",
                                                              "solver_model", "simulator_model", "simulator_model_relation")}
                        content.update(status="awaiting_behavior_judge", schema="mempabench-behavior-v1",
                                       followup_observed=len(transcript) > 2,
                                       transcript=[{"role": role, "text": text} for role, text in transcript])
                        sealed = json.dumps(content, ensure_ascii=False, allow_nan=False).encode()
                        with (root / "behavior-transcript.json").open("xb") as stream:
                            stream.write(sealed)
                        report.update(status="awaiting_behavior_judge", submission="behavior-transcript.json",
                                      submission_sha256=sha256(sealed).hexdigest(), followup_observed=len(transcript) > 2,
                                      reason=None)
                        break
                    projected = await asyncio.to_thread(native_call, source, "project", {"raw": raw})
                    if projected.get("status") != "public_turn":
                        report["reason"] = projected.get("reason", "simulator_unconfirmed")
                        break
                    message = projected["message"]
                else:
                    report["reason"] = "solver_turn_limit"
                report["product_routes"] = list(routes)
        return report
    except (OSError, RuntimeError, ValueError):
        report["reason"] = "product_or_native_failure"
        return report
    finally:
        report["role_requests"] = {role: count - initial[role] for role, count in budget.snapshot().items()}
        report["model_calls"] = sum(report["role_requests"].values())
        temporary_report = root / "run-final.json.tmp"
        write_json(temporary_report, report)
        temporary_report.replace(root / "run.json")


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
