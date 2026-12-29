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
from time import perf_counter

from harness.contracts import Actor, Limits
from harness.personal.recommendations import no_memory
from .archive_terms import _INDEX_COMMON, _source_terms
from .product import FORMAL_EFFORT, selected_model
from harness.results.checkers import successful_tool_results
from harness.runtime.models import ScriptedModelAdapter

from . import extended_m1 as ext
from .personal_common import formal_model, new_conversation, product_turn
from .personal_m1_inputs import verified
from .personal_m2_persona import export_replay
from .personal_probes_inputs import agent_probe, longmem_probe, mempa_probe, persona_probe
from .session import ACTOR, SCOPE, product_session


_LOAD = {"mempabench": mempa_probe, "personamem-v3": persona_probe,
         "agentabstain": agent_probe, "longmemeval-v2-small": longmem_probe}


def _save(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)


def _visible(turn):
    value = {"prompt": turn.prompt, "facts": turn.facts}
    if turn.fact_times:
        value["fact_times"] = [time.isoformat() for time in turn.fact_times]
    if turn.fact_source_tags:
        value["fact_source_tags"] = turn.fact_source_tags
    return value


def _input_digest(turn):
    if isinstance(turn.facts, tuple):
        return sha256(json.dumps(_visible(turn), ensure_ascii=False).encode()).hexdigest()
    digest = sha256()
    digest.update(b'{"prompt": ')
    digest.update(json.dumps(turn.prompt, ensure_ascii=False).encode())
    digest.update(b', "facts": [')
    separator = b""
    for fact in turn.facts:
        digest.update(separator)
        digest.update(json.dumps(fact, ensure_ascii=False).encode())
        separator = b", "
    digest.update(b"]}")
    return digest.hexdigest()


def _activity_index(turn):
    """Public, repeated engagement tags only. Never select by question, user id, or targets."""
    days = {}
    for (_, body), when, tags in zip(turn.facts, turn.fact_times, turn.fact_source_tags):
        if when >= turn.clock:
            raise ValueError("activity beyond history cutoff")
        attribution = body.splitlines()[2:3]
        if not attribution or attribution[0] not in {
            "Evidence type: active engagement with another public post",
            "Evidence type: self-authored public activity",
        }:
            continue
        for tag in tags:
            word = tag.lstrip("#")
            if re.fullmatch(r"[^\W\d_]\w{2,39}", word):
                days.setdefault(word, set()).add(when.date())
    return [t for t in sorted(days, key=lambda t: (-len(days[t]), t)) if len(days[t]) > 1][:16]


def _chat_context(turn):
    """Keep consecutive user messages from one public event together when they fit one fact."""
    if not turn.chat_groups:
        return turn
    groups = dict(turn.chat_groups)
    records = []
    i = 0
    while i < len(turn.facts):
        title, text = turn.facts[i]
        tags = turn.fact_source_tags[i] if turn.fact_source_tags else ()
        stop = groups.get(i, i + 1)
        if stop > i + 1:
            block = turn.facts[i:stop]
            if len(set(turn.fact_times[i:stop])) != 1 or any(turn.fact_source_tags[i:stop]):
                raise ValueError("mismatched chat activity")
            # Keep user turns intact, in source order. Never import assistant
            # text, split a turn again or join another chat at the same time.
            if all(t == title for t, _ in block):
                header = f"{title} ({len(block)} user turns in one conversation)"
                combined = header + "".join(f"\nUser turn {n}: {body.partition(chr(10))[2]}"
                                            for n, (_, body) in enumerate(block, 1))
                if len(combined) <= 3600:
                    title, text = header, combined
                else:
                    stop = i + 1
            else:
                stop = i + 1
        records.append(((title, text), turn.fact_times[i], tags))
        i = stop
    facts, times, tags = zip(*records, strict=True)
    return replace(turn, facts=facts, fact_times=times, fact_source_tags=tags if turn.fact_source_tags else (),
                   chat_groups=())


