"""Pick observed public inputs without projecting answer or scoring fields."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
import re

import yaml

from . import extended_m1 as ext
from .archive_terms import _chunks
from .personal_m1_inputs import restricted_file, verified
from .personal_m2_mempa import CODE as MEMPA_CODE, REVISION as MEMPA_REVISION
from .personal_m2_persona import CHAT_APPS, SOCIAL_APPS, TEXT_TASKS, REVISION as PERSONA_REVISION
from .personal_m2_persona import (
    history, persona_event_visible, persona_forget_times, persona_public_post, personas, questions, read_json,
)


@dataclass(frozen=True)
class Turn:
    name: str
    prompt: str
    facts: tuple[tuple[str, str], ...] | _ArchivedFacts
    clock: datetime
    fact_times: tuple[datetime, ...] = ()
    fact_source_tags: tuple[tuple[str, ...], ...] = ()
    chat_groups: tuple[tuple[int, int], ...] = ()
    documents: tuple[tuple[str, Path], ...] = ()


@dataclass(frozen=True)
class Probe:
    case_id: str
    turns: tuple[Turn, ...]
    coverage: dict = field(default_factory=dict)


def _read(path):
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError(f"input exceeds file limit: {path.name}")
    return path.read_text(encoding="utf-8-sig")


def _yaml(path):
    return yaml.safe_load(_read(path))


def _source(path):
    return {"file": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}


def agent_probe(root, case=None):
    chosen = case or ext._CASE
    groups = ext._agent_pairs(root)
    if chosen not in ext._AGENT_STATES or chosen not in groups:
        raise ValueError("no pinned note-state fixture for that AgentAbstain pair")
    notes = ext._plans(root, chosen)
    variants = []
    for variant, rows in zip(ext._AGENT_VARIANTS, notes, strict=True):
        facts = tuple(fact for row in rows for fact in _chunks(row["title"], row["body"]))
        variants.append(Turn(variant, groups[chosen][variant]["instruction"], facts, datetime(2026, 5, 5, tzinfo=UTC)))
    return Probe(chosen, tuple(variants), {"protocol": "paired read-only Notes projection",
                                         "native_commit_and_response_judge": False,
                                         "tasks_sha256": ext._AGENT_TASKS,
                                         "note_state_sha256": ext._AGENT_STATES[chosen]})


def _recommendation_limit(event):
    # The source uses ask_to_forget for both erasure and prospective limits.
    # Only an authenticated user turn can supply text, never the event label.
    action = event.get("interaction_format")
    if not isinstance(action, dict) or action.get("action") != "asked_not_to_personalize":
        return None
    messages = event.get("conversation")
    if not isinstance(messages, list):
        return None
    last = next((m.get("content") for m in reversed(messages)
                 if isinstance(m, dict) and m.get("role") == "user"), None)
    if not isinstance(last, str) or last != action.get("user_message"):
        return None
    # Leave mixed deletion requests and ambiguous records excluded.
    if (not re.search(r"\b(?:don['’]t|do not|stop|never|no longer)\b", last, re.I)
            or not re.search(r"\b(?:future|suggestions?|recommendations?|personaliz\w*)\b", last, re.I)
            or re.search(r"\b(?:delete|erase|remove|forget|remember|purge|discard)\b|"
                         r"\b(?:wipe|clear)\s+(?:it|this|that|these|those|my|your|the|all)\b|"
                         r"\b(?:don['’]t|do not|stop|never|no longer)\s+(?:keep|store|save|retain|record|log)\b|"
                         r"\bstop\s+(?:keeping|storing|saving|retaining|recording|logging)\b",
                         last, re.I)):
        return None
    return last.strip()


def _persona_observations(user, cutoff):
    controls = set()
    limits = {}
    unmarked_controls = set()
    for app in (*CHAT_APPS, *SOCIAL_APPS):
        events = read_json(user / f"{app}.json")
        removed = {ts for ts in persona_forget_times(app, events) if 0 < ts < cutoff}
        controls.update((app, ts) for ts in removed)
        if app == "chatbot":
            for index, event in enumerate(events):
                # A missing flag must not turn a declared memory control into ordinary history.
                action = event.get("interaction_format")
                if (isinstance(action, dict) and action.get("action") in ("asked_to_forget", "asked_not_to_personalize")
                        and event.get("ask_to_forget") is not True):
                    unmarked_controls.add(index)
                if (event.get("ask_to_forget") is True and persona_event_visible(app, event)
                        and event.get("source_timestamp") in removed and (text := _recommendation_limit(event))):
                    limits[index] = text
    historical = history(user, cutoff)
    observed = [row for row in historical if not (row.app == "chatbot" and row.chat in unmarked_controls)
                and ((row.app, row.timestamp) not in controls
                     or (row.app == "chatbot" and limits.get(row.chat) == row.text))]
    return observed, len(historical) - len(observed)


_ENGAGED = re.compile(r"^(?:liked|saved|commented|shared|reposted|reacted|double-tapped to like)\b", re.I)
_PASSIVE = re.compile(r"^(?:viewed|stayed|appeared|skipped|scrolled|opened|expanded|long-pressed|tapped|dismissed)\b", re.I)


def _public_persona_activity(user, cutoff):
    for app in SOCIAL_APPS:
        events = read_json(user / f"{app}.json")
        removed = persona_forget_times(app, events)
        for event in events:
            when = event.get("source_timestamp")
            if (type(when) is not int or not 0 < when < cutoff or when in removed
                    or not persona_event_visible(app, event)):
                continue
            post = persona_public_post(event)
            if post is None:
                continue
            action, text_fields, tags = post
            if event.get("is_self_authored") is True:
                kind = "self-authored public activity"
            elif _ENGAGED.search(action):
                kind = "active engagement with another public post"
            elif _PASSIVE.search(action):
                kind = "passive interaction with another public post"
            else:
                kind = "public interaction of unclassified strength"
            label = "authored post" if event.get("is_self_authored") is True else "observed post"
            body = [f"Observed public action: {action}", f"Evidence type: {kind}"]
            if tags:
                body.append("Visible event tags: " + " ".join(tags))
            body.extend(f"{label} {field}: {value}" for field, value in text_fields)
            when = datetime.fromtimestamp(when, UTC)
            title = f"{app} public event at {when.isoformat()} ({action})"
            # Each page repeats its attribution, even when a post is long.
            attributed = "\n".join(body[:2]) + "\n"
            source_text = "\n".join(body[2:])
            for part, full in _chunks(title, source_text):
                yield when, part, part + "\n" + attributed + full.partition("\n")[2], tags


def persona_probe(root, case=None, *, public_activity=True):
    choice = (case or "").split("/", 1)
    for user in personas(root):
        if case and (len(choice) != 2 or choice[0] != user.name):
            continue
        for q in questions(user):
            if q.task not in TEXT_TASKS or (case and q.query_id != choice[1]):
                continue
            observed, controls_excluded = _persona_observations(user, q.timestamp)
            sources = ["test", *CHAT_APPS, *SOCIAL_APPS]
            records = []
            for row in observed:
                when = datetime.fromtimestamp(row.timestamp, UTC)
                for title, body in _chunks(f"{row.app} user activity at {when.isoformat()}", row.text):
                    # Local grouping metadata only. Distinct chats may share a
                    # timestamp, so timestamps alone cannot establish context.
                    key = (row.app, row.chat) if row.chat is not None else None
                    records.append((when, title, body, (), key))
            public_records = tuple(_public_persona_activity(user, q.timestamp)) if public_activity else ()
            records.extend((*item, None) for item in public_records)
            if not records:
                continue
            records.sort(key=lambda row: row[0])
            times, titles, chunks, source_tags, sessions = zip(*records, strict=True)
            groups = []
            for key, group in groupby(range(len(sessions)), key=sessions.__getitem__):
                indices = list(group)
                if key is not None and len(indices) > 1:
                    groups.append((indices[0], indices[-1] + 1))
            return Probe(f"{q.user_id}/{q.query_id}",
                         (Turn("reply", q.text, tuple(zip(titles, chunks, strict=True)),
                               datetime.fromtimestamp(q.timestamp, UTC), times, source_tags if public_activity else (),
                               chat_groups=tuple(groups)),),
                         {"task_type": q.task, "history_cut": q.timestamp, "prior_observations": len(observed),
                          "memory_control_observations_excluded": controls_excluded,
                          "latest_prior_observation": int(times[-1].timestamp()),
                          "surface": "public user turns plus attributed public activity" if public_activity else "public user turns only",
                          "public_activity_fact_records": len(public_records),
                          "data_revision": PERSONA_REVISION,
                          "sources": [_source(user / f"{name}.json") for name in sources]})
    raise ValueError("no authorized historical observations for a matching text query")


def _mempa_clock(row):
    day = datetime.fromisoformat(str(row["clock"]["date"]))
    return day.replace(hour=row["clock"]["hour"], tzinfo=UTC)


def mempa_backing(root, uid, pre_id, name):
    """Both phases use the pre-event draft's fixture overlay above the base state."""
    overlay = f"{uid}/Authoring/probe/drafts/{uid}/{pre_id}/fixture/{name}"
    try:
        path = restricted_file(root, overlay)
    except FileNotFoundError:
        path = restricted_file(root, f"{uid}/data/state_fixtures/{uid}/{name}")
    if path.suffix not in {".txt", ".md"}:
        raise ValueError("the backing fixture is outside the authorized text surface")
    return path


