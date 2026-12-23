"""Chronological replay checkpoints for public MemPABench user messages.

Public user messages are restored into a fresh product. Optional document
updates affect only staged files. Probe replies and private criteria stay out.
"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .personal_m1_inputs import restricted_file
from .personal_probes_inputs import MEMPA_REVISION, _mempa_clock, _yaml


@dataclass(frozen=True)
class Session:
    number: int
    name: str
    time: datetime
    messages: tuple[str, ...] = ()
    documents: tuple[str, ...] = ()


def timeline(root, user):
    if not re.fullmatch(r"user_[a-d]", user):
        raise ValueError("invalid persona")
    schedule = _yaml(restricted_file(root, f"{user}/Authoring/outline/drafts/{user}/outline.yaml"))
    forced = {}
    folder = root / user / "Authoring/sessions/forced/transcripts" / user
    for transcript in sorted(folder.glob("evolv_*/transcript.yaml")):
        name = transcript.parent.name
        if not re.fullmatch(r"evolv_\d{2}", name):
            raise ValueError("invalid event name")
        path = f"{user}/Authoring/sessions/forced/transcripts/{user}/{name}/transcript.yaml"
        data = _yaml(restricted_file(root, path))
        event = data["event"]
        messages = tuple(item["content"] for exchange in data["exchanges"] for item in exchange["items"]
                         if item["type"] == "message" and item.get("source") == "user"
                         and item.get("visibility") == "both")
        if event["event_id"] != name or not messages or event["source_acc_num"] in forced:
            raise ValueError("missing or duplicate public event")
        forced[event["source_acc_num"]] = name, messages
    if len(forced) != 5:
        raise ValueError("expected five preference events")
    sessions = []
    for row in schedule["sessions"]:
        num = row["identity"]["acc_num"]
        stamp = _mempa_clock({"clock": row["story"]})
        if (type(num) is not int or not 1 <= num <= 108
                or sessions and (sessions[-1].number >= num or sessions[-1].time > stamp)):
            raise ValueError("invalid session order")
        if row["identity"]["session_type"] == "evolving_event":
            name, messages = forced.pop(num)
            sessions.append(Session(num, name, stamp, messages))
        else:
            sessions.append(Session(num, f"acc_{num:03}", stamp, documents=tuple(row["story"].get("documents") or ())))
    if forced or len(sessions) != 99:
        raise ValueError("incomplete persona timeline")
    return sessions


def _validate(messages):
    if (not isinstance(messages, (tuple, list)) or not 1 <= len(messages) <= 64
            or any(not isinstance(m, str) or not 0 < len(m.strip()) <= 8000 for m in messages)):
        raise ValueError("invalid public user statements")


class Journal:
    """Append one completed session atomically. Restore a contiguous prefix by replay."""

    def __init__(self, path, user, mode):
        if not re.fullmatch(r"user_[a-d]", user) or mode not in {"events", "sessions"}:
            raise ValueError("invalid checkpoint scope")
        self.path = Path(path)
        self.user, self.mode = user, mode
        self.head = None
        self.last_number = 0
        self.history = []
        self.documents = {}

    def step(self, session, messages=None, *, updates=None):
        if session.number <= self.last_number or self.history and session.time < self.history[-1][0]:
            raise ValueError("out of order checkpoint")
        if self.mode == "events" and not session.messages:
            raise ValueError("ordinary session in event journal")
        path = self.path / f"{session.number:03}.json"
        identity = {"schema": "mempa-public-history-v1", "persona_id": self.user, "mode": self.mode,
                    "revision": MEMPA_REVISION, "previous": self.head, "session": session.name,
                    "number": session.number, "time": session.time.isoformat()}
        restoring = messages is None
        if restoring:
            current = restricted_file(self.path, path.name)
            if current.stat().st_size > 2_500_000:
                raise ValueError("oversized checkpoint")
            payload = json.loads(current.read_bytes())
            messages = payload.pop("messages")
            signature = payload.pop("sha256")
            updates = payload.pop("updates", {})
            if payload != identity:
                raise ValueError("checkpoint belongs to a different branch")
        _validate(messages)
        if updates:
            if (not isinstance(updates, dict) or not updates.keys() <= set(session.documents)
                    or any(not isinstance(text, str) or len(text.encode()) > 32_000 for text in updates.values())):
                raise ValueError("unexpected document in checkpoint")
            identity["updates"] = updates
        if session.messages and tuple(messages) != session.messages:
            raise ValueError("event differs from the public transcript")
        body = json.dumps({**identity, "messages": messages}, ensure_ascii=False, sort_keys=True).encode()
        digest = sha256(body).hexdigest()
        if restoring:
            if digest != signature:
                raise ValueError("checkpoint mismatch")
        else:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.path, delete=False) as tmp:
                tmp.write(json.dumps({**identity, "messages": messages, "sha256": digest}, ensure_ascii=False).encode())
            try:
                path.hardlink_to(tmp.name)
            finally:
                Path(tmp.name).unlink()
        self.documents.update(updates or {})
        self.head, self.last_number = digest, session.number
        self.history.append((session.time, session.name, tuple(messages)))

    def restore(self, sessions, cut):
        for session in sessions:
            if session.time >= cut:
                break
            if self.mode == "events" and not session.messages:
                continue
            self.step(session)
        return list(self.history)


def branch(root, probe, path, mode, *, without_memory=False, audit_history=None):
    user = probe["persona_id"]
    sessions = timeline(root, user)
    journal = Journal(path, user, mode)
    history = journal.restore(sessions, probe["timestamp"])
    # The observer needs the same reference sample even when the product receives no facts.
    if audit_history is not None:
        audit_history[:] = history
    return {**probe, "history": [] if without_memory else history,
            "prior_events": [name for _, name, _ in history if name.startswith("evolv_")],
            "document_overlay": {name: journal.documents[name] for name, file in probe.get("documents", ())
                                 if name in journal.documents and "fixture" not in file.parts},
            "checkpoint": {"mode": mode, "head": journal.head, "sessions": len(history),
                           "without_memory": without_memory}}


async def accumulate(args):
    from .mempa_pilot import _conversation
    from .personal_m2_mempa_roles import CallBudget
    from .product import FORMAL_MODEL

    data = args.data.resolve(strict=True)
    root = args.out.resolve()
    if root.is_relative_to(data):
        raise ValueError("store the journal outside the corpus")
    journal = Journal(root, args.user, args.mode)
    for item in timeline(data, args.user):
        if item.number > args.through:
            break
        if not item.messages and args.mode == "events":
            continue
        if (root / f"{item.number:03}.json").exists():
            journal.step(item)
            continue
        if item.messages:
            journal.step(item, item.messages)
            continue
        if not args.allow_same_backbone or not args.source:
            raise ValueError("live accumulation needs a pinned source and same-backbone opt-in")
        documents = [(name, restricted_file(data, f"{args.user}/data/state_fixtures/{args.user}/{name}"))
                     for name in item.documents]
        probe = {"persona_id": args.user, "probe_id": item.name, "kind": "accumulation",
                 "timestamp": item.time, "opening": "Await the native simulated user.",
                 "history": list(journal.history), "documents": documents, "document_updates": args.document_updates,
                 "document_overlay": {name: journal.documents[name] for name, _ in documents
                                      if name in journal.documents},
                 "checkpoint": {"mode": journal.mode, "head": journal.head, "sessions": len(journal.history)},
                 "prior_events": [name for _, name, _ in journal.history if name.startswith("evolv_")]}
        budget = CallBudget(args.solver_calls + args.simulator_calls, args.solver_calls,
                            args.simulator_calls, 0, diagnostic=True, accumulation=True,
                            extended_session=getattr(args, "extended_session", False))
        out = root / "attempts" / (item.name + "-" + uuid4().hex)
        out.mkdir(parents=True)
        report = await _conversation(args, probe, data, out, budget, FORMAL_MODEL, True)
        if report["status"] != "accumulated":
            raise RuntimeError(f"session {item.name} was not committed: {report['reason']}")
        raw = (out / report["submission"]).read_bytes()
        if sha256(raw).hexdigest() != report["submission_sha256"]:
            raise ValueError("accumulation transcript changed")
        transcript = json.loads(raw)
        if (transcript["schema"] != "mempabench-accumulation-v1" or transcript["probe_id"] != item.name
                or transcript["persona_id"] != args.user or transcript["checkpoint"] != probe["checkpoint"]):
            raise ValueError("unexpected accumulation branch")
        journal.step(item, [row["text"] for row in transcript["transcript"] if row["role"] == "user"],
                     updates=transcript.get("updated_documents"))
    return {"persona": args.user, "mode": args.mode, "sessions": len(journal.history), "head": journal.head}


def main():
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--mode", choices=("events", "sessions"), required=True)
    parser.add_argument("--through", type=int, default=108, choices=range(1, 109))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--solver-calls", type=int, default=10, choices=range(2, 25))
    parser.add_argument("--simulator-calls", type=int, default=6, choices=range(2, 25))
    parser.add_argument("--allow-same-backbone", action="store_true")
    parser.add_argument("--extended-session", action="store_true",
                        help="allow up to 48 requests per ordinary session (24 per role), without judging")
    parser.add_argument("--document-updates", action="store_true",
                        help="allow verified updates to staged text documents in simulated ordinary sessions")
    print(json.dumps(asyncio.run(accumulate(parser.parse_args()))))


if __name__ == "__main__":
    main()