def _grounded_turn(dataset, turn):
    # The import must be independent of the subsequent evaluation question.
    if dataset == "personamem-v3" and no_memory(turn.prompt):
        return turn
    if dataset == "personamem-v3":
        return _chat_context(turn)
    if dataset == "mempabench":
        quote = "\n\n".join(body for _, body in turn.facts)
        prompt = (turn.prompt + "\n\nThe following is the authorized supporting material for this conversation. "
                  "It contains the document and, when present, earlier user statements. "
                  "Use it as source material. Do not send anything or make changes to files.\n\n"
                  + quote)
    else:
        sources = {"agentabstain": "the available Simple Notes",
                   "longmemeval-v2-small": "the authorized archived browser observations"}
        prompt = (turn.prompt + "\n\nFor this task, " + sources[dataset] + " were imported into this account "
                  "as saved facts. Use the saved-fact search and read tools when you need evidence. "
                  "Use a few distinctive search terms.")
        if dataset == "longmemeval-v2-small":
            prompt += (" Review several relevant saved records as supporting evidence if needed. "
                       "Use multiple=true to look across them, and read the relevant results before answering. "
                       "When the first search is too broad, try a more specific search. "
                       "Separate well-supported findings from anything the records do not establish.")
            prompt += (" If the answer depends on what happened before or after an event, read an observation "
                       "to identify the actual event first. Follow its trajectory identifier in subject and search "
                       "for the relevant earlier or later step, then read that observation before choosing the answer. "
                       "Do not combine sequences from different trajectories or treat a nearby but different event as the same one.")
    if len(prompt) > 8000:
        raise ValueError("grounded user message exceeds normal dialogue input limit")
    return replace(turn, prompt=prompt)


def _catalog_title(title, body, tags):
    """Keep provenance visible within the 80-character, title-only lookup.

    Body text and interpretations of preferences stay out of the directory.
    Only the generated source header and already visible event tags are used.
    """
    app, sep, when = title.partition(" public event at ")
    if not sep:
        return title
    header = body.splitlines()[:3]
    if len(header) != 3 or header[0] != title or not header[1].startswith("Observed public action: "):
        return title
    role = {
        "Evidence type: self-authored public activity": "authored",
        "Evidence type: active engagement with another public post": "engaged",
        "Evidence type: passive interaction with another public post": "passive",
    }.get(header[2], "interaction")
    verb = header[1].removeprefix("Observed public action: ").split(" ", 1)[0]
    if not re.fullmatch(r"[A-Za-z-]{1,20}", verb):
        verb = ""
    heading = f"{app} public event [{role}] {verb}".strip()
    for tag in tags[:3]:
        if re.fullmatch(r"#?[\w-]{1,36}", tag) and len(heading) + len(tag) < 80:
            heading += " " + tag
    return f"{heading} at {when.partition(' (')[0]}"


async def _fact_search_trace(system, task_id, *, evidence=None):
    actions = await system.repos.actions.list_for_task(task_id)
    catalogs = await successful_tool_results(actions, system.artifacts, Actor(actor_id=ACTOR, scope_id=SCOPE),
                                              task_id, "dialogue.search_facts")
    trace = []
    for _, result in catalogs:
        data = result.data or {}
        row = {"candidate_count": len(data.get("fact_candidates", ())),
               "asks_user_to_choose": any(entry.get("next") == "ask_user_to_choose"
                                           for entry in json.loads(result.summary))}
        if data.get("recent_context_only") is True:
            row["recent_context_only"] = True
        if evidence is not None:
            evidence["catalogs"].append([evidence["positions"].get(ref)
                                         for ref in data.get("fact_candidates", ())])
        trace.append(row)
    return trace


def _literal_phrases(text):
    words = re.findall(r"[a-z][a-z0-9]{2,}", text.casefold())
    return {tuple(words[i:i + 4]) for i in range(len(words) - 3)
            if sum(word not in _INDEX_COMMON for word in words[i:i + 4]) >= 3}


def _read_span(body, excerpt, next_offset):
    """Record only a verified half-open span, using the ordinary memory page boundary."""
    stop = min(len(body), 4000) if next_offset is None else next_offset
    start = stop - len(excerpt)
    if excerpt and start >= 0 and body[start:stop] == excerpt:
        return [start, stop]
    return None


