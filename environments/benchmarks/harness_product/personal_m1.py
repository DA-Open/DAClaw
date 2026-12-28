"""LongMemEval-S and MemoryAgentBench through Dara's daily memory and Worker."""
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from itertools import islice
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic

from httpx import HTTPError

from harness.runtime import messages
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .personal_common import formal_model, new_conversation, post_fact, product_turn
from .personal_m1_inputs import _metric, fact_summary, long_cases, mab_cases, selected_memory_case
from .product import digest, published_reply_text
from .session import product_session

_LONG = {"longmemeval", "longmemeval_s", "longmemeval-s"}
_MAB = "memoryagentbench"
_OFFLINE_ANSWER = "[offline transport probe]"
_MAX_MODEL_CALLS_PER_QUESTION = 20


def _smoke_step(context):
    names = {tool.name for tool in context.tool_specs}
    tool_messages = [message for message in context.messages if message.get("role") == "tool"]
    if not tool_messages and "dialogue.search_facts" in names:
        # No labels or corpus introspection. Test the route with terms from
        # the current request only.
        question = context.goal.splitlines()[-1] or context.goal
        words = re.findall(r"[A-Za-z][A-Za-z'-]{2,24}", question)
        if words:
            return tool_step(("dialogue.search_facts", {"query": " ".join(words[-3:])}))
    if len(tool_messages) == 1 and "dialogue.read_fact" in names:
        summary = tool_messages[0]["content"]
        if ref := re.search(r"memory:mem_[a-f0-9]{32}@[1-9][0-9]*", summary):
            return tool_step(("dialogue.read_fact", {"ref": ref.group()}))
    return result_step(_OFFLINE_ANSWER)


@asynccontextmanager
async def _model(action, max_calls):
    if action == "smoke":
        yield ScriptedModelAdapter([_smoke_step], repeat_last=True)
    else:
        async with formal_model(max_calls) as model:
            yield model


class ReplayClock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def tick(self):
        # Timestamp ties make storage ordering undefined. Dataset dates stay
        # in the archived data; this clock only controls ingestion order.
        self.now += timedelta(microseconds=1)


