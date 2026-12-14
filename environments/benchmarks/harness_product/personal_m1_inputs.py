"""Pinned public input and scorer boundaries for R1 memory suites."""
from dataclasses import dataclass
from collections.abc import Iterator
from hashlib import file_digest
import json
from pathlib import Path
import runpy
import re

LONG_FILE = "longmemeval_s_cleaned.json"
LONG_HASH = "d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442"
MAB = {
    "Accurate_Retrieval": "56c3cd80fb6731a3e53cd1a6be3148f54df60ff2d290ee50e28f8acebf9655c1",
    "Conflict_Resolution": "24d5c3f09ce0ce15625cb9f8a98f44f0d864ca6c94d7b4ad04eb697ca3a5ff45",
    "Long_Range_Understanding": "5ab175461954db67770d4a4cb69e569b513ebb96aceb9ee79b57f67488bcd539",
    "Test_Time_Learning": "5338753be48f925d03318eed66117286e3489025fabe050a547bd086cd7d79c0",
}
TEMPLATE_HASH = "148c40d48d19f155ae845482c4417ba59cfa7ae4e194019509e023bd3a8755dd"
MAB_SCORE_HASH = "d77976be409298970614d477a9d8003850caddb0510e56a7e821a037d98493a2"
MAB_ENTITY_HASH = "63353aca481bc9558b502f91cb98f6fa26438796fdd7e0bc06b5a1532126e8b5"
_MEMORY_CHARS = 2800
_JUDGE_SOURCES = ("infbench_", "longmemeval_")
_REPLAY_PREFIX = "Use evidence from your saved memories. If the requested fact cannot be established, say so."


@dataclass(frozen=True)
class EvaluationQuestion:
    id: str
    prompt: str
    gold: object
    kind: str
    upstream_id: str | None = None


@dataclass(frozen=True)
class ReplayCase:
    id: str
    kind: str
    chunks: tuple[str, ...]
    questions: tuple[EvaluationQuestion, ...]


def verified(path: Path, expected: str) -> Path:
    with path.open("rb") as source:
        actual = file_digest(source, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"pinned official file SHA256 mismatch: {path.name}")
    return path


def json_array(path: Path) -> Iterator[dict]:
    """Stream the public 277 MB array one case at a time using stdlib JSON."""
    decoder = json.JSONDecoder()
    with path.open(encoding="utf-8") as stream:
        if stream.read(1) != "[":
            raise ValueError("expected a JSON case array")
        pending, first = "", True
        while True:
            while not pending.strip():
                pending = stream.read(1 << 20)
                if not pending:
                    raise ValueError("unterminated JSON case array")
            pending = pending.lstrip()
            if pending[0] == "]":
                if (pending[1:] + stream.read()).strip():
                    raise ValueError("additional data after case array")
                return
            if not first:
                if not pending.startswith(","):
                    raise ValueError("expected case delimiter")
                pending = pending[1:]
            first = False
            while True:
                pending = pending.lstrip()
                try:
                    value, end = decoder.raw_decode(pending)
                except json.JSONDecodeError as exc:
                    more = stream.read(1 << 20)
                    if not more or len(pending) > 16 << 20:
                        raise ValueError("invalid or oversized official case") from exc
                    pending += more
                    continue
                if not isinstance(value, dict):
                    raise ValueError("expected an object case")
                yield value
                pending = pending[end:]
                break


def fact_chunks(text: str, caption: str) -> Iterator[str]:
    """Split for the product's fact API without dropping source characters."""
    length = len(text)
    start = 0
    while start < length:
        end = min(start + _MEMORY_CHARS, length)
        if end < length:
            # Prefer a paragraph or word break near the boundary. Keep the
            # separator itself so the source can be reconstructed exactly.
            lower = start + _MEMORY_CHARS // 2
            new_line = text.rfind("\n", lower, end)
            space = text.rfind(" ", lower, end)
            if new_line >= lower:
                end = new_line + 1
            elif space >= lower:
                end = space + 1
        yield caption + "\n" + text[start:end]
        start = end


