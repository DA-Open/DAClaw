"""Pinned public input and scorer boundaries for R1 memory suites."""
from dataclasses import dataclass, replace
from collections.abc import Iterator
from hashlib import file_digest
import json
from itertools import islice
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
MAB_TEMPLATE = "upstream/utils/templates.py"
MAB_FIRST = "ruler_qa1_197K_no0"
_TASK_ID = re.compile(r"[A-Za-z0-9_*.:-]{1,160}")
_MEMORY_CHARS = 2800
_JUDGE_SOURCES = ("infbench_", "longmemeval_")
_JSON_BLOCK = 4 << 20
_JSON_CASE_LIMIT = 16 << 20
_JSON_WS = re.compile(r"[ \t\n\r]*")
_MAB_METRIC_COLUMNS = ["metadata.source", "metadata.qa_pair_ids"]


@dataclass(frozen=True)
class EvaluationQuestion:
    id: str
    prompt: str
    gold: object
    kind: str
    upstream_id: str | None = None
    question_date: str | None = None


@dataclass(frozen=True)
class ReplayCase:
    id: str
    kind: str
    chunks: tuple[str, ...]
    questions: tuple[EvaluationQuestion, ...]


def restricted_file(root: Path, name: str) -> Path:
    parts = name.split("/")
    if any(part in {"", ".", ".."} or ":" in part or "\\" in part for part in parts):
        raise ValueError("invalid source path")
    path = root.joinpath(*parts)
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("source is not a regular in-root file")
    return path


def verified(path: Path, expected: str) -> Path:
    with path.open("rb") as source:
        actual = file_digest(source, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"pinned official file SHA256 mismatch: {path.name}")
    return path


def json_array(path: Path) -> Iterator[dict]:
    """Stream the public 277 MB array one case at a time using stdlib JSON."""
    decoder = json.JSONDecoder()
    with path.open(encoding="utf-8", newline="") as stream:
        if stream.read(1) != "[":
            raise ValueError("expected a JSON case array")
        buffer, offset, first = "", 0, True

        def skip_whitespace():
            nonlocal buffer, offset
            offset = _JSON_WS.match(buffer, offset).end()
            while offset == len(buffer):
                buffer = stream.read(_JSON_BLOCK)
                if not buffer:
                    raise ValueError("unterminated JSON case array")
                offset = _JSON_WS.match(buffer).end()

        while True:
            skip_whitespace()
            if buffer[offset] == "]":
                extra = iter(lambda: stream.read(_JSON_BLOCK), "")
                if buffer[offset + 1:].strip() or any(block.strip() for block in extra):
                    raise ValueError("additional data after case array")
                return
            if not first:
                if buffer[offset] != ",":
                    raise ValueError("expected case delimiter")
                offset += 1
                skip_whitespace()
            first = False
            if buffer[offset] != "{":
                raise ValueError("expected an object case")
            while True:
                try:
                    value, offset = decoder.raw_decode(buffer, offset)
                except json.JSONDecodeError as exc:
                    left = _JSON_CASE_LIMIT - (len(buffer) - offset)
                    if left <= 0 or not (more := stream.read(min(_JSON_BLOCK, left))):
                        raise ValueError("invalid or oversized official case") from exc
                    buffer, offset = buffer[offset:] + more, 0
                    continue
                yield value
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
    stamp = item["question_date"]
    if not isinstance(stamp, str) or not re.fullmatch(
            r"[0-9]{4}/[0-9]{2}/[0-9]{2}(?: \([A-Za-z]{3}\) [0-9]{2}:[0-9]{2})?", stamp):
        raise ValueError("invalid LongMemEval question date")
    question = EvaluationQuestion(question_id, item["question"], item["answer"], kind, question_date=stamp)
    return ReplayCase(question_id, kind, tuple(memories), (question,))


def long_cases(root: Path) -> Iterator[ReplayCase]:
    path = verified(root / LONG_FILE, LONG_HASH)
    for item in json_array(path):
        yield long_case(item)


