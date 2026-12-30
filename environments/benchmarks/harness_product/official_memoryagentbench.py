"""Three consecutive Conflict Resolution questions on one upstream sentence-chunk stream."""
import argparse
import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import re
from tempfile import TemporaryDirectory
from collections import Counter
import subprocess

from . import personal_m1_inputs as mi

SPLIT = "Conflict_Resolution"
SOURCE = "factconsolidation_mh_6k"
CHUNK_SIZE = 512  # Official agent_chunk_size option, sized for Dara's memory fact API.
_CHUNK = """
import json, sys, runpy, nltk
nltk.data.find('tokenizers/punkt')
nltk.data.find('tokenizers/punkt_tab/english')
# The upstream function requests a download even when already cached. No online lookup.
nltk.download = lambda resource, **opts: bool(nltk.data.find('tokenizers/' + resource))
split = runpy.run_path(sys.argv[1])["chunk_text_into_sentences"]
parts = split(sys.stdin.read(), chunk_size=int(sys.argv[2]))
print(json.dumps(parts, ensure_ascii=False))
"""


def environment(assets):
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PYTHONPATH", "TEMP", "TMP", "TMPDIR")
           if key in os.environ}
    env.update(HOME=str(assets), USERPROFILE=str(assets), NLTK_DATA=str(assets / "nltk"), TIKTOKEN_CACHE_DIR=str(assets / "tiktoken"))
    return env


def prepare(bank, assets, python):
    row = mi._mab_row(bank, SPLIT, 0)
    if row["metadata"]["source"] != SOURCE:
        raise ValueError("Changed source")
    template = runpy.run_path(str(mi.verified(bank / mi.MAB_TEMPLATE, mi.TEMPLATE_HASH)))["get_template"]
    scorer = mi.verified(bank / "upstream/utils/eval_other_utils.py", mi.MAB_SCORE_HASH)
    case = mi.mab_case(row, SPLIT, 0, template)
    chunks = json.loads(subprocess.check_output(
        [str(python), "-B", "-s", "-X", "utf8", "-c", _CHUNK, str(scorer), str(CHUNK_SIZE)],
        input=row["context"].encode(), env=environment(assets), timeout=120))
    if not chunks or max(map(len, chunks)) > 2800:
        raise ValueError("Chunks would exceed Dara's fact limit")
    questions = case.questions[:3]
    if [q.id for q in questions] != [f"{SOURCE}_no{i}" for i in range(3)]:
        raise ValueError("Unexpected question order")
    return replace(case, chunks=tuple(chunks), questions=questions)


def passage_summary(text):
    # Upstream sentence chunks have no synthetic first-line heading.
    return " ".join(text.split())[:280]


def query_subject(prompt):
    """Use only the question, excluding static upstream demonstrations."""
    question = prompt.rsplit("Now Answer the Question:", 1)[-1].split("\nAnswer:")[0]
    subject = re.findall(r"\b[A-Z][\w'-]*(?:\s+(?:(?:of|the)\s+)?[A-Z][\w'-]*)+\b", question)
    name = re.sub(r"'s$", "", subject[-1]) if subject else question.strip()
    return name[:120]


def _passage_tag(text):
    # A public-content key, never an answer or a benchmark identifier.
    return "source" + sha256(text.encode()).hexdigest()[:16]


def _linked_positions(chunks, subject):
    """Find time-ordered evidence using a repeated phrase across adjacent relation clauses.

    Keep the most recent direct mention and two dated observations of a linked
    subject when available. Selection is over source passages, not inferred facts.
    """
    tokens = lambda s: tuple(re.findall(r"[^\W_]+", s.casefold()))
    name = tokens(subject)
    if len(name) < 2:
        return []
    clauses = []
    for index, chunk in enumerate(chunks):
        for sentence in re.split(r"(?:^|\s)\d+\.\s*|[.!?]\s+|\n", chunk):
            words = tokens(sentence)
            if len(words) >= 3:
                clauses.append((index, words))
    seeds = [(index, words) for index, words in clauses
             if any(words[j:j + len(name)] == name for j in range(len(words) - len(name) + 1))]
    if not seeds:
        return []
    anchor, current = seeds[-1]
    # A suffix/prefix overlap is more specific than loose co-occurrence.
    # Do not traverse a generic word, the query itself, or repeated duplicates.
    for width in range(min(len(current) - 1, 6), 1, -1):
        phrase = current[-width:]
        if phrase == name or name[-width:] == phrase:
            continue
        related = [(index, words) for index, words in clauses
                   if len(words) > width + 1 and words[:width] == phrase and words != current]
        if not related:
            continue
        chosen = [anchor]
        for index, words in reversed(related):
            if index not in chosen:
                chosen.append(index)
            if len(chosen) == 3:
                break
        for index, words in reversed(seeds[:-1]):
            if index not in chosen and words != current and len(chosen) < 3:
                chosen.append(index)
        if len(chosen) >= 2:
            return sorted(chosen)
    return []