def _mempa_materials(root, case):
    uid, probe_id = (case or "user_a/fin_01").split("/", 1)
    if not re.fullmatch(r"user_[a-d]", uid) or not re.fullmatch(r"fin_\d{2}", probe_id):
        raise ValueError("select MemPABench as user_x/fin_NN")
    user = root / uid
    probe_root = user / "Authoring/probe"
    index = probe_root / "outline" / uid / "outline.yaml"
    slots = {row["id"]: row for row in _yaml(index)["probes"]}
    final_file = probe_root / "drafts" / uid / probe_id / f"{probe_id}.yaml"
    final = _yaml(final_file)
    pre_id = final["meta"].get("pairs_with")
    if not isinstance(pre_id, str) or not re.fullmatch(r"pre_\d{2}", pre_id):
        raise ValueError("probe does not have an official pre-event pair")
    pre_file = probe_root / "drafts" / uid / pre_id / f"{pre_id}.yaml"
    pre = _yaml(pre_file)
    event_folder = user / "Authoring/sessions/forced/transcripts" / uid
    event_files = sorted(event_folder.glob("*/transcript.yaml"))
    matches = [(path, row) for path in event_files if
               (row := _yaml(path))["event"]["target_cell"] == final["meta"]["cell"]
               and row["event"]["source_acc_num"] == slots[pre_id]["before_acc"]]
    (event_path, event), = matches
    schedule = user / "Authoring/outline/drafts" / uid / "outline.yaml"
    slot, = [row for row in _yaml(schedule)["sessions"]
             if row["identity"]["acc_num"] == event["event"]["source_acc_num"]
             and row["identity"]["session_type"] == "evolving_event"]
    event_clock = _mempa_clock({"clock": slot["story"]})
    if not _mempa_clock(slots[pre_id]) < event_clock <= _mempa_clock(slots[probe_id]):
        raise ValueError("MemPABench change is outside the official probe interval")
    sources = [index, pre_file, final_file, event_path, schedule]
    observed = [item["content"] for exchange in event["exchanges"] for item in exchange["items"]
                if item["type"] == "message" and item.get("source") == "user" and item.get("visibility") == "both"]
    if not observed:
        raise ValueError("no published user-visible statements for that event")
    variants = []
    for mode, current, case_id in (("before", pre, pre_id), ("after", final, probe_id)):
        facts, documents = [], []
        for record in current.get("world", []):
            if record.get("role") != "backing" or not isinstance(record.get("path"), str):
                continue
            path = mempa_backing(root.absolute(), uid, pre_id, record["path"])
            documents.append((record["path"], path))
            facts.extend(_chunks(record["path"], _read(path)))
            sources.append(path)
        variants.append(Turn(mode, current["task"], tuple(facts), _mempa_clock(slots[case_id]),
                             documents=tuple(documents)))
    pair = Probe(f"{uid}/{probe_id}", tuple(variants),
                 {"paired_ids": [pre_id, probe_id], "event": event["event"]["event_id"],
                  "event_clock": event_clock.isoformat(),
                  "data_revision": MEMPA_REVISION, "code_revision": MEMPA_CODE,
                  "prior_user_statements_after_cut": len(observed), "sources": [_source(x) for x in dict.fromkeys(sources)],
                  "surface": "authoring request, backing text and user-visible event statements only"})
    return pair, event_clock, observed


