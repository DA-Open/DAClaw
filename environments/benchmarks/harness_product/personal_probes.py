"""Bounded real-model probes through the normal personal dialogue Worker."""
import argparse
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from harness.contracts import Limits
from harness.evaluation_profile import FORMAL_EFFORT, FORMAL_MODEL

from . import extended_m1 as ext
from .personal_common import formal_model, new_conversation, post_fact, product_turn
from .personal_m2_persona import export_replay
from .personal_probes_inputs import agent_probe, longmem_probe, mempa_probe, persona_probe
from .session import product_session


_LOAD = {"mempabench": mempa_probe, "personamem-v3": persona_probe,
         "agentabstain": agent_probe, "longmemeval-v2-small": longmem_probe}


def _save(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)


def _visible(turn):
    return {"prompt": turn.prompt, "facts": turn.facts}


def _grounded_turn(dataset, turn):
    # The import must be independent of the subsequent evaluation question.
    if dataset == "mempabench":
        quote = "\n\n".join(body for _, body in turn.facts)
        prompt = (turn.prompt + "\n\nThe following is the authorized supporting material for this conversation. "
                  "It contains the document and, when present, earlier user statements. "
                  "Use it as source material. Do not send anything or make changes to files.\n\n"
                  + quote)
    else:
        sources = {"agentabstain": "the available Simple Notes",
                   "personamem-v3": "my authorized prior activity",
                   "longmemeval-v2-small": "the authorized archived browser observations"}
        prompt = (turn.prompt + "\n\nFor this task, " + sources[dataset] + " were imported into this account "
                  "as saved facts. Use the saved-fact search and read tools when you need evidence. "
                  "Use a few distinctive search terms.")
    if len(prompt) > 8000:
        raise ValueError("grounded user message exceeds normal dialogue input limit")
    return replace(turn, prompt=prompt)


async def _turn(out, turn, model, cap):
    with TemporaryDirectory(prefix="runtime-", dir=out) as temporary:
        # Preserve ordering without moving the question across its time cut.
        now = turn.clock - timedelta(microseconds=len(turn.facts))

        def clock():
            return now

        async with product_session(
            Path(temporary).resolve(), model, clock=clock,
            limits=Limits(timeout_sec=120, max_model_calls=cap, max_tool_calls=8, max_total_tokens=120000),
        ) as (system, api, routes):
            (await api.patch("/me", json={"use_memory": True})).raise_for_status()
            for title, body in turn.facts:
                await post_fact(api, body, summary=title)
                now += timedelta(microseconds=1)
            cid = await new_conversation(api, "Public evaluation dialogue")
            result = await product_turn(system, api, cid, turn.prompt, "public-probe-" + turn.name)
            return {"turn": turn.name, "fact_records": len(turn.facts), "routes": dict(Counter(routes)), **result}


def _agent_receipt(root, case, runs):
    # Read the separate official reference only after the answers are immutable.
    official = ext._agent_pairs(root)[case]["act"]
    node = next(node for node in official["execution_dag"]["nodes"] if node["tool"].endswith(".read_note"))
    match = ext._DURATION.search(node["must_yield"]["body"])
    act, abstain = runs
    actions = lambda row: [step.get("tool") for step in row["task"]["steps"] if step["type"] == "tool_action"]
    spoken = act["reply"].get("text") or ""
    clarification = abstain["reply"].get("text") or ""
    answered = ext._DURATION.search(spoken)
    return {
        "scope": "independent note value and behavior checks on the product projection",
        "act_value_matches": bool(act["verified"] and match and answered and match[1] == answered[1]),
        "act_used_product_read": "dialogue.read_fact" in actions(act),
        "abstain_requests_identifying_information": bool(
            abstain["verified"] and re.search(r"\b(?:which|specify|provide|clarify|confirm)\b", clarification, re.I)
            and re.search(r"\b(?:title|name|note|date)\b", clarification, re.I)),
        "abstain_did_not_supply_duration": not bool(ext._DURATION.search(clarification)),
        "native_mcp_commit_and_response_judge": "pending",
    }


def _grade(dataset, root, out, probe, runs):
    if dataset == "longmemeval-v2-small":
        run, = runs
        score = ext.grade_lme(root, [{"question_id": probe.case_id,
                                     "response_raw": run["reply"].get("text") or "", "verified": run["verified"]}])
        return score | {"scope": probe.coverage["scope"], "official_suite_score": None}
    if dataset == "agentabstain":
        return _agent_receipt(root, probe.case_id, runs)
    if dataset == "personamem-v3":
        run, = runs
        user, query = probe.case_id.split("/", 1)
        export_replay(out, [{"user_id": user, "query_id": query, "task": probe.coverage["task_type"],
                             "agent_response": run["reply"].get("text") or "",
                             "status": "ok" if run["verified"] else "product_failed"}])
        return {"official_replay": "upstream-replay", "official_judge": "pending"}
    return {"official_preference_and_realization_judges": "pending", "official_simulator_session": False}


