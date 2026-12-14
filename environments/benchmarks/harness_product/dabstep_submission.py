"""Offline generation and validation of DABstep's held-out submission JSONL."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path


HELDOUT = Path("hf/data/tasks/all.jsonl")
HELDOUT_SHA256 = "d776385abe09ff89ed3263bd47c90fa0f060680c0d2ef04a83485fa4b6f2512c"
HELDOUT_COUNT = 450


def task_digest(question, guidelines):
    return sha256(json.dumps([question, guidelines], ensure_ascii=False).encode()).hexdigest()


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON member")
    return result


def heldout_rows(root):
    raw = (root / HELDOUT).read_bytes()
    if sha256(raw).hexdigest() != HELDOUT_SHA256:
        raise ValueError("unexpected DABstep held-out manifest digest")
    data = [json.loads(line, object_pairs_hook=_object) for line in raw.splitlines() if line.strip()]
    if (len(data) != HELDOUT_COUNT or len({row["task_id"] for row in data}) != HELDOUT_COUNT or
            any(row.get("answer") != "" or not isinstance(row["task_id"], str) or
                not row["task_id"].isascii() or not row["task_id"].isdecimal() for row in data)):
        raise ValueError("invalid or labeled DABstep held-out task manifest")
    return data


def validate(path, tasks):
    expected = {row["task_id"]: row["guidelines"] for row in tasks}
    counts = Counter()
    invalid = []
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            invalid.append({"line": number, "reason": "blank JSONL record"})
            continue
        try:
            row = json.loads(line, object_pairs_hook=_object)
        except ValueError:
            invalid.append({"line": number, "reason": "invalid JSON object or duplicate member"})
            continue
        if (not isinstance(row, dict) or not {"task_id", "agent_answer"} <= row.keys() or
                not row.keys() <= {"task_id", "agent_answer", "reasoning_trace"} or
                not all(isinstance(value, str) for value in row.values())):
            invalid.append({"line": number, "reason": "expected text task_id and agent_answer, with optional text reasoning_trace"})
            continue
        case_id, answer = row["task_id"], row["agent_answer"]
        counts[case_id] += 1
        if case_id in expected and not answer.strip() and (answer or "empty string" not in expected[case_id].casefold()):
            invalid.append({"line": number, "id": case_id, "reason": "empty answer is not allowed by this task"})
    missing = sorted(expected.keys() - counts.keys(), key=int)
    unknown = sorted(counts.keys() - expected.keys())
    repeated = sorted(case_id for case_id, count in counts.items() if count > 1)
    return {"status": "ready" if not (missing or unknown or repeated or invalid) else "incomplete_or_invalid",
            "validation": "submission_structure_only", "expected": len(expected),
            "covered": len(expected.keys() & counts.keys()), "missing": missing,
            "unexpected": unknown, "duplicates": repeated, "invalid": invalid,
            "official_heldout_scored": False, "submitted": False}


def _accepted(record, case_id):
    task = record.get("task", {})
    verified = any(check.get("status") == "passed" and check.get("result_ref") == task.get("result_ref")
                   for check in task.get("verification", []))
    queried = any(step.get("tool") == "data.query" and step.get("status") == "succeeded"
                  for step in record.get("tool_results", []))
    return (record.get("id") == case_id and record.get("verified") is True and verified and queried and
            record.get("reply_status") == "succeeded" and task.get("status") == "succeeded" and
            bool(record.get("model_calls")) and isinstance(record.get("answer"), str))


def assemble(runs, tasks, out):
    ordered = [row["task_id"] for row in tasks]
    expected = {row["task_id"]: task_digest(row["question"], row["guidelines"]) for row in tasks}
    if len({run.resolve() for run in runs}) != len(runs):
        raise ValueError("duplicate run directory")
    candidates = {}
    rejected = []
    for run in runs:
        manifest = json.loads((run / "run.json").read_bytes())
        selected = manifest.get("selected", [])
        if (manifest.get("dataset") != "dabstep" or manifest.get("split") != "official-heldout" or
                manifest.get("task_manifest_sha256") != HELDOUT_SHA256 or
                manifest.get("path") not in {"product_formal_gpt", "product_loopback_model"} or
                not selected or len(set(selected)) != len(selected) or not set(selected) <= expected.keys()):
            raise ValueError(f"invalid held-out solve manifest: {run}")
        for case_id in selected:
            path = run / f"case-{case_id}.json"
            if not path.is_file():
                continue
            record = json.loads(path.read_bytes())
            if record.get("source_task_sha256") != expected[case_id] or not _accepted(record, case_id):
                rejected.append({"id": case_id, "run": str(run)})
                continue
            if case_id in candidates:
                raise ValueError(f"more than one verified candidate for {case_id}; choose one run")
            candidates[case_id] = record["answer"]

    partial = out / "verified-candidates.jsonl"
    with partial.open("x", encoding="utf-8") as handle:
        for key in ordered:
            if key in candidates:
                handle.write(json.dumps({"task_id": key, "agent_answer": candidates[key]}, ensure_ascii=False) + "\n")
    result = validate(partial, tasks) | {"validation": "submission_structure_and_dara_run_evidence",
                                         "rejected_evidence": rejected, "submission": None}
    if result["status"] == "ready":
        final = out / "submission.jsonl"
        partial.rename(final)
        result["submission"] = final.name
    return result