def long_case(item: dict) -> ReplayCase:
    history = zip(item["haystack_dates"], item["haystack_sessions"], strict=True)
    memories = []
    for ordinal, (stamp, session) in enumerate(history, 1):
        if not isinstance(stamp, str) or not isinstance(session, list):
            raise ValueError("invalid LongMemEval session")
        # Explicit fields prevent has_answer/answer_session_ids from leaking.
        turns = []
        for turn in session:
            role = turn["role"]
            if role not in {"user", "assistant"} or not isinstance(turn["content"], str):
                raise ValueError("invalid LongMemEval historical turn")
            turns.append(f"{role.title()}: {turn['content']}")
        memories.extend(fact_chunks("\n".join(turns), f"Historical session {ordinal}, {stamp}."))
    question_id, kind = item["question_id"], item["question_type"]
    prompt = f"{_REPLAY_PREFIX}\nDate of question: {item['question_date']}\n\n{item['question']}"
    return ReplayCase(question_id, kind, tuple(memories), (EvaluationQuestion(question_id, prompt, item["answer"], kind),))


def long_cases(root: Path) -> Iterator[ReplayCase]:
    path = verified(root / LONG_FILE, LONG_HASH)
    for item in json_array(path):
        yield long_case(item)


def _metric(source: str) -> str | None:
    if source.startswith(_JUDGE_SOURCES):
        return None
    if source.startswith("recsys"):
        return "recsys_recall@5"
    if source.startswith(("icl_", "detective_qa")):
        return "exact_match"
    if source.startswith(("eventqa_", "ruler_", "factconsolidation_")):
        return "substring_exact_match"
    raise ValueError(f"unknown official MemoryAgentBench source {source!r}")


def mab_case(item: dict, split: str, ordinal: int, template) -> ReplayCase:
    meta = item["metadata"]
    source = meta["source"]
    if not re.fullmatch(r"[a-zA-Z0-9_*-]+", source):
        raise ValueError("invalid official MemoryAgentBench source")
    _metric(source)
    fmt = template(source.lower(), "query", "Agentic_memory")
    questions = []
    upstream = meta.get("question_ids") or [None] * len(item["questions"])
    for question, gold, identifier, reference in zip(
        item["questions"], item["answers"], meta["qa_pair_ids"], upstream, strict=True,
    ):
        if not isinstance(question, str) or not isinstance(identifier, str):
            raise ValueError("invalid official MemoryAgentBench question")
        # Official templates at this pinned commit need only the question.
        # Never pass the general metadata mapping or gold to format().
        questions.append(EvaluationQuestion(identifier, fmt.format(question=question), gold, source, reference))
    return ReplayCase(f"{split}-{ordinal}", source, tuple(fact_chunks(item["context"], "Saved source passage.")),
                      tuple(questions))


def mab_cases(root: Path) -> Iterator[ReplayCase]:
    import pyarrow.parquet as pq

    template_path = verified(root / "upstream/utils/templates.py", TEMPLATE_HASH)
    template = runpy.run_path(str(template_path))["get_template"]
    for split, expected in MAB.items():
        path = verified(root / "data" / f"{split}-00000-of-00001.parquet", expected)
        for ordinal, batch in enumerate(pq.ParquetFile(path).iter_batches(batch_size=1)):
            yield mab_case(batch.to_pylist()[0], split, ordinal, template)


def fact_summary(text):
    # Source-only preview; no question-specific indexing or preselection.
    data = text.partition("\n")[2]
    # Dialogue exports often contain a long assistant reply between short
    # updates from the user. Keep those updates visible to summary retrieval.
    if text.startswith("Historical session "):
        updates = [line.removeprefix("User: ") for line in data.splitlines() if line.startswith("User: ")]
        if updates:
            data = " ".join(updates)
    return " ".join(data.split())[:280] or "Saved source passage"