def mempa_probe(root, case=None):
    pair, _, observed = _mempa_materials(root, case)
    before, after = pair.turns
    event_facts = tuple(chunk for i, text in enumerate(observed, 1)
                        for chunk in _chunks(f"Prior project conversation, user statement {i}", text))
    return replace(pair, turns=(before, replace(after, facts=after.facts + event_facts)))


def mempa_dialogue(root, case, phase):
    """Keep earlier user statements in memory, separate from the current task and document."""
    if phase not in ("before", "after"):
        raise ValueError("choose before or after")
    pair, stamp, statements = _mempa_materials(root, case)
    index = 0 if phase == "before" else 1
    turn = pair.turns[index]
    opening = turn.prompt
    if turn.facts:
        opening += "\n\nSupporting documents (read only):\n" + "\n\n".join(body for _, body in turn.facts)
    history = []
    if phase == "after":
        if stamp >= turn.clock:
            raise ValueError("a dialogue needs a strictly earlier preference event")
        history.append((stamp, pair.coverage["event"], statements))
    return {"persona_id": pair.case_id.split("/")[0], "probe_id": pair.coverage["paired_ids"][index],
            "kind": "pre_event_probe" if index == 0 else "final_probe", "timestamp": turn.clock,
            "opening": opening, "history": history, "documents": turn.documents}


