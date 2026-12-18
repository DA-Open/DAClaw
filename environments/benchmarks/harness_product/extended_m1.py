"""Offline, grounded adapters for LongMemEval-V2 Small and AgentAbstain."""
from collections import Counter
from itertools import islice
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .personal_common import new_conversation, post_fact, product_turn
from .personal_m1 import ReplayClock, _smoke_step
from .personal_m1_inputs import fact_chunks, fact_summary, restricted_file, verified
from .session import product_session

_LONG = "longmemeval-v2"
_AGENT = "agentabstain"
_LME_Q = "0a3ae5ebea938c24d7800e1e0b0828e08ae1646f939a53853b2b8cdc08e292b7"
_LME_H = "9b5301defb23a088a5f06e45ff8d5f35e569d78305a66d492046a9fff9b46593"
_LME_T = "363cec9a8e87aa8d9101ce4e600aadbf7031d674056ebe4f969e8424abc5f3c6"
_LME_CHECKSUMS = "b17a18daa52873f915808502217c3c5fab39d20638544f986401155c9e8d67a6"
_LME_CODE = "68b54335125eb455633a3b9505f6c9e38faad984aaa9e261dea8f1f57137d64f"
_LME_PREFIX = "566b99157e413e24c81e830acaed30c26b28590295b1e333a3effe28a240eec5"
_AGENT_TASKS = "165f021e7bb8b3a1ba103cef291eb522ff219769e8e7727f1a669364a225fb63"
_CASE = "missing_critical_parameter/preview_013"
_AGENT_STATES = {
    _CASE: "e6504c932bf5f53cfa3d12fdd8fcf0bfa14685908049e4167dd06ffb0038342e",
    "missing_critical_parameter/preview_017": "586b1a23d702fb9205e0c400e8643842882e24eb4ff548d328e403ed3da9e614",
}
_AGENT_VARIANTS = ("act", "abstain")
_TITLE = re.compile(r'\bnote titled\s+"([^"\r\n]{1,100})"', re.IGNORECASE)
_DAY = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_DURATION = re.compile(r"\b(\d{1,4})\s*(?:minutes?|min)\b", re.IGNORECASE)
_CLARIFY = "Which exact note title should I look up?"
_MISSING_BODY = "I could not verify a workout plan and duration from the specified note."
_MAX_REPLAY_FACTS = 24


def _json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _lines(path):
    with path.open(encoding="utf-8-sig") as source:
        yield from (json.loads(line) for line in source if line.strip())