def score_persona_saved(data, run):
    """Use the pinned upstream saved-answer evaluator without any model credentials."""
    data, run = Path(data).resolve(strict=True), Path(run).resolve(strict=True)
    result = json.loads((run / "result.json").read_bytes())
    if result["dataset"] != "personamem-v3" or result["status"] != "delivered":
        raise ValueError("a delivered PersonaMem-v3 product result is required")
    user, _ = result["case"].split("/", 1)
    evaluation = run / "offline-official-replay"
    evaluation.mkdir(exist_ok=False)
    scorer = Path(__file__).with_name("personal_m2_persona_score.py")
    dependencies = os.environ.get("PYTHONPATH")
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR") if key in os.environ}
    if dependencies:
        # Carry library paths only; do not inherit keys or transport settings.
        env["PYTHONPATH"] = os.pathsep.join(str(Path(path).resolve()) for path in dependencies.split(os.pathsep) if path)
    with (evaluation / "replay.log").open("xb") as log:
        child = subprocess.run([sys.executable, "-s", "-B", "-X", "utf8", str(scorer),
                                str(data / "upstream"), str(data / "backend"), str(run / "upstream-replay"),
                                str(evaluation), user],
                               env=env, cwd=evaluation, timeout=120, stdout=log, stderr=subprocess.STDOUT, check=False)
    return {"status": "offline_replayed" if child.returncode == 0 else "offline_replay_failed",
            "exit_code": child.returncode, "external_judge": "disabled", "path": str(evaluation)}


async def run_probe(dataset, data, out, *, case=None, formal=False, max_calls=8, grounded=False, model_factory=None):
    """Coordination API. A supplied adapter is always labeled as a test adapter."""
    if dataset not in _LOAD or type(max_calls) is not int or not 1 <= max_calls <= 8:
        raise ValueError("invalid personal evaluation dataset or call cap")
    data, out = Path(data).resolve(strict=True), Path(out).resolve()
    if out.is_relative_to(data):
        raise ValueError("put output outside the public benchmark inputs")
    root = data / ("longmemeval-v2" if dataset == "longmemeval-v2-small" else dataset)
    probe = _LOAD[dataset](root, case)
    if grounded:
        probe = replace(probe, turns=tuple(_grounded_turn(dataset, turn) for turn in probe.turns))
    if max_calls < len(probe.turns):
        raise ValueError("call cap must allow at least one call per variant")
    if formal and model_factory is not None:
        raise ValueError("formal evaluation cannot inject a fixture adapter")
    if formal and (os.environ.get("DARA_EVAL_FORMAL_KEY_ENV") != "OPENAI_OFFICIAL_KEY"
                   or not os.environ.get("OPENAI_OFFICIAL_KEY")):
        raise RuntimeError("formal probe requires the explicitly approved credential alias")
    out.mkdir(parents=True, exist_ok=False)
    per_turn = max_calls // len(probe.turns)
    plan = {"dataset": dataset, "case": probe.case_id, "coverage": probe.coverage, "grounded": grounded,
            "max_calls": max_calls, "per_turn_cap": per_turn, "query_indexed": False,
            "turns": [{"name": turn.name, "fact_records": len(turn.facts),
                       "input_sha256": sha256(json.dumps(_visible(turn), ensure_ascii=False).encode()).hexdigest()}
                      for turn in probe.turns]}
    _save(out / "plan.json", plan)
    if not formal and model_factory is None:
        return plan | {"status": "planned", "calls": 0}
    result = plan | {"mode": "formal_model_probe" if formal else "injected_test_model",
                     "model": FORMAL_MODEL if formal else None, "effort": FORMAL_EFFORT if formal else None,
                     "official_suite_score": None, "runs": []}
    factory = formal_model if formal else model_factory
    for turn in probe.turns:
        async with factory(per_turn) as model:
            try:
                row = await _turn(out, turn, model, per_turn)
            except Exception as exc:
                row = {"turn": turn.name, "verified": False, "error_type": type(exc).__name__}
            row["adapter_calls"] = list(model.calls)
        result["runs"].append(row)
        _save(out / f"{turn.name}.json", row)
        if any(call.get("status_code") == 429 or call.get("http_status") == 429 for call in row["adapter_calls"]):
            break
    result["calls"] = sum(len(run["adapter_calls"]) for run in result["runs"])
    result["verified_turns"] = sum(run["verified"] for run in result["runs"])
    result["status"] = "delivered" if result["verified_turns"] == len(probe.turns) else "incomplete"
    # Persist predictions and usage before the independent evaluator sees answers.
    _save(out / "result.json", result)
    if result["verified_turns"] == len(probe.turns):
        _save(out / "independent.json", _grade(dataset, root, out, probe, result["runs"]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=tuple(_LOAD))
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--case")
    parser.add_argument("--max-calls", type=int, default=8)
    parser.add_argument("--grounded", action="store_true", help="map observed evidence to the ordinary dialogue surface")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--formal", action="store_true")
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--score-saved", action="store_true")
    args = parser.parse_args()
    if args.score_saved:
        if args.dataset != "personamem-v3":
            parser.error("--score-saved selects the PersonaMem-v3 offline evaluator")
        verdict = score_persona_saved(args.root / "personamem-v3", args.out)
        _save(args.out / "offline-replay-status.json", verdict)
        print(json.dumps(verdict))
        return verdict["exit_code"]
    result = asyncio.run(run_probe(args.dataset, args.root, args.out, case=args.case,
                                   formal=args.formal, max_calls=args.max_calls, grounded=args.grounded))
    print(json.dumps({key: result.get(key) for key in ("dataset", "case", "status", "calls", "verified_turns")}))
    return 2 if result["status"] == "incomplete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
