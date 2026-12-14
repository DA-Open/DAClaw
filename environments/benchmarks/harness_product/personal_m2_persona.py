"""PersonaMem-v3 raw-evidence projection and official output adaptation."""
from __future__ import annotations

from collections import Counter
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .personal_common import new_conversation, post_fact, product_turn
from .session import product_session


REVISION = "7b00a090b35b7293e6efeeb19494207f32b5a9ee"
CODE = "ad80a3b1b322129fb0585ead33b129a87bb4e387"
TEXT_TASKS = ("chatbot_personalized_response", "new_suggestions_chatbot", "personal_qa_hallucination")
CHAT_APPS = ("chatbot", "ai_studio")
SOCIAL_APPS = ("facebook", "instagram", "threads")
MAX_FILE_BYTES = 16 * 1024 * 1024
_OFFLINE_RESPONSE = (
    "This is an offline trial of the ordinary projectless conversation and factual memory retrieval. "
    "The simulated adapter does not infer a personalized answer or grade the question."
)


@dataclass(frozen=True)
class Query:
    user_id: str
    query_id: str
    task: str
    timestamp: int
    text: str


@dataclass(frozen=True)
class Fact:
    app: str
    timestamp: int
    text: str


def read_json(file: Path):
    with file.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"PersonaMem-v3 file exceeds the declared bound: {file.name}")
    return json.loads(data)


def personas(root):
    return sorted(path for path in (root / "backend").iterdir()
                  if path.is_dir() and path.name.isdecimal() and (path / "test.json").is_file())


def questions(persona):
    for row in read_json(persona / "test.json"):
        text = row.get("user_query")
        when = row.get("ts")
        if isinstance(text, str) and text.strip() and type(when) is int and when > 0:
            if len(text) > 8000:
                raise ValueError(f"user query exceeds the daily API field bound: {row['query_id']}")
            yield Query(persona.name, row["query_id"], row["task_type"], when, text)


def history(persona: Path, before: int):
    """Use observed interactions, never persona profiles or inferred target preferences."""
    facts = []
    for app in CHAT_APPS + SOCIAL_APPS:
        for event in read_json(persona / (app + ".json")):
            when = event.get("source_timestamp")
            if type(when) is not int or not 0 < when < before or event.get("is_dm"):
                continue
            if app in CHAT_APPS:
                data = [item["content"] for item in event.get("conversation", [])
                        if item.get("role") == "user" and isinstance(item.get("content"), str)]
            else:
                fmt = event.get("interaction_format") or {}
                data = [fmt["user_message"]] if isinstance(fmt.get("user_message"), str) else []
            for text in data:
                if text.strip():
                    facts.append(Fact(app, when, text.strip()))
    return sorted(facts, key=lambda fact: fact.timestamp)


def _record(fact: Fact):
    stamp = datetime.fromtimestamp(fact.timestamp, tz=UTC).isoformat()
    return f"{fact.app} user activity at {stamp}\n{fact.text}"


def inspect(root):
    files = personas(root)
    counts = Counter()
    raw_cases = 0
    for persona in files:
        for row in read_json(persona / "test.json"):
            counts[row["task_type"]] += 1
            raw_cases += 1
    return {"persona_count": len(files), "official_cases": raw_cases,
            "case_counts": dict(sorted(counts.items())),
            "text_probe_types": sorted(TEXT_TASKS),
            "full_release_expected": {"personas": 100, "queries": 15791}}


def offline_model():
    def search(ctx):
        # A wire-observable normal read of actor-private facts. The adapter
        # receives the model context only, with no reference response or rubric.
        return tool_step(("dialogue.search_facts", {"query": ctx.goal[:160]}))

    return ScriptedModelAdapter([search, result_step(_OFFLINE_RESPONSE)])