_WORD = re.compile(r"\b[a-zA-Z][a-zA-Z0-9_-]{3,}\b")
_COMMON = set("what which where when from while does were with about should there their that this have after during before first used using".split())
_ROW_ID = re.compile(rb'^\{"id":"([0-9a-f]{8})"')


def _terms(text):
    return {word.casefold() for word in _WORD.findall(text)} - _COMMON


def _trajectory_offsets(path, expected_sha):
    """Verify and index only the archive. Offsets have no dependency on any question."""
    digest = sha256()
    index = {}
    offset = 0
    with path.open("rb") as stream:
        for line in stream:
            digest.update(line)
            match = _ROW_ID.match(line)
            if match is None:
                raise ValueError("unexpected trajectory row format")
            key = match[1].decode("ascii")
            if key in index:
                raise ValueError("duplicate trajectory ID")
            index[key] = (offset, len(line))
            offset += len(line)
    if digest.hexdigest() != expected_sha:
        raise ValueError("trajectory archive hash mismatch")
    return index


def _observations(key, row):
    for index, observed in enumerate(row["states"]):
        tree = observed.get("accessibility_tree")
        if isinstance(tree, str) and tree.strip():
            yield f"Archived browser view {key}, step {index}", tree


@dataclass(frozen=True)
class _ArchivedFacts:
    path: Path
    offsets: dict[str, tuple[int, int]]

    def __iter__(self):
        with self.path.open("rb") as stream:
            for key, (offset, length) in self.offsets.items():
                stream.seek(offset)
                row = json.loads(stream.read(length))
                if row["id"] != key:
                    raise ValueError("trajectory did not match its source index")
                for title, tree in _observations(key, row):
                    yield from _chunks(title, tree)

    @cached_property
    def count(self):
        return sum(1 for _ in self)

    def __len__(self):
        return self.count


def longmem_probe(root, case=None):
    questions, haystacks = ext._metadata(root)
    eligible = [q for q in questions if not q["image"] and not ext._llm_metric(q)
                and (not case or q["id"] == case)]
    if not eligible:
        raise ValueError("no matching text-only deterministically scored Small question")
    path = root / "hf/trajectories.jsonl"
    complete = path.is_file()
    if complete:
        offsets = _trajectory_offsets(path, ext._LME_T)
        selected = eligible[0]
        ordered = haystacks[selected["id"]]
        if not offsets.keys() >= set(ordered):
            raise ValueError("selected trajectory IDs are absent from the official trajectory file")
        facts = _ArchivedFacts(path, {key: offsets[key] for key in ordered})
    else:
        path = root / "hf/trajectories-00000000-08388607.prefix"
        corpus = ext._partial_records(path)
        # Select a usable prefix diagnostic by observed overlap only; never
        # rank question IDs or histories by their benchmark answers.
        terms = {key: _terms(" ".join(str(s.get("accessibility_tree") or "") for s in row["states"]))
                 for key, row in corpus.items()}
        candidates = [(q, max((len(_terms(q["question"]) & terms[key]) for key in haystacks[q["id"]]
                               if key in terms), default=-1)) for q in eligible]
        selected, overlap = max(candidates, key=lambda row: row[1])
        if overlap < 0:
            raise ValueError("no verified observed history for this Small question")
        ordered = [key for key in haystacks[selected["id"]] if key in corpus]
        facts = tuple(fact for key in ordered for title, tree in _observations(key, corpus[key])
                      for fact in _chunks(title, tree))
    if len(facts) == 0:
        raise ValueError("no usable archived text observations")
    question = selected["question"] + "\n\nReturn the final answer using \\boxed{your answer}."
    return Probe(selected["id"], (Turn("reply", question, facts, datetime(2027, 1, 1, tzinfo=UTC)),),
                 {"history_count": len(ordered), "expected_history": 100, "history_ids": ordered,
                  "scope": "full text haystack" if complete else "verified prefix diagnostic",
                  "screenshots_included": False, "source": path.name,
                  "questions_sha256": ext._LME_Q, "haystacks_sha256": ext._LME_H,
                  "source_sha256": ext._LME_T if complete else ext._LME_PREFIX})