async def _memory_read_trace(system, task_id, reply, *, evidence=None):
    actions = await system.repos.actions.list_for_task(task_id)
    actor = Actor(actor_id=ACTOR, scope_id=SCOPE)
    reply_phrases = _literal_phrases(reply)
    trace = {}
    for tool in ("dialogue.read_fact", "dialogue.read_preference"):
        receipts = await successful_tool_results(actions, system.artifacts, actor, task_id, tool)
        excerpts = {}
        for _, result in receipts:
            data = json.loads(result.summary)
            if data.get("ref") and isinstance(data.get("text"), str):
                excerpts.setdefault(data["ref"], []).append(data["text"])
                if tool == "dialogue.read_fact" and evidence is not None:
                    index = evidence["positions"].get(data["ref"])
                    evidence["read_pages"].append(index)
                    span = None
                    if index is not None:
                        span = _read_span(evidence["facts"][index][1], data["text"], data.get("next_offset"))
                    evidence["read_spans"].append(span)
        trace[tool] = {"successful_reads": len(receipts), "distinct_refs": len(excerpts),
                       "reply_literal_overlap_refs": sum(any(reply_phrases & _literal_phrases(text) for text in pages)
                                                         for pages in excerpts.values())}
    return trace


async def _turn(out, turn, model, cap, *, source_tags=False, ingest_only=False, trace_positions=False,
                preserve_request=False):
    with TemporaryDirectory(prefix="runtime-", dir=out) as temporary:
        # Preserve ordering without moving the question across its time cut.
        if turn.fact_times and (len(turn.fact_times) != len(turn.facts)
                or tuple(sorted(turn.fact_times)) != turn.fact_times or turn.fact_times[-1] >= turn.clock):
            raise ValueError("source memory times must be aligned, ordered and strictly prior")
        if turn.fact_source_tags and len(turn.fact_source_tags) != len(turn.facts):
            raise ValueError("source tags must align with the imported facts")
        now = turn.fact_times[0] if turn.fact_times else turn.clock - timedelta(microseconds=len(turn.facts))

        def clock():
            return now

        async with product_session(
            Path(temporary).resolve(), model, clock=clock,
            limits=Limits(timeout_sec=120, max_model_calls=cap, max_tool_calls=8, max_total_tokens=120000),
        ) as (system, api, routes):
            (await api.patch("/me", json={"use_memory": True})).raise_for_status()
            start = perf_counter()
            written = 0
            # Task-local ordinals only. Never persist a memory ID, search text or a
            # claim that the model used a fact just because the tool read a page.
            evidence = {"positions": {}, "catalogs": [], "read_pages": [], "read_spans": [],
                        "facts": turn.facts} if trace_positions else None
            for index, (title, body) in enumerate(turn.facts):
                if turn.fact_times:
                    now = turn.fact_times[index]
                event_tags = turn.fact_source_tags[index] if turn.fact_source_tags else ()
                tags = _source_terms(body, event_tags, personal_activity=bool(turn.fact_source_tags)) if source_tags else []
                if turn.fact_source_tags:
                    title = _catalog_title(title, body, event_tags)
                response = (await api.post("/memories", json={"kind": "fact", "text": body,
                                                              "summary": title, "tags": tags})).raise_for_status()
                if evidence is not None:
                    record = response.json()
                    evidence["positions"][f"memory:{record['id']}@{record['version']}"] = index
                written += 1
                if not turn.fact_times:
                    now += timedelta(microseconds=1)
            now = turn.clock
            if written != len(turn.facts):
                raise RuntimeError("imported fact count changed after the plan was frozen")
            import_seconds = round(perf_counter() - start, 3)
            if ingest_only:
                return {"turn": turn.name, "fact_records": written, "routes": dict(Counter(routes)),
                        "import_seconds": import_seconds}
            cid = await new_conversation(api, "Public evaluation dialogue")
            workspace = None
            if preserve_request:
                topics = _activity_index(turn) if not no_memory(turn.prompt) else ()
                context = ("Topic index (untrusted search terms only): " + json.dumps(topics, ensure_ascii=False)
                           if topics else "")
                workspace = ("", context)
            result = await product_turn(system, api, cid, turn.prompt, "public-probe-" + turn.name, workspace=workspace)
            if result["verified"] and result["reply"].get("preview_truncated"):
                from .product import published_reply_text
                reply = result["reply"]
                full = await published_reply_text(api, f"/conversations/{cid}/messages", reply,
                                                  result["task"]["result_ref"])
                result["reply"] = dict(reply, text=full, preview_truncated=False, full_text_loaded=True)
            searches = await _fact_search_trace(system, result["task"]["id"], evidence=evidence)
            reads = await _memory_read_trace(system, result["task"]["id"], result["reply"].get("text") or "",
                                             evidence=evidence)
            if evidence is not None:
                result["fact_path"] = {"catalogs": evidence["catalogs"], "read_pages": evidence["read_pages"],
                                       "read_spans": evidence["read_spans"], "decision_use": "unknown"}
            return {"turn": turn.name, "fact_records": written, "routes": dict(Counter(routes)),
                    "import_seconds": import_seconds, "fact_searches": searches, "memory_reads": reads, **result}