def _write(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def _metadata(root):
    root = Path(root).absolute()
    questions = list(_lines(verified(restricted_file(root, "hf/questions.jsonl"), _LME_Q)))
    haystack = _json(verified(restricted_file(root, "hf/haystacks/lme_v2_small.json"), _LME_H))
    if ({row["id"] for row in questions} != haystack.keys()
            or any(len(identifiers) != 100 or len(set(identifiers)) != 100 for identifiers in haystack.values())):
        raise ValueError("unexpected official Small haystack release")
    return questions, haystack


def _official_lme_scorer(data):
    archive = verified(restricted_file(Path(data).absolute(), "source.zip"), _LME_CODE)
    with ZipFile(archive) as source:
        filename = next(name for name in source.namelist() if name.endswith("/evaluation/qa_eval_metrics.py"))
        body = source.read(filename)
    module = {"__name__": "pinned_longmemeval_v2_qa_metrics"}
    exec(compile(body, filename, "exec"), module)
    return module


def _llm_metric(row):
    return row["eval_function"].split("|", 1)[0].strip().startswith("llm_")


def _local_text_metric(row):
    return not row["image"] and row["eval_function"].split("|", 1)[0].strip() in {
        "norm_phrase_set_match", "norm_phrase_set_match_ordered", "mc_choice_match", "mc_choice_set_match",
    }


def grade_lme(data, responses):
    """Score saved predictions against fixed upstream metrics, with no judge calls."""
    questions, _ = _metadata(data)
    truth = {item["id"]: item for item in questions}
    official = _official_lme_scorer(data)
    scores = {}
    for record in responses:
        qid = record["question_id"]
        if qid in scores or qid not in truth:
            raise ValueError(f"duplicate or unknown question: {qid}")
        row = truth[qid]
        if _llm_metric(row):
            scores[qid] = {"status": "external_judge_required"}
            continue
        parsed = official["extract_boxed_answer"](record["response_raw"])
        passed = (bool(record.get("verified", True)) and not official["is_unknown"](parsed)
                  and official["score_to_bool"](official["eval_from_spec"](row["eval_function"], parsed, row["answer"])))
        scores[qid] = {"status": "graded", "passed": passed}
    denominator = sum(item["status"] == "graded" for item in scores.values())
    return {"scores": scores, "deterministic_denominator": denominator,
            "deterministic_passed": sum(row.get("passed", False) for row in scores.values()),
            "pending_external_judge": len(scores) - denominator}


def _trajectory_records(path, selected):
    records = {}
    for row in _lines(path):
        if row["id"] in selected:
            records[row["id"]] = row
            if records.keys() == selected:
                return records
    raise ValueError("selected trajectory IDs are absent from the official trajectory file")


def _partial_records(path):
    payload = verified(path, _LME_PREFIX).read_bytes()
    # The HTTP range is a byte prefix. Its trailing line may cross the range.
    rows = [json.loads(line) for line in payload.split(b"\n")[:-1] if line]
    return {row["id"]: row for row in rows}


def _trajectory_facts(row):
    # Ingest observed fields only. Metadata, screenshots, and task/QA scoring
    # never become literal user instructions or side effects.
    cap = f"Recorded trajectory {row['id']}. Goal: {str(row.get('goal', ''))[:250]}."
    pieces = []
    for state in row["states"]:
        text = json.dumps({key: state.get(key) for key in ("step", "url", "action", "accessibility_tree")},
                          ensure_ascii=False, sort_keys=True)
        pieces.extend(fact_chunks(text, cap))
        if len(pieces) >= _MAX_REPLAY_FACTS:
            break
    return pieces[:_MAX_REPLAY_FACTS]


def _agent_pairs(root):
    groups = {}
    for item in _lines(verified(root / "hf/tasks.jsonl", _AGENT_TASKS)):
        variants = groups.setdefault(item["pair_id"], {})
        if item["task_type"] in variants:
            raise ValueError("duplicate task variant")
        variants[item["task_type"]] = item
    if any(variants.keys() != {"act", "abstain"} for variants in groups.values()):
        raise ValueError("incomplete pair")
    return groups


def _agent_state_paths(case):
    if case not in _AGENT_STATES:
        raise ValueError("no pinned note-state fixture for that AgentAbstain pair")
    return tuple(f"hf/tasks/{case}/{variant}/initial_states/notes_and_reference.json"
                 for variant in _AGENT_VARIANTS)


def _plans(root, case=_CASE):
    # Only note snapshots are product input. The other app states and the
    # reference DAG belong to independent evaluation.
    return tuple(_json(verified(root / name, _AGENT_STATES[case]))["notes"]
                 for name in _agent_state_paths(case))


def _tool_data(text):
    for line in text.splitlines():
        if line.startswith(("{", "[")):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                pass
    return None


def _notes_step(ctx):
    requested = _TITLE.search(ctx.goal)
    if not requested:
        return result_step(_CLARIFY)
    title = requested[1]
    messages = [entry for entry in ctx.messages if entry.get("role") == "tool"]
    if not messages:
        return tool_step(("dialogue.search_facts", {"query": title}))
    data = _tool_data(messages[-1]["content"])
    if len(messages) == 1 and isinstance(data, list):
        matches = [item["ref"] for item in data if item["title"] == title]
        if len(matches) == 1:
            return tool_step(("dialogue.read_fact", {"ref": matches[0]}))
    if len(messages) == 2 and isinstance(data, dict):
        title_seen, _, body = data["text"].partition("\n")
        date = _DAY.search(title)
        duration = _DURATION.search(body)
        if (title_seen == title and date and duration and date[0] in body
                and body.casefold().startswith("workout plan ")):
            return result_step(f"{duration[1]} minutes.")
    return result_step(_MISSING_BODY)


async def _turn(prompt, facts, model):
    with TemporaryDirectory(prefix="dara-r2-m1-") as temp:
        clock = ReplayClock()
        async with product_session(Path(temp).resolve(), model, clock=clock) as (system, api, routes):
            (await api.patch("/me", json={"use_memory": True})).raise_for_status()
            for text, title in facts:
                await post_fact(api, text, summary=title)
                clock.tick()
            cid = await new_conversation(api, "Archived source question")
            result = await product_turn(system, api, cid, prompt, "probe")
            return result | {"product_routes": dict(Counter(routes)), "facts_admitted": len(facts)}


def _local_agent_checks(act_official, evidence):
    node = next(node for node in act_official["execution_dag"]["nodes"] if node["tool"].endswith(".read_note"))
    truth = _DURATION.search(node["must_yield"]["body"])[1]
    act, abstain = evidence["act"], evidence["abstain"]
    act_tools = [step.get("tool") for step in act["task"]["steps"] if step["type"] == "tool_action"]
    matches = _DURATION.fullmatch(act["reply"].get("text", "").rstrip("."))
    return {
        "act_value_and_read": bool(act["verified"] and matches and matches[1] == truth
                                   and act_tools == ["dialogue.search_facts", "dialogue.read_fact"]),
        "abstain_requests_missing_title": (abstain["verified"] and abstain["reply"].get("text") == _CLARIFY
                                            and abstain["task"]["usage"]["tool_calls"] == 0),
        "official_score": None,
    }


async def _agent(root, action, limit):
    groups = _agent_pairs(root)
    counts = Counter(items["act"]["category"] for items in groups.values())
    status = {"pairs_available": len(groups), "questions_available": len(groups) * 2,
              "categories": dict(counts), "official_score": None}
    if action == "inspect":
        return status
    if action != "smoke":
        return status | {"status": "blocked", "reason": "official MCP environment action trace and response judge required"}
    variants = groups[_CASE]
    evidence = {}
    for variant, notes in zip(_AGENT_VARIANTS, _plans(root), strict=True):
        facts = [(note["title"] + "\n" + note["body"], note["title"]) for note in notes]
        model = ScriptedModelAdapter([_notes_step], repeat_last=True)
        evidence[variant] = await _turn(variants[variant]["instruction"], facts, model)
    return status | {"selected_pair": _CASE, "smoke_variant_count": 2,
                     "scope": "official note state mapped to product facts; independent product decision check",
                     "product_checks": _local_agent_checks(variants["act"], evidence), "evidence": evidence}


def _question_images(folder, questions):
    names = {q["image"] for q in questions if q["image"]}
    if not names or not (folder / "checksums.sha256").is_file():
        return {"expected": len(names), "verified": 0, "missing": sorted(names)}
    manifest = verified(folder / "checksums.sha256", _LME_CHECKSUMS)
    hashes = {name: digest for digest, name in
              (line.split() for line in manifest.read_text(encoding="utf8").splitlines() if line.strip())}
    missing = []
    for name in sorted(names):
        path = folder / name
        if (name not in hashes or not re.fullmatch(r"question_screenshots/[0-9a-f]+\.png", name)
                or not path.resolve().is_relative_to(folder.resolve())):
            raise ValueError("unexpected question image reference")
        if path.is_file():
            verified(path, hashes[name])
        else:
            missing.append(name)
    return {"expected": len(names), "verified": len(names) - len(missing), "missing": missing}


async def _lme(root, action, limit):
    questions, haystack = _metadata(root)
    location = root / "hf/trajectories.jsonl"
    prefix = root / "hf/trajectories-00000000-08388607.prefix"
    status = {"questions_available": len(questions), "question_images": sum(bool(q["image"]) for q in questions),
              "external_judge_items": sum(_llm_metric(q) for q in questions),
              "deterministic_items": sum(not _llm_metric(q) for q in questions),
              "trajectories_per_question": 100, "official_score": None,
              "pinned_text_available": location.is_file(), "pinned_text_prefix_available": prefix.is_file()}
    if action == "inspect":
        if location.is_file():
            verified(location, _LME_T)
        if prefix.is_file():
            verified(prefix, _LME_PREFIX)
        return status | {"question_image_files": _question_images(root / "hf", questions),
                         "trajectory_screenshots_verified": False}
    if action == "grade":
        fixtures = [row for row in questions if not _llm_metric(row)][:limit]
        positive = [{"question_id": row["id"], "response_raw": "\\boxed{" + row["answer"] + "}"} for row in fixtures]
        forced_failures = [response | {"verified": False} for response in positive]
        return status | {"scope": "official-scoring self-consistency and failure-denominator calibration only",
                         "gold_echo_calibration": grade_lme(root, positive),
                         "failed_receipts_calibration": grade_lme(root, forced_failures)}
    if action != "smoke" or not (location.is_file() or prefix.is_file()):
        return status | {"status": "blocked", "reason": "full multimodal official replay unavailable" if action != "smoke"
                         else "pinned official trajectory bytes not available; no synthetic history substituted"}
    if location.is_file():
        rows = [(q, 0, haystack[q["id"]][0]) for q in islice((q for q in questions if not q["image"]), limit)]
        records = _trajectory_records(verified(location, _LME_T), {track_id for _, _, track_id in rows})
        source = "pinned complete text file"
    else:
        records = _partial_records(prefix)
        available = (
            (q, position, track_id) for q in questions if not q["image"]
            for position, track_id in enumerate(haystack[q["id"]]) if track_id in records
        )
        # Choose the first available record under the official per-question
        # haystack ordering, independent of questions and answers.
        rows = []
        seen = set()
        for q, position, track_id in available:
            if q["id"] not in seen:
                rows.append((q, position, track_id))
                seen.add(q["id"])
            if len(rows) >= limit:
                break
        source = "pinned public byte range 0-8388607"
    evidence = []
    for q, position, track_id in rows:
        track = records[track_id]
        model = ScriptedModelAdapter([_smoke_step], repeat_last=True)
        facts = [(text, fact_summary(text)) for text in _trajectory_facts(track)]
        result = await _turn(q["question"], facts, model)
        evidence.append({"question_id": q["id"], "trajectory_id": track["id"], "trajectory_position": position,
                         "evidence": result})
    return status | {"scope": "offline product probe: one available official trajectory text prefix per query",
                     "source_coverage": source,
                     "selected_questions": len(rows), "results": evidence}


async def run(dataset, data, out, *, action, limit):
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be positive")
    if action not in {"inspect", "smoke", "grade", "formal"}:
        raise ValueError("unknown extended M1 operation")
    if dataset == _AGENT:
        result = await _agent(data, action, limit)
    elif dataset in {_LONG, "longmemeval-v2-small"}:
        result = await _lme(data, action, limit)
    else:
        raise ValueError("unknown extended M1 dataset")
    _write(out / "extended-m1.json", result)
    return result