def _metric(source: str) -> str | None:
    if source.startswith(_JUDGE_SOURCES):
        return None
    if source.startswith("recsys"):
        return "recsys_recall@5"
    if source.startswith("ruler_niah"):
        return "ruler_recall"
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

    template_path = verified(root / MAB_TEMPLATE, TEMPLATE_HASH)
    template = runpy.run_path(str(template_path))["get_template"]
    for split, expected in MAB.items():
        path = verified(root / mab_partition(split), expected)
        for ordinal, batch in enumerate(pq.ParquetFile(path).iter_batches(batch_size=1)):
            yield mab_case(batch.to_pylist()[0], split, ordinal, template)


def mab_partition(split):
    return f"data/{split}-00000-of-00001.parquet"


def mab_task_id(split, ordinal, raw):
    if not isinstance(raw, str) or not _TASK_ID.fullmatch(raw) or raw in {".", ".."}:
        raise ValueError("invalid upstream question ID")
    if split == "Accurate_Retrieval" and ordinal == 0 and raw == MAB_FIRST:
        return raw
    return f"{split}/{ordinal}/{raw}"


def _mab_selection(task):
    if task == MAB_FIRST:
        split, ordinal, raw = "Accurate_Retrieval", 0, task
    else:
        parts = task.split("/")
        if len(parts) != 3 or not re.fullmatch(r"0|[1-9][0-9]{0,8}", parts[1]):
            raise ValueError("invalid MemoryAgentBench question ID")
        split, ordinal, raw = parts[0], int(parts[1]), parts[2]
    if split not in MAB or task != mab_task_id(split, ordinal, raw):
        raise ValueError("unknown MemoryAgentBench question")
    return split, ordinal, raw


def _mab_row(root, split, ordinal, columns=None):
    import pyarrow.parquet as pq

    data = verified(restricted_file(root, mab_partition(split)), MAB[split])
    with pq.ParquetFile(data) as table:
        row = ordinal
        for group in range(table.num_row_groups):
            size = table.metadata.row_group(group).num_rows
            if row < size:
                batches = table.iter_batches(batch_size=1, row_groups=[group], columns=columns)
                return next(islice(batches, row, None)).to_pylist()[0]
            row -= size
    raise ValueError("unknown MemoryAgentBench context")


def mab_partition_metadata(root, split):
    import pyarrow.parquet as pq

    data = verified(restricted_file(root, mab_partition(split)), MAB[split])
    with pq.ParquetFile(data) as table:
        return table.read(columns=_MAB_METRIC_COLUMNS)["metadata"].to_pylist()


def mab_case_source(meta, raw):
    source, identifiers = meta["source"], meta["qa_pair_ids"]
    if not re.fullmatch(r"[a-zA-Z0-9_*-]+", source) or identifiers.count(raw) != 1:
        raise ValueError("unknown or ambiguous MemoryAgentBench question")
    return source, _metric(source)


def mab_score_input(root, task, *, with_answer=False):
    """Resolve the exact corpus row without importing the prompt adapter."""
    split, ordinal, raw = _mab_selection(task)
    columns = [*_MAB_METRIC_COLUMNS, "answers"] if with_answer else _MAB_METRIC_COLUMNS
    item = _mab_row(root, split, ordinal, columns)
    meta = item["metadata"]
    source, metric = mab_case_source(meta, raw)
    answer = item["answers"][meta["qa_pair_ids"].index(raw)] if with_answer else None
    return source, metric, answer


def selected_memory_case(suite: str, root: Path, task: str) -> ReplayCase:
    """Load one pinned question. MemoryAgentBench IDs include their context row."""
    if suite == "longmemeval":
        if not _TASK_ID.fullmatch(task):
            raise ValueError("invalid LongMemEval question ID")
        for item in json_array(verified(restricted_file(root, LONG_FILE), LONG_HASH)):
            if item["question_id"] == task:
                return long_case(item)
        raise ValueError("unknown LongMemEval question")

    if suite != "memoryagentbench":
        raise ValueError("unknown memory benchmark")
    split, ordinal, raw = _mab_selection(task)
    item = _mab_row(root, split, ordinal)
    template = verified(restricted_file(root, MAB_TEMPLATE), TEMPLATE_HASH)
    replay = mab_case(item, split, ordinal, runpy.run_path(str(template))["get_template"])
    matches = [question for question in replay.questions if question.id == raw]
    if len(matches) != 1:
        raise ValueError("unknown or ambiguous MemoryAgentBench question")
    return replace(replay, questions=(replace(matches[0], id=task),))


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