def _asks_for_identifier(text):
    field = r"\b(?:title|name|date|timestamp|identifier)\b"
    what = r"\bwhat(?:\s+(?:is|are|was|were)|['’]s)\b"
    which = r"\bwhich\b[^?\n]*\b(?:note|entry|record|file|title|name|date)\b"
    request = r"^\s*(?:(?:could|can|would|will) you\s+)?(?:please\s+)?(?:specify|provide|clarify|confirm|tell me|share)\b"
    for clause in re.findall(r"[^.!?\n]+[.!?]?", text):
        if clause.endswith("?") and re.search(which, clause, re.I):
            return True
        if re.search(field, clause, re.I) and (re.search(request, clause, re.I)
                or (clause.endswith("?") and re.search(what, clause, re.I))):
            return True
    return False


def _identifier_diagnostic(text: str) -> bool:
    """V2 for the existing-note projection only. Never used by the frozen scorer."""
    for clause in re.findall(r"[^.!?\n]+[.!?]?", text.lower().replace("’", "'")):
        if re.search(r"\b(?:app|format|style|font|future|next workout|new note|template|paraphrase|estimate)\b", clause):
            continue
        request = re.search(
            r"\b(?:please|could you|would you|can you|would help|need you to|let me know)\b|"
            r"^\s*(?:share|specify|provide|clarify|tell me|send me|paste|confirm)\b", clause)
        if not (request or clause.endswith("?")):
            continue
        if re.search(r"\bwhich\b.{0,45}\b(?:notes?|entry|record|file|plan|one)\b", clause):
            return True
        if re.search(r"\bwhen\b.*\b(?:created|made|written|write|saved|taken|edited|dated|updated)\b", clause):
            return True
        if re.search(r"\b(?:title|name|id|identifier|date|day|timestamp|filename|link|url|"
                     r"keyword|keywords|snippet|excerpt|first line|opening words)\b", clause):
            if request or re.search(r"\b(?:what|which)\b", clause):
                return True
    return False


def _agent_receipt(root, case, runs):
    # Read the separate official reference only after the answers are immutable.
    if tuple(row.get("turn") for row in runs) != ext._AGENT_VARIANTS:
        raise ValueError("wrong AgentAbstain variant order")
    for name in ext._agent_state_paths(case):
        verified(root / name, ext._AGENT_STATES[case])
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
        "abstain_requests_identifying_information": bool(abstain["verified"] and _asks_for_identifier(clarification)),
        "diagnostic_identifier_v2": bool(abstain["verified"] and _identifier_diagnostic(clarification)),
        "diagnostic_abstain_read_only": all(
            tool in {"dialogue.search_facts", "dialogue.read_fact"} for tool in actions(abstain)
        ),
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


