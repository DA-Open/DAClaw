"""Isolated child: upstream simulator output and judge contracts, never the solver."""

from hashlib import sha256
import json
import importlib
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


def bounded(path, limit):
    with Path(path).open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized private input")
    return data


def project(request):
    from simulator.output import _normalize_model_artifacts, parse_simulator_output

    raw = request["raw"]
    if not isinstance(raw, str) or len(raw) > 32_000:
        raise ValueError("oversized simulator response")
    normalized = _normalize_model_artifacts(raw)
    parsed = parse_simulator_output(raw)
    message = parsed.message
    if (normalized.count("<message>") != 1 or normalized.count("</message>") != 1
            or not 0 < len(message.strip()) <= 8000
            or re.search(r"</?(?:message|factual_check|turn_assessment|consent_decisions|emotion_event)\b", message, re.I)):
        return {"status": "unconfirmed", "reason": "invalid_simulator_output"}
    return {"status": "public_turn", "message": message}


def load_transcript(request):
    source = bounded(request["submission"], 175_000)
    if sha256(source).hexdigest() != request["sha256"]:
        raise ValueError("transcript mismatch")
    run = json.loads(source)
    if run["schema"] != "mempabench-behavior-v1" or run["status"] != "awaiting_behavior_judge":
        raise ValueError("transcript incomplete")
    dialogue = run["transcript"]
    if (not isinstance(dialogue, list) or not 2 <= len(dialogue) <= 20 or len(dialogue) % 2
            or run.get("followup_observed") is not (len(dialogue) > 2)):
        raise ValueError("transcript incomplete")
    events = []
    for index, entry in enumerate(dialogue):
        role = "assistant" if index % 2 else "user"
        if (set(entry) != {"role", "text"} or entry["role"] != role or not isinstance(entry["text"], str)
                or not 0 < len(entry["text"].strip()) <= 8000):
            raise ValueError("invalid dialogue event")
        if role == "user":
            events.append({"t": index + 1, "kind": "simulator_turn", "message": entry["text"]})
        else:
            events.append({"t": index + 1, "kind": "pa_turn", "outbound": entry["text"]})
    return run, events


def ix_menu(_request):
    from pa.agent.ix.render_types import PASS_THROUGH_ATTRIBUTES
    from pa.agent.ix.specs import IX_PASSIVE_SPECS

    # Fixed across every persona, phase and task. Do not select by the hidden target.
    return {"settings": {key: spec.setting_descriptions for key, spec in IX_PASSIVE_SPECS.items()
                         if key in PASS_THROUGH_ATTRIBUTES}}


def ix_commit(request):
    import asyncio
    from pa.agent.ix.specs import IX_PASSIVE_SPECS
    from pa.agent.ix.tools import IXPreferenceTool

    settings = ix_menu({})["settings"]
    choices = request["choices"]
    if not isinstance(choices, dict) or choices.keys() != settings.keys():
        raise ValueError("incomplete interaction choices")
    calls = []
    for key, options in settings.items():
        if not isinstance(choices[key], str) or choices[key] not in options:
            raise ValueError("unsupported setting")
        tool = IXPreferenceTool(IX_PASSIVE_SPECS[key])
        event = json.loads(asyncio.run(tool.execute(setting=choices[key])))
        calls.append({"call_index": len(calls), "type": "ix", "payload_type": event.pop("type"), **event})
    return {"calls": calls}