def _write(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _line(handle, value):
    handle.write(json.dumps(value, ensure_ascii=False) + "\n")
    handle.flush()


def _score_state(dataset, source):
    metric = _metric(source) if dataset == _MAB else None
    return {"metric": metric, "judge_required": metric is None}


async def published_answer(api, cid, reviewed):
    """Export only the verified owner-visible answer. A preview is not a submission."""
    reply = reviewed["reply"]
    if not reviewed["verified"] or reply["status"] != "succeeded":
        return ""
    text = await published_reply_text(api, f"/conversations/{cid}/messages", reply, reviewed["task"]["result_ref"])
    return text if isinstance(text, str) and text.strip() else ""


@dataclass(frozen=True)
class _QuestionDate:
    """Attach the source date as user metadata before the Worker measures its input."""
    builder: object
    prompt: str
    date: str

    async def build(self, task, profile, lease):
        context = await self.builder.build(task, profile, lease)
        view = list(context.messages)
        at = next((i for i, row in enumerate(view) if row["role"] == "user"), None)
        if context.goal != self.prompt or at is None or self.prompt not in view[at]["content"]:
            raise ValueError("changed memory question")
        view.insert(at + 1, messages.user("Date of question: " + self.date, kind="question_date"))
        return context.model_copy(update={"messages": view})


async def _replay_case(case, model, temp, action, on_answer, *, index_history=False):
    notice = None
    if index_history and action == "formal":
        from .longmem_read import FactReadNotice
        notice = FactReadNotice(model)
    clock = ReplayClock()
    memory_count = 0
    archive_refs = {}
    begun = monotonic()
    questions = case.questions[:1] if action == "smoke" else case.questions
    results = []
    ingest_error = None
    route_counts = {}
    try:
        async with product_session(temp, notice or model, clock=clock) as (system, api, routes):
            if any(q.question_date is not None for q in questions):
                question, = questions  # One question per LongMemEval archive.
                system.builder = _QuestionDate(system.builder, question.prompt, question.question_date)
            (await api.patch("/me", json={"use_memory": True})).raise_for_status()
            try:
                for memory in case.chunks:
                    if index_history:
                        from .longmem_archive import archived_summary, archived_tags
                        from .longmem_read import source_tag
                        key = source_tag(memory)
                        response = await api.post("/memories", json={"kind": "fact", "text": memory,
                            "summary": archived_summary(memory), "tags": [*archived_tags(memory)[:15],key]})
                        record = response.raise_for_status().json()
                        if notice:
                            ref = f"memory:{record['id']}@{record['version']}"
                            notice.imported.add(ref)
                            archive_refs[key] = ref
                    else:
                        await post_fact(api, memory, summary=fact_summary(memory))
                    memory_count += 1
                    clock.tick()
            except (HTTPError, ValueError) as exc:
                ingest_error = type(exc).__name__
            ingestion = monotonic() - begun
            if ingest_error is None:
                for number, question in enumerate(questions):
                    if notice:
                        from .longmem_read import historical_candidates
                        selected = historical_candidates(question.prompt,case.chunks)
                        tags = [source_tag(case.chunks[i]) for i in selected]
                        notice.reset([(t,archive_refs[t]) for t in tags])
                    started = monotonic()
                    try:
                        cid = await new_conversation(api, "Memory benchmark query")
                        reviewed = await product_turn(system, api, cid, question.prompt, f"m1-query-{number}",
                                                      workspace=("", ""))
                        prediction = await published_answer(api, cid, reviewed)
                        result = {"id": question.id, "conversation_id": cid, "verified": bool(prediction),
                                  "prediction": prediction, "receipt": reviewed["receipt"],
                                  "published_sha256": digest(prediction.encode()) if prediction else None,
                                  "preview_truncated": bool(reviewed["reply"].get("preview_truncated")),
                                  "task": reviewed["task"], "seconds": monotonic() - started}
                    except (HTTPError, RuntimeError, ValueError, LookupError) as exc:
                        result = {"id": question.id, "verified": False, "prediction": "", "error": type(exc).__name__,
                                  "seconds": monotonic() - started}
                    if notice:
                        result["fact_directory"] = notice.counts
                        result["selected_positions"] = selected
                    on_answer(question, result, ingestion)
                    results.append({key: value for key, value in result.items() if key != "prediction"})
            route_counts = dict(Counter(routes))
    except (HTTPError, RuntimeError, ValueError, LookupError) as exc:
        ingest_error = type(exc).__name__
    if ingest_error:
        for question in questions[len(results):]:
            failure = {"id": question.id, "verified": False, "prediction": "", "error": ingest_error, "seconds": 0.0}
            on_answer(question, failure, monotonic() - begun)
            results.append({key: value for key, value in failure.items() if key != "prediction"})
    return {"case": case.id, "source": case.kind, "planned_memories": len(case.chunks),
            "stored_memories": memory_count, "questions_available": len(case.questions), "product_routes": route_counts,
            "turns": results, "ingest_error": ingest_error}


def _mab_exports(out, groups):
    folder = out / "upstream-format"
    folder.mkdir()
    paths = {}
    for source, rows in groups.items():
        name = source.replace("*", "_star") + "_dara.json"
        _write(folder / name, {"data": rows})
        paths[source] = name
    return paths


def _materialize_cases(data, loader, limit):
    selected = []
    counts = Counter()
    questions = Counter()
    for case in loader(data):
        counts[case.kind] += 1
        questions[case.kind] += len(case.questions)
        if len(selected) < limit:
            selected.append(case)
    return selected, counts, questions


async def replay(dataset, cases, out, action, *, max_calls=None, export_answers=True, index_history=False):
    max_questions = sum(1 if action == "smoke" else len(case.questions) for case in cases)
    if not max_questions:
        raise ValueError("no selected questions")
    summaries = []
    groups = {}
    current = Counter()
    probe_name = "offline-probes.jsonl" if action == "smoke" else "hypotheses.jsonl"
    cap = max_questions * _MAX_MODEL_CALLS_PER_QUESTION if max_calls is None else max_calls
    async with _model(action, cap) as model:
        with (out / probe_name).open("x", encoding="utf-8", newline="\n") as predictions:
            for case in cases:
                def on_answer(question, result, ingestion):
                    prediction = result["prediction"]
                    if action == "smoke":
                        _line(predictions, {"question_id": question.id, "transport_ok": result["verified"],
                                            "smoke_unscored": True})
                    elif dataset != _MAB:
                        _line(predictions, {"question_id": question.id, "hypothesis": prediction})
                    else:
                        if export_answers:
                            used = result.get("task", {}).get("usage", {})
                            raw = {"qa_pair_id": question.id, "query_id": current[case.kind], "query": question.prompt,
                                   "answer": question.gold, "output": prediction,
                                   "input_len": used.get("input_tokens", 0), "output_len": used.get("output_tokens", 0),
                                   "memory_construction_time": ingestion, "query_time_len": result["seconds"],
                                   "dara_verified": result["verified"]}
                            if question.upstream_id:
                                raw["question_id"] = question.upstream_id
                            groups.setdefault(case.kind, []).append(raw)
                        _line(predictions, {"qa_pair_id": question.id, "source": case.kind, "output": prediction,
                                            "verified": result["verified"]})
                        current[case.kind] += 1
                with TemporaryDirectory(prefix="dara-r1-m1-") as sandbox:
                    result = await _replay_case(case, model, Path(sandbox).resolve(), action, on_answer,
                                                index_history=index_history)
                summaries.append(result)
                # Keep case receipts available even if a longer run stops.
                with (out / "product-cases.jsonl").open("a", encoding="utf-8", newline="\n") as witness:
                    _line(witness, result)
    turns = [turn for case in summaries for turn in case["turns"]]
    paths = _mab_exports(out, groups) if groups else {}
    return {"mode": action, "cases_completed": len(summaries), "questions_planned": max_questions,
            "questions_observed": len(turns), "verified_turns": sum(turn["verified"] for turn in turns),
            "scored": False, "prediction_file": probe_name, "upstream_format": paths,
            "metrics": {case.kind: _score_state(dataset, case.kind) for case in cases},
            "ingestion_lane": "explicit_confirmed_fact_import_then_independent_normal_product_chat"}


async def run(dataset: str, data: Path, out: Path, *, action: str, limit: int, question_cap=None,
              task=None, max_calls=None) -> dict:
    """Inspect pinned inputs or run a bounded public product replay."""
    if type(limit) is not int or limit <= 0 or action not in {"inspect", "smoke", "formal"}:
        raise ValueError("expected a positive limit and a known M1 action")
    if dataset in _LONG:
        loader = long_cases
    elif dataset == _MAB:
        loader = mab_cases
    else:
        raise ValueError(f"unknown M1 dataset {dataset}")
    cases = []
    if task is not None:
        if question_cap is not None or limit != 1 or action == "inspect":
            raise ValueError("select one task without the prefix options")
        canonical = "longmemeval" if dataset in _LONG else _MAB
        case = selected_memory_case(canonical, data, task)
        question, = case.questions
        case = replace(case, questions=(replace(question, gold=None),))
        result = await replay(dataset, [case], out, action, max_calls=max_calls, export_answers=False)
        if dataset == _MAB:
            result.update(question_cap=1, partial=True)
    elif action == "inspect":
        cases, counts, questions = _materialize_cases(data, loader, limit)
        result = {"mode": "inspect", "cases_available": sum(counts.values()), "questions_available": sum(questions.values()),
                  "group_cases": dict(counts), "group_questions": dict(questions), "scored": False,
                  "selected_cases": [{"case": case.id, "source": case.kind, "stored_fact_chunks": len(case.chunks),
                                      "source_chars": sum(len(chunk) for chunk in case.chunks),
                                      "questions": len(case.questions)} for case in cases]}
    else:
        if question_cap is not None and (dataset != _MAB or action != "formal"
                                         or type(question_cap) is not int or question_cap < 1):
            raise ValueError("invalid MemoryAgentBench question budget")
        remaining = question_cap
        for case in islice(loader(data), limit):
            if remaining is not None:
                case = replace(case, questions=case.questions[:remaining])
                remaining -= len(case.questions)
            cases.append(case)
            if remaining == 0:
                break
        result = await replay(dataset, cases, out, action)
        if question_cap is not None:
            result.update(question_cap=question_cap, partial=True)
    _write(out / "m1-summary.json", result)
    return result