async def product_case(query: Query, history_rows, model):
    with TemporaryDirectory(prefix="dara-personamem3-") as temporary:
        root = Path(temporary).resolve()
        # Each cut has a fresh synthetic account/repository. No later user or
        # time cut shares the state of this one. History is recorded before the
        # question under ordinary account memory ownership.
        clock = lambda: datetime.fromtimestamp(query.timestamp, UTC)
        async with product_session(root, model, clock=clock) as (system, api, routes):
            posted = 0
            truncated = False
            for fact in history_rows:
                if not fact.timestamp < query.timestamp:
                    raise ValueError("future/equal-time history passed the benchmark boundary")
                raw = _record(fact)
                for start in range(0, len(raw), 4000):
                    part = raw[start:start + 4000]
                    await post_fact(api, part, summary=" ".join(part.split())[:270])
                    posted += 1
                truncated = truncated or len(raw) > 4000
            cid = await new_conversation(api, "PersonaMem-v3")
            receipt = await product_turn(system, api, cid, query.text, "personamem-v3-query")
            reply = receipt["reply"]
            return {"query_id": query.query_id, "user_id": query.user_id, "task": query.task,
                    "ts": query.timestamp, "mode": "dara_product_fact_memory_offline",
                    "status": "ok" if receipt["verified"] else "product_failed",
                    "agent_response": reply.get("text") or "", "history_count": len(history_rows),
                    "history_max_timestamp": max((item.timestamp for item in history_rows), default=None),
                    "product_history_records": posted, "history_split_into_records": truncated,
                    "product_routes": list(routes), "product": receipt}


def _blocked():
    return {
        "status": "blocked",
        "blocked": [
            "Dara does not provide the official cross-platform action and recommendation slate interface.",
            "The full official task dispatch and independent LLM judges are not connected.",
            "The local adapter loads observed user activities as daily Dara fact records. "
            "It does not reproduce every profile, calendar, snapshot or assistant-history surface of the official modes.",
        ],
    }


def export_replay(out, rows):
    """Produce the exact saved-results input of upstream --replay_from."""
    for user in sorted({row["user_id"] for row in rows}):
        if not user.isdecimal():
            raise ValueError("invalid PersonaMem-v3 user ID")
        dest = out / "upstream-replay" / user
        dest.mkdir(parents=True, exist_ok=True)
        with (dest / "results.csv").open("x", encoding="utf-8", newline="") as stream:
            fields = ("query_id", "user_id", "task_type", "agent_response", "status")
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows({"query_id": row["query_id"], "user_id": user,
                              "task_type": row["task"], "agent_response": row["agent_response"],
                              "status": row["status"]}
                             for row in rows if row["user_id"] == user and row["status"] == "ok")


async def run_persona(root, out, action, limit):
    summary = {"dataset": "personamem-v3", "data_revision": REVISION, "code_revision": CODE,
               "action": action, "formal_score": None}
    if action == "formal":
        return summary | _blocked()
    if action == "inspect":
        return summary | {"status": "inspected"} | inspect(root)
    if action != "smoke":
        raise ValueError(f"unsupported PersonaMem-v3 action: {action}")
    rows = []
    for persona in personas(root):
        cases = [query for query in questions(persona) if query.task in TEXT_TASKS]
        # Use a distinct task for each early case before traversing the
        # remainder. Selection only uses official question metadata.
        sample = [next((query for query in cases if query.task == kind), None) for kind in TEXT_TASKS]
        leads = [query for query in sample if query is not None]
        for query in leads + [query for query in cases if query not in leads]:
            rows.append(await product_case(query, history(persona, query.timestamp), offline_model()))
            if len(rows) == limit:
                break
        if len(rows) == limit:
            break
    if not rows:
        raise ValueError("no supported PersonaMem-v3 text questions were available")
    (out / "product-responses.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    export_replay(out, rows)
    return summary | {"status": "smoke_only", "cases": len(rows),
                      "verified": sum(row["product"]["verified"] for row in rows),
                      "output": "product-responses.json", "official_replay_input": "upstream-replay"}
