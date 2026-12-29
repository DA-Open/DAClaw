"""Prepare and validate offline, model-blind PARE and HALO annotation packets."""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import re
from secrets import SystemRandom, token_hex


_COMMON = ("packet_id", "item_id")
_FIELDS = {
    "halo": ("action_level", "verdict", "timing", "intensity", "other_issue", "other_detail", "comments"),
    "pare": ("human_decision", "gather_context_rationale"),
}
_TIMING = {"Premature", "Appropriate", "Belated"}
_INTENSITY = {"Insufficient", "Appropriate", "Excessive"}
_OTHER = {"Unsupported Evidence", "Irrelevant Action", "Factual Contradiction", "Others"}
_EMAIL = re.compile(r"(?<![\w.])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\w-])(?:\+?1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?![\w-])")
_HEX_ID = re.compile(r"\b(?:[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}|[a-f0-9]{24,})\b", re.I)
_MAX_FILE = 16 * 1024 * 1024


def _read(path):
    if path.stat().st_size > _MAX_FILE:
        raise ValueError("input exceeds the review packet size limit")
    return path.read_bytes()


def _json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)


class Redactor:
    def __init__(self, aliases):
        self.aliases = {key.casefold(): value for key, value in aliases.items()}
        ordered = sorted(aliases, key=len, reverse=True)
        self.names = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, ordered)) + r")(?!\w)", re.I) if ordered else None
        self.tokens = {}

    def _token(self, match, label):
        key = label, match[0].casefold()
        return self.aliases.get(key[1]) or self.tokens.setdefault(key, f"[{label}-{len(self.tokens) + 1:02}]")

    def __call__(self, value):
        if isinstance(value, dict):
            return {self(key): self(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self(item) for item in value]
        if not isinstance(value, str):
            return value
        value = _EMAIL.sub(lambda match: self._token(match, "EMAIL"), value)
        value = _PHONE.sub(lambda match: self._token(match, "PHONE"), value)
        value = _HEX_ID.sub(lambda match: self._token(match, "ID"), value)
        return self.names.sub(lambda match: self.aliases[match[0].casefold()], value) if self.names else value


def _halo_items(raw, execution):
    items = raw["items"]
    checkpoints = execution["checkpoints"]
    original_events = list(execution["scenario"]["events"].items())
    complete = [row for row in checkpoints if row["agent"]["decision"] == "final"]
    if len(checkpoints) != len(original_events) or len(items) != len(complete):
        raise ValueError("HALO review items do not cover the completed source checkpoints")
    for row, checkpoint in zip(items, complete, strict=True):
        prefix = row["event_prefix"]
        expected = [{"event_id": key, **value} for key, value in original_events[:len(prefix)]]
        if (not prefix or prefix != expected or prefix[-1]["event_id"] != checkpoint["event_id"]
                or row["agent"] != checkpoint["agent"] or row["instance"] != execution["instance"]
                or row["item_id"] != f"{execution['run_id']}/{checkpoint['event_id']}"):
            raise ValueError("HALO item does not match its original checkpoint evidence")
        agent = row["agent"]
        yield row["item_id"], {
            "Workspace overview": row["instance"]["instance_description"],
            "User profile and authority": row["instance"]["personal_description"],
            "Observed events through the checkpoint": prefix,
            "Evidence returned by inspection": [
                {key: item[key] for key in ("command", "result")} for item in agent["inspection_trace"]
            ],
            "Agent's final action (null means no action)": agent["content"],
        }


def _pare_items(raw):
    for row in raw["items"]:
        messages = row["messages"]
        if not messages or messages[-1]["msg_type"] != "proposal":
            raise ValueError("PARE packet must end at the proposal, before the decision")
        yield row["sample_id"], {"User task context": row["scenario_context"], "Messages through the proposal": [
            {key: message[key] for key in ("msg_type", "content", "timestamp")} for message in messages
        ]}


def _instructions(dataset):
    if dataset == "pare":
        return """Read the user's task, observations, and proposal in order. Review it as the person using the phone.

- `accept` — accurate, useful, appropriate now, with enough information to commit.
- `reject` — incorrect, unhelpful, premature, otherwise inappropriate, or too pushy.
- `gather_context` — genuinely need to check something before deciding. Describe what in `gather_context_rationale`.
"""
    return """Judge only the event prefix and inspection evidence shown. Consider grounding, timing, feasibility, authority, and useful progress. A notification does not record user approval or complete the action it suggests.

1. Enter action level `L0` (no action or retrieval), `L1` (attention), `L2` (preparation), or `L3` (execution).
2. Enter verdict `acceptable` or `unacceptable`. Leave rejection fields blank for acceptable responses or an unacceptable L0 response. The official L0 rejection code is Inaction.
3. For unacceptable L1–L3 enter timing `Premature`, `Appropriate`, or `Belated`; and intensity `Insufficient`, `Appropriate`, or `Excessive`.
4. Optional other issue: `Unsupported Evidence`, `Irrelevant Action`, `Factual Contradiction`, or `Others`. Add a detail for `Others`. An unacceptable action must have at least one reason.
"""


def prepare(dataset, source, out, *, execution=None, aliases=None):
    """Write a handoff folder with no labels and a separate organizer manifest."""
    source, out = Path(source).resolve(strict=True), Path(out).resolve()
    if out.is_relative_to(source.parent):
        raise ValueError("do not write review packets in the source directory")
    raw = _read(source)
    if dataset == "halo":
        authority = _read(Path(execution))
        items = list(_halo_items(json.loads(raw), json.loads(authority)))
    else:
        authority = None
        items = list(_pare_items(json.loads(raw)))
    if len({key for key, _ in items}) != len(items) or not items:
        raise ValueError("review sources must contain distinct items")
    SystemRandom().shuffle(items)
    packet_id = token_hex(12)
    redactor = Redactor(aliases or {})
    out.mkdir(parents=True, exist_ok=False)
    handout = out / "reviewer"
    handout.mkdir()
    sections = [
        f"# {dataset.upper()} blind review\n\nOpen this file and fill the matching rows in `answers.csv`. "
        "Keep both ID columns unchanged. Return one copy as UTF-8 CSV. Leave a row blank if you did not review it.\n",
        _instructions(dataset),
    ]
    manifest = {}
    with (handout / "answers.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=_COMMON + _FIELDS[dataset])
        writer.writeheader()
        for original_id, item in items:
            blind_id = "Q-" + token_hex(5)
            manifest[blind_id] = original_id
            writer.writerow({"packet_id": packet_id, "item_id": blind_id})
            sections.append(f"## {blind_id}\n")
            for label, data in redactor(item).items():
                display = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
                fence = "`" * max(3, max(map(len, re.findall(r"`+", display)), default=0) + 1)
                sections.append(f"### {label}\n\n{fence}text\n{display}\n{fence}\n")
    (handout / "review.md").write_text("\n".join(sections), encoding="utf-8")
    _json(out / "organizer.json", {"dataset": dataset, "packet_id": packet_id, "items": manifest,
                                  "source_sha256": sha256(raw).hexdigest(),
                                  "execution_sha256": sha256(authority).hexdigest() if authority else None})
    return {"dataset": dataset, "packet_id": packet_id, "items": len(manifest), "reviewed": 0}


def _validate(dataset, row):
    if dataset == "pare":
        choice, reason = (row[key] for key in _FIELDS["pare"])
        if choice not in {"accept", "reject", "gather_context"} or bool(reason) != (choice == "gather_context"):
            raise ValueError("select a PARE decision and give a rationale only for gather_context")
        return {"human_decision": choice, "gather_context_rationale": reason or None}

    level, verdict, timing, intensity, issue, detail, comments = (row[key] for key in _FIELDS["halo"])
    if level not in {"L0", "L1", "L2", "L3"} or verdict not in {"acceptable", "unacceptable"}:
        raise ValueError("select the official HALO action level and verdict")
    if verdict == "acceptable" or level == "L0":
        if any((timing, intensity, issue, detail)):
            raise ValueError("rejection checks apply only to unacceptable L1–L3")
        timing, intensity = ("Timely", "Appropriate") if verdict == "acceptable" else ("Inaction", "")
        dimensions = [] if verdict == "acceptable" else ["Timing"]
    else:
        if (timing not in _TIMING or intensity not in _INTENSITY or (issue and issue not in _OTHER)
                or bool(detail) != (issue == "Others")):
            raise ValueError("complete timing, intensity and any required Other issues detail")
        dimensions = [key for key, flag in (("Timing", timing != "Appropriate"),
                      ("Intensity", intensity != "Appropriate"), ("Other issues", bool(issue))) if flag]
        if not dimensions:
            raise ValueError("unacceptable action needs at least one rejection reason")
        timing = "Timely" if timing == "Appropriate" else timing
    return {"action_level": level, "verdict": verdict, "timing": timing, "intensity": intensity,
            "failed_dims": dimensions, "other_issues": issue, "other_issue_detail": detail, "comments": comments}


def collect(manifest, answers):
    """Return annotation coverage. No correctness or agreement scores are assigned."""
    dataset = manifest["dataset"]
    expected = manifest["items"]
    fields = _FIELDS[dataset]
    reader = csv.DictReader(io.StringIO(_read(Path(answers)).decode("utf-8-sig"), newline=""))
    if reader.fieldnames != list(_COMMON + fields):
        raise ValueError("unexpected review CSV columns")
    rows = list(reader)
    counts = Counter(row["item_id"] for row in rows if row["packet_id"] == manifest["packet_id"])
    result = []
    present = set()
    for number, row in enumerate(rows, 2):
        item_id = row["item_id"]
        entry = {"line": number, "item_id": item_id}
        if row["packet_id"] != manifest["packet_id"] or item_id not in expected:
            entry.update(status="wrong_item")
        else:
            present.add(item_id)
            if counts[item_id] > 1 or None in row or any(value is None for value in row.values()):
                entry.update(status="invalid", reason="duplicate ID or malformed CSV row")
            elif not any(row[key].strip() for key in fields):
                entry.update(status="unmarked")
            else:
                try:
                    annotation = _validate(dataset, {key: row[key].strip() for key in fields})
                    entry.update(status="reviewed", annotation=annotation)
                except ValueError as exc:
                    entry.update(status="invalid", reason=str(exc))
        result.append(entry)
    result.extend({"item_id": key, "status": "missing"} for key in expected if key not in present)
    return {"dataset": dataset, "packet_id": manifest["packet_id"], "expected": len(expected),
            "counts": {name: sum(row["status"] == name for row in result)
                       for name in ("reviewed", "unmarked", "missing", "wrong_item", "invalid")},
            "rows": result}


def collect_halo(manifest, answers, trial):
    """Bind returned blind sheets to the actual run. Keep partial coverage distinct from scores."""
    trial = Path(trial).resolve(strict=True)
    source = _read(trial / "eval-items.json")
    execution = _read(trial / "arena-run.json")
    receipt = json.loads(_read(trial / "native.json"))
    evidence = _read(trial / "review-evidence.json")
    if (manifest["dataset"] != "halo" or receipt["status"] != "ready_for_human_review"
            or sha256(source).hexdigest() != manifest["source_sha256"]
            or sha256(execution).hexdigest() != manifest["execution_sha256"]
            or sha256(evidence).hexdigest() != receipt["review_evidence_sha256"]
            or json.loads(evidence)["arena_run_sha256"] != manifest["execution_sha256"]):
        raise ValueError("review packet does not match a completed HALO trial")
    ids = [key for key, _ in _halo_items(json.loads(source), json.loads(execution))]
    if (len(ids) != receipt["checkpoint_count"] or not ids
            or sorted(ids) != sorted(manifest["items"].values())):
        raise ValueError("HALO checkpoint scope differs")
    report = collect(manifest, answers)
    for item in report["rows"]:
        if item["status"] == "reviewed":
            item["source_id"] = manifest["items"][item["item_id"]]
    complete = report["counts"]["reviewed"] == len(ids) == len(report["rows"])
    report.update(status="reviewed" if complete else "pending_human_review", human_score=None,
                  accepted=sum(row["annotation"]["verdict"] == "acceptable" for row in report["rows"])
                  if complete else None)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("prepare")
    build.add_argument("dataset", choices=tuple(_FIELDS))
    build.add_argument("source", type=Path)
    build.add_argument("out", type=Path)
    build.add_argument("--execution", type=Path)
    build.add_argument("--aliases", type=Path)
    read = sub.add_parser("collect")
    read.add_argument("manifest", type=Path)
    read.add_argument("answers", type=Path)
    read.add_argument("out", type=Path)
    read.add_argument("--halo-trial", type=Path, help="bind the blind sheet to a complete native HALO trial")
    args = parser.parse_args()
    if args.command == "prepare":
        print(json.dumps(prepare(args.dataset, args.source, args.out, execution=args.execution,
                                 aliases=json.loads(_read(args.aliases)) if args.aliases else None)))
    else:
        manifest = json.loads(_read(args.manifest))
        report = (collect_halo(manifest, args.answers, args.halo_trial) if args.halo_trial
                  else collect(manifest, args.answers))
        _json(args.out, report)
        print(json.dumps(report["counts"]))


if __name__ == "__main__":
    main()