def _ordered_candidates(message, positions):
    """Use only authorized directory rows, never IDs embedded in a fact's title."""
    if message.get("name") != "dialogue.search_facts" or message.get("is_error"):
        return [], False
    try:
        status, payload, action = message["content"].split("\n")
        if status != "status: succeeded" or not action.startswith("action: "):
            return [], False
        rows = json.loads(payload)
    except (KeyError, AttributeError, ValueError, RecursionError):
        return [], False
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return [], False
    if any(row.get("next") == "ask_user_to_choose" for row in rows):
        return [], True
    from .longmem_read import readable_fact_row
    refs = {r["ref"] for r in rows if readable_fact_row(r, positions)}
    return sorted(refs, key=positions.__getitem__), False


def _followup(context, pending, positions, attempted, output):
    """Only acknowledge the latest model search batch from this same task."""
    from .longmem_read import readable_fact_row
    from harness.contracts import canonical_json
    from harness.runtime.models.base import estimate_tokens

    budget = context.remaining_budget
    tools = {spec.name: spec for spec in context.tool_specs}
    reader = tools.get("dialogue.read_fact")
    if (not pending or pending[0] != context.task_id or not reader or not reader.read_only
            or reader.side_effects or "submit_result" not in tools or budget.tool_calls < 1
            or budget.model_calls < 2 or budget.seconds < 1):
        return []
    ids = pending[1]
    if not ids or any(not i for i in ids) or len(set(ids)) != len(ids):
        return []
    results = [m for m in context.messages if m.get("role") == "tool" and m.get("tool_call_id") in ids]
    if tuple(m.get("tool_call_id") for m in results) != ids:
        return []
    refs = set()
    for m in results:
        if m.get("name") != "dialogue.search_facts" or m.get("is_error"):
            return []
        try:
            status, payload, action = m["content"].split("\n")
            rows = json.loads(payload)
            if not isinstance(rows, list) or len(rows) > 5 or canonical_json(rows) != payload:
                return []
        except (KeyError, ValueError, AttributeError, RecursionError):
            return []
        if status != "status: succeeded" or not re.fullmatch("action: act_[a-f0-9]{32}", action):
            return []
        for row in rows:
            if not readable_fact_row(row, positions):
                return []
            if row["ref"] not in attempted:
                refs.add(row["ref"])
    # The control action submit_result needs a model turn, not a seventh tool.
    # Reserve both contexts and output windows plus a full page per read.
    cost = 2 * (estimate_tokens(context.messages, context.tool_specs) + output)
    slots = min(2, budget.tool_calls, max(0, budget.total_tokens - cost) // 4096)
    return sorted(refs, key=positions.__getitem__)[:slots]


def _read_notice(context, prefix, output):
    """Stay inside the existing reservation and never split a tool exchange."""
    from harness.runtime.models.base import estimate_tokens

    at = len(prefix)
    if (not output or not prefix or prefix[-1].get("tool_calls") or context.messages[:at] != prefix or
            (at < len(context.messages) and context.messages[at]["role"] == "tool")):
        return context, output
    messages = list(context.messages)
    messages.insert(at, {"role": "system", "kind": "budget_reminder",
                         "content": "Dara: if further lookup is needed, reserve one tool call for reading "
                                    "authorized evidence. A directory title alone is not evidence."})
    original = estimate_tokens(context.messages, context.tool_specs)
    updated = estimate_tokens(messages, context.tool_specs)
    window = min(original + output, context.remaining_budget.total_tokens) - updated
    if window <= 0:
        return context, output
    return context.model_copy(update={"messages": messages}), min(window, output)


async def replay_product(case, out, *, diagnostic=False, prefetch=False):
    from . import personal_m1 as runner
    from .personal_common import new_conversation, post_fact, product_turn
    from .session import product_session
    from harness.runtime.models import ScriptedModelAdapter, tool_step, result_step

    probe = {}
    positions = {}
    def scripted(context):
        messages = [m for m in context.messages if m.get("role") == "tool"]
        if not messages:
            linked = _linked_positions(case.chunks, probe["subject"])
            probe["indexed_positions"] = linked
            lookup = " ".join(_passage_tag(case.chunks[i]) for i in linked) or probe["subject"]
            return tool_step(("dialogue.search_facts", {"query": lookup, "multiple": True}))
        if len(messages) == 1:
            refs, asked = _ordered_candidates(messages[0], positions)
            probe["results"] = len(refs)
            probe["choice_requested"] = asked
            probe["source_positions"] = [positions[ref] for ref in refs]
            if refs:
                return tool_step(*[("dialogue.read_fact", {"ref": ref}) for ref in refs])
        else:
            text = "\n".join(m["content"] for m in messages[1:])
            probe["read_chars"] = len(text)
            probe["subject_seen"] = probe["subject"].casefold() in text.casefold()
            probe["numbered_facts"] = len(re.findall(r"\b\d+\.\s+[A-Z]", text))
        return result_step("[offline transport probe]")

    class WithSearch:
        """Local retrieval steps share the task's normal tool and context limits."""
        def __init__(self, base):
            self.base = base
            self.automatic = 0
            self.real = 0

        def __getattr__(self, name):
            return getattr(self.base, name)

        async def next_step(self, context, *, max_output_tokens=None):
            nonlocal pending, prefix
            kinds = probe.setdefault("step_kinds", [])
            request = None
            if not probe.get("model_started"):
                first = scripted(context)
                if first.tool_calls and probe.get("policy_steps", 0) < 2:
                    request = first
            elif prefetch and not diagnostic and pending and self.real < 30:
                refs = _followup(context, pending, positions, attempted, max_output_tokens or 4096)
                pending = None
                if refs:
                    probe["followup_positions"] = [positions[ref] for ref in refs]
                    request = tool_step(*[("dialogue.read_fact", {"ref": ref}) for ref in refs])
            if request is not None:
                attempted.update(c.args["ref"] for c in request.tool_calls if c.tool == "dialogue.read_fact")
                kinds.append("followup" if probe.get("model_started") else "prefetch")
                probe["policy_steps"] = probe.get("policy_steps", 0) + 1
                self.automatic += 1
                return await ScriptedModelAdapter([request]).next_step(context, max_output_tokens=max_output_tokens)
            if prefetch and not diagnostic:
                if (not probe.get("model_started") and context.remaining_budget.tool_calls == 2
                        and any(t.name == "dialogue.read_fact" for t in context.tool_specs)):
                    prefix = list(context.messages)
                if prefix:
                    original = context
                    context, max_output_tokens = _read_notice(context, prefix, max_output_tokens)
                    if context is original:
                        prefix = None
                    else:
                        probe.setdefault("notice_windows", []).append(max_output_tokens)
            probe["model_started"] = True
            kinds.append("model")
            self.real += 1
            step = await self.base.next_step(context, max_output_tokens=max_output_tokens)
            if prefetch and not diagnostic:
                attempted.update(c.args["ref"] for c in step.tool_calls if c.tool == "dialogue.read_fact"
                                 and isinstance(c.args.get("ref"), str))
                if (not probe.get("followup_positions") and step.tool_calls
                        and all(c.tool == "dialogue.search_facts" for c in step.tool_calls)):
                    pending = (context.task_id, tuple(c.native_call_id for c in step.tool_calls))
            return step

    clock = runner.ReplayClock()
    rows, probes, turns = [], [], []
    async with runner._model("smoke" if diagnostic else "formal", 30) as backend:
        model = ScriptedModelAdapter([scripted], repeat_last=True) if diagnostic else backend
        if prefetch or diagnostic:
            model = WithSearch(model)
        with TemporaryDirectory() as sandbox:
            async with product_session(Path(sandbox).resolve(), model, clock=clock) as (system, api, _):
                (await api.patch("/me", json={"use_memory": True})).raise_for_status()
                for index, text in enumerate(case.chunks):
                    response = await api.post("/memories", json={"kind": "fact", "text": text,
                                              "summary": passage_summary(text), "tags": [_passage_tag(text)]})
                    record = response.raise_for_status().json()
                    positions[f"memory:{record['id']}@{record['version']}"] = index
                    clock.tick()
                for number, q in enumerate(case.questions):
                    pending, attempted, prefix = None, set(), None
                    probe = {"id": q.id, "subject": query_subject(q.prompt)}
                    cid = await new_conversation(api, "Memory benchmark query")
                    reviewed = await product_turn(system, api, cid, q.prompt, f"m1-query-{number}", workspace=("", ""))
                    prediction = await runner.published_answer(api, cid, reviewed)
                    verified = bool(prediction)
                    turns.append({"id": q.id, "verified": verified, "task": reviewed["task"],
                                  "published_sha256": sha256(prediction.encode()).hexdigest() if verified else None,
                                  "preview_truncated": bool(reviewed["reply"].get("preview_truncated"))})
                    probes.append(probe)
                    rows.append(dict(qa_pair_id=q.id, source=case.kind, output=prediction, verified=verified))
    result = dict(stored_memories=len(case.chunks), questions_observed=len(rows),
                  verified_turns=sum(row["verified"] for row in rows), turns=turns)
    if prefetch:
        result.update(retrieval_policy_steps=model.automatic, model_dispatches=model.real, probes=probes)
    if diagnostic:
        result.update(probes=probes, real_model_calls=0, retrieval_policy_steps=model.automatic)
    else:
        (out / "hypotheses.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return result, rows


def diagnose(run, case):
    report = json.loads((run / "report.json").read_bytes())
    if report["chunk_sha256"] != [sha256(t.encode()).hexdigest() for t in case.chunks]:
        raise ValueError("Historical memory stream changed")
    old = json.loads((run / "product-cases.jsonl").read_bytes())
    if [t["id"] for t in old["turns"]] != [q.id for q in case.questions]:
        raise ValueError("Unexpected history order")
    return {
        "legacy_fallback_summaries": sum(mi.fact_summary(t) == "Saved source passage" for t in case.chunks),
        "new_unique_titles": len({passage_summary(t)[:80] for t in case.chunks}),
        "historical_steps": {t["id"]: dict(Counter(step.get("tool", step["type"])
                             for step in t["task"]["steps"])) for t in old["turns"]},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "solve", "diagnose", "prefetch"))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    bank, assets, out = args.bank.resolve(), args.assets.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    case = prepare(bank, assets, args.python)
    report = dict(action=args.action, source=SOURCE, agent_chunk_size=CHUNK_SIZE,
                  chunk_sha256=[sha256(t.encode()).hexdigest() for t in case.chunks],
                  prompts=[q.prompt for q in case.questions], expected=[q.id for q in case.questions])
    if args.action in {"solve", "diagnose", "prefetch"}:
        from . import paper_deepseek
        if args.action != "diagnose" and os.environ.get("DARA_EVAL_FORMAL_KEY_ENV") != paper_deepseek.KEY:
            raise ValueError("Require DeepSeek")
        # The product receives no labels. Join them only after the session has closed.
        blind = replace(case, questions=tuple(replace(q, gold=None) for q in case.questions))
        report["execution"], rows = asyncio.run(replay_product(blind, out, diagnostic=args.action == "diagnose",
                                                              prefetch=args.action == "prefetch"))
        if args.action == "diagnose":
            report.update(diagnose(assets / "live", blind))
            (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(report["legacy_fallback_summaries"], report["new_unique_titles"], report["execution"]["probes"])
            return
    else:
        rows = [dict(qa_pair_id=q.id, source=SOURCE, verified=True, output="NO_RESPONSE") for q in case.questions]
    if [r["qa_pair_id"] for r in rows] != report["expected"] or any(r["source"] != SOURCE for r in rows):
        raise ValueError("Predictions omitted or reordered questions")
    answers = [dict(qa_pair_id=q.id, output=r["output"], answer=q.gold, dara_verified=r["verified"])
               for q, r in zip(case.questions, rows, strict=True)]
    folder = out / "upstream-format"
    folder.mkdir()
    (folder / f"{SOURCE}_dara.json").write_text(json.dumps({"data": answers}), encoding="utf-8")
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    result = out / "metrics.json"
    subprocess.run([str(args.python), "-s", "-B", "-X", "utf8", "-m", __package__ + ".personal_m1_score",
                    str(bank), str(folder), str(result)], env=environment(assets), check=True, timeout=120)
    print(args.action, len(case.chunks), json.loads(result.read_bytes())["metrics"][SOURCE])


if __name__ == "__main__":
    main()