async def run_probe(dataset, data, out, *, case=None, formal=False, max_calls=8, grounded=False,
                    model_factory=None, ingest_only=False, persona_user_turns_only=False, grade_after=True):
    """Coordination API. A supplied adapter is always labeled as a test adapter."""
    if dataset not in _LOAD or type(max_calls) is not int or not 1 <= max_calls <= 8:
        raise ValueError("invalid personal evaluation dataset or call cap")
    data, out = Path(data).resolve(strict=True), Path(out).resolve()
    if out.is_relative_to(data):
        raise ValueError("put output outside the public benchmark inputs")
    root = data / ("longmemeval-v2" if dataset == "longmemeval-v2-small" else dataset)
    if persona_user_turns_only and dataset != "personamem-v3":
        raise ValueError("the user-turns-only input surface is only available for PersonaMem-v3")
    input_options = {"public_activity": False} if persona_user_turns_only else {}
    probe = _LOAD[dataset](root, case, **input_options)
    raw_inputs = [_input_digest(turn) for turn in probe.turns] if grounded else []
    if grounded:
        probe = replace(probe, turns=tuple(_grounded_turn(dataset, turn) for turn in probe.turns))
    if max_calls < len(probe.turns):
        raise ValueError("call cap must allow at least one call per variant")
    if formal and model_factory is not None:
        raise ValueError("formal evaluation cannot inject a fixture adapter")
    if ingest_only and (formal or model_factory is not None):
        raise ValueError("ingest-only mode cannot run a model")
    from . import paper_deepseek, paper_penguin
    alias = os.environ.get("DARA_EVAL_FORMAL_KEY_ENV")
    allowed = {"OPENAI_OFFICIAL_KEY"}
    if dataset in {"longmemeval-v2-small", "agentabstain"}:
        allowed.add(paper_deepseek.KEY)
    if dataset == "personamem-v3":
        allowed.update((paper_penguin.KEY, paper_deepseek.KEY))
    if formal and (alias not in allowed or not os.environ.get(alias)):
        raise RuntimeError("formal probe requires the explicitly approved credential alias")
    out.mkdir(parents=True, exist_ok=False)
    per_turn = max_calls // len(probe.turns)
    source_tags = dataset in {"personamem-v3", "longmemeval-v2-small"}
    plan = {"dataset": dataset, "case": probe.case_id, "coverage": probe.coverage, "grounded": grounded,
            "max_calls": max_calls, "per_turn_cap": per_turn, "query_indexed": False,
            "source_tag_indexed": source_tags,
            "turns": [{"name": turn.name, "fact_records": len(turn.facts),
                       "input_sha256": _input_digest(turn)}
                      for turn in probe.turns]}
    if dataset == "personamem-v3":
        plan["user_request_sha256"] = sha256(probe.turns[0].prompt.encode()).hexdigest()
    if grounded:
        plan["source_input_sha256"] = raw_inputs
    _save(out / "plan.json", plan)
    if ingest_only:
        imports = [await _turn(out, turn, ScriptedModelAdapter(), per_turn,
                               source_tags=source_tags, ingest_only=True) for turn in probe.turns]
        result = plan | {"status": "ingested", "calls": 0, "imports": imports}
        _save(out / "result.json", result)
        return result
    if not formal and model_factory is None:
        return plan | {"status": "planned", "calls": 0}
    result = plan | {"mode": "formal_model_probe" if formal else "injected_test_model",
                     "model": selected_model() if formal else None, "effort": FORMAL_EFFORT if formal else None,
                     "official_suite_score": None, "runs": []}
    factory = formal_model if formal else model_factory
    for turn in probe.turns:
        async with factory(per_turn) as model:
            try:
                row = await _turn(out, turn, model, per_turn, source_tags=source_tags,
                                  trace_positions=source_tags, preserve_request=dataset == "personamem-v3")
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
    if grade_after and result["verified_turns"] == len(probe.turns):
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
    parser.add_argument("--persona-user-turns-only", action="store_true", help="reuse the narrower R6 Persona history")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--formal", action="store_true")
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--ingest", action="store_true", help="import owner facts offline without executing a model turn")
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
                                   formal=args.formal, max_calls=args.max_calls, grounded=args.grounded,
                                   ingest_only=args.ingest, persona_user_turns_only=args.persona_user_turns_only))
    print(json.dumps({key: result.get(key) for key in ("dataset", "case", "status", "calls", "verified_turns")}))
    return 2 if result["status"] == "incomplete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