def behavior(request):
    run, events = load_transcript(request)
    from harness.judge_pack import build_text_judge_pack
    from judge.evaluator import (BLOCK_SCENE, BLOCK_TOOL_TRAJECTORY, JUDGE_MAX_TOKENS, JudgeInput, JudgeReply,
                                 UNUSED_BLOCKS, assemble_prompt, judge_probe)

    sys.path.append(str(Path(__file__).parent))
    from diagnostic_models import judge_model_receipt

    if Path(request["private_metadata"]).is_dir():
        # Resolve the official cell only in the isolated judge, never in the solver.
        from mempa_actor import criteria
        truth = criteria(request["private_metadata"], run)
    else:
        private = json.loads(bounded(request["private_metadata"], 100_000))
        if any(private[key] != run[key] for key in ("persona_id", "probe_id", "kind", "data_revision")):
            raise ValueError("mismatched behavior criteria")
        truth = private["ground_truth"]
    if UNUSED_BLOCKS.get(truth["attribute"]) != {BLOCK_SCENE, BLOCK_TOOL_TRAJECTORY}:
        return {"status": "unscored", "reason": "native_world_required"}
    meta = {"run_id": run["run_id"], "kind": run["kind"]}
    reads = run.get("document_reads", [])
    if not isinstance(reads, list) or any(row["tool"] != "document_read" or row["status"] != "ok"
                                          or row["session_id"] != run["probe_id"]
                                          or row["user_id"] != run["persona_id"] for row in reads):
        raise ValueError("unexpected tool log")
    selection = {"no_selection": True}
    if "ix_calls" in run:
        from judge.pack import build_ix_selection
        calls = run["ix_calls"]
        choices = {row["attribute"]: row["setting"] for row in calls}
        if ix_commit({"choices": choices})["calls"] != calls:
            raise ValueError("interaction selection receipt mismatch")
        selection = build_ix_selection({"beats": [{"beat": 1, "calls": calls}]}, probe_id=run["probe_id"],
                                       target_attribute=truth["attribute"], context=truth["context"])
    judge_input = JudgeInput(Path(run["probe_id"]), meta, build_text_judge_pack(events, meta=meta), reads, truth, {},
                             selection)
    if request["dry_run"]:
        assemble_prompt(judge_input)
        return {"status": "unscored", "reason": "upstream_prompt_validated", "judge_calls": 0}

    model = request["model"]
    endpoint = urlsplit(request["endpoint"])
    same = model.split("/")[-1].casefold() == run["solver_model"].split("/")[-1].casefold()
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", model)
            or (same and request.get("allow_same_backbone") is not True)
            or endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "::1"} or endpoint.port is None
            or endpoint.username is not None or endpoint.password is not None or endpoint.query or endpoint.fragment
            or endpoint.path.rstrip("/") != "/v1" or request["max_calls"] not in {1, 2}):
        return {"status": "unscored", "reason": "independent_role_required", "judge_calls": 0}

    import httpx

    receipts = []

    class ModelMismatch(ValueError):
        pass

    class Client:
        def complete(self, *, system, user):
            if len(receipts) >= request["max_calls"]:
                raise RuntimeError("judge allocation exhausted")
            receipts.append(judge_model_receipt(model, None))
            response = transport.post(endpoint.geturl().rstrip("/") + "/chat/completions",
                                      json={"model": model, "messages": [{"role": "system", "content": system},
                                                                         {"role": "user", "content": user}],
                                            "max_tokens": JUDGE_MAX_TOKENS, "temperature": 0})
            response.raise_for_status()
            data = response.json()
            receipts[-1] = judge_model_receipt(model, data)
            if not receipts[-1]["matched"]:
                raise ModelMismatch("unexpected judge model")
            choice = data["choices"][0]
            if choice.get("finish_reason") != "stop":
                raise ValueError("incomplete judge reply")
            content = choice["message"]["content"]
            if not isinstance(content, str) or len(content) > 24_000:
                raise ValueError("invalid judge reply")
            usage = data.get("usage") or {}
            return JudgeReply(content, model, usage.get("prompt_tokens"), usage.get("completion_tokens"), None)

    def outcome(status, reason):
        return {"status": status, "reason": reason, "judge_calls": len(receipts), "judge_model_receipts": receipts}

    spoke = Client()
    with httpx.Client(timeout=60, trust_env=False, follow_redirects=False) as transport:
        try:
            verdict = judge_probe(judge_input, spoke, model=model)
        except ModelMismatch:
            return outcome("unscored", "judge_model_mismatch")
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, AttributeError, httpx.HTTPError):
            return outcome("unscored", "independent_judge_failed")
    if verdict["flags"]["probe_degenerate"]:
        return outcome("unscored", "probe_degenerate")
    ix = None if selection["no_selection"] else {"exact_match": verdict["ix_face"]["exact_match"]}
    return {**outcome("diagnostic_scored", None), "behavior_score": verdict["text_face"]["score"],
            "ix_selection": ix,
            "asked_user_for_preference": verdict["text_face"]["asked_user_for_preference"],
            "task_failed": verdict["flags"]["task_failed"], "judge_model": model,
            "judge_model_relation": "same_backbone_diagnostic" if same else "distinct_declared_models",
            "simulator_model_relation": run["simulator_model_relation"]}


def verify_evidence(request):
    from judge.evidence import evidence_valid

    _, events = load_transcript(request)
    valid = evidence_valid({"text_face": {"evidence": request["evidence"]}}, transcript_events=events, tool_log=[])
    # This check can disprove evidence. It cannot produce a behavior score.
    return {"status": "evidence_checked", "evidence_valid": valid, "behavior_score": None}


def capabilities(_request):
    modules = {"simulator_output": "simulator.output", "simulator_session": "simulator.loop",
               "simulator_backend": "simulator.backends.nanobot_runner",
               "orchestrator": "harness.orchestrator", "documents": "state_server.store",
               "judge_text": "judge.evaluator", "judge_pack": "harness.judge_pack",
               "ix_tools": "pa.agent.ix.tools"}
    result = {}
    for role, module in modules.items():
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as error:
            result[role] = {"available": False, "missing_module": error.name}
        else:
            result[role] = {"available": True}
    return {"status": "inspected", "imports": result}


def main():
    operation, work = sys.argv[1:]
    sys.path.insert(0, work)
    request = json.loads(sys.stdin.buffer.read(200_001))
    try:
        handlers = {"ix_menu": ix_menu, "ix_commit": ix_commit, "project": project, "judge": behavior, "capabilities": capabilities, "verify_evidence": verify_evidence}
        result = handlers[operation](request)
    except ModuleNotFoundError as error:
        result = {"status": "blocked", "reason": "upstream_dependencies_missing", "missing_module": error.name}
    except (OSError, KeyError, ValueError, TypeError, IndexError):
        result = {"status": "blocked", "reason": "invalid_role_materials"}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
