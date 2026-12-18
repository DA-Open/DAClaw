"""Verified workbook trials for selected IDs in a private benchmark snapshot."""

from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from . import sheet_batch
from .batch_data import _archive, _kind, _path
from .sheet_trial_grader import _COMMIT, _JUDGE, _SOURCE


_GRADER_ENV = "DARA_EVAL_SHEET_GRADER"
_CONFIGURED_GRADER = object()
_PLAN = "spreadsheet/local-tasks.json"
_MAX_CALLS = 2
_MAX_SUBMISSION = 8_000_000
_EDIT_RECORD = "host-edit.json"


def _split(task):
    if isinstance(task, str):
        partition, separator, task_id = task.partition("/")
        if separator and partition in sheet_batch.PARTITIONS and sheet_batch._TASK_ID.fullmatch(task_id):
            return partition, task_id
    raise ValueError("select a Verified partition and task ID")


def _root(root):
    _kind(root, True)
    return root.resolve(strict=True)


def _grader_sources(location, *, staged):
    location = _root(location)
    expected = {}
    payloads = {}
    for relative, pin in _SOURCE.items():
        path = _path(location, relative)
        with path.open("rb") as stream:
            raw = stream.read(2_000_001)
        normalized = raw.replace(b"\r\n", b"\n")
        if len(raw) > 2_000_000 or sha256(normalized).hexdigest() != pin:
            raise ValueError("sheet grader does not match the pinned evaluator")
        payloads[relative] = normalized
        if staged:
            child = path.relative_to(location)
            for parent in child.parents:
                expected.setdefault(parent, set()).add(child.relative_to(parent).parts[0])
    if staged and any({item.name for item in (location / parent).iterdir()} != names
                      for parent, names in expected.items()):
        raise ValueError("unexpected files in the staged sheet grader")
    return payloads


def _stage_grader(root, source):
    target = root / "sheet-grader"
    if os.path.lexists(target):
        _grader_sources(target, staged=True)
        return
    if source is _CONFIGURED_GRADER:
        configured = os.environ.get(_GRADER_ENV)
        if not configured or sys.platform == "darwin":
            return
        source = Path(configured)
    if not source.is_absolute():
        raise ValueError("configure an absolute administrator sheet grader directory")
    payloads = _grader_sources(source, staged=False)
    target.mkdir()
    for relative, data in payloads.items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)


def grading_options(environ):
    """Return score-only options for a configured local Verified evaluator."""
    from .sheet_batch_grader import runtime_status

    source = Path(environ.get(_GRADER_ENV, ""))
    if not source.is_absolute() or not runtime_status(environ)["ready"]:
        return {}
    try:
        _grader_sources(source, staged=False)
    except (OSError, RuntimeError, ValueError):
        return {}
    names = ("DARA_EVAL_SOFFICE", "DARA_EVAL_LO_LIBRARY_PATH") if sys.platform.startswith("linux") else ("DARA_EVAL_SOFFICE",)
    return {name: environ[name] for name in names if environ.get(name)}


def windows_selection_pending_count(folder, tasks):
    """Count selected tasks outside the Windows host grader's workbook subset."""
    from .sheet_batch_grader import _host_workbook

    pending = 0
    with _archive(folder, "sheet", "verified.zip") as bundle:
        partitions = {}

        @cache
        def supports_workbook(partition, member):
            try:
                _host_workbook(sheet_batch._member(bundle, partition, member, limit=44_000_000))
            except ValueError:
                return False
            return True

        for task in tasks:
            partition, task_id = _split(task)
            if partition not in partitions:
                partitions[partition] = sheet_batch._rows(bundle, partition)
            row, = (row for row in partitions[partition] if row["id"] == task_id)
            if not all(supports_workbook(partition, row[key]) for key in ("spreadsheet_path", "golden_response_path")):
                pending += 1
    return pending


def _selection(root):
    with _path(root, _PLAN).open("rb") as stream:
        raw = stream.read(16_385)
    if len(raw) > 16_384:
        raise ValueError("invalid sheet task selection")
    plan = json.loads(raw)
    if (not isinstance(plan, list) or not plan
            or any(not isinstance(task, str) for task in plan) or len(plan) != len(set(plan))):
        raise ValueError("invalid sheet task selection")
    return tuple(plan)


def prepare(root: Path, ids: tuple[str, ...], *, grader_source=_CONFIGURED_GRADER) -> None:
    """Seal tasks with the configured grader by default. Pass None for inputs only."""
    root = _root(root)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("choose distinct Verified tasks")
    tasks = [_split(task) for task in ids]
    plan = root / _PLAN
    if os.path.lexists(plan) and _selection(root) != ids:
        raise ValueError("sheet task selection changed")
    _path(root, "spreadsheet/verified.zip")
    with sheet_batch._verified_zip(root) as bundle:
        for partition, task_id in tasks:
            row = sheet_batch._row(bundle, partition, task_id)
            sheet_batch.check_task_packages(bundle, partition, row, max_input=_MAX_SUBMISSION)
    if grader_source is not None:
        _stage_grader(root, grader_source)
    if not os.path.lexists(plan):
        with plan.open("x", encoding="utf-8") as target:
            json.dump(ids, target)


def _task(root, task):
    result = _split(task)
    if task not in _selection(root):
        raise ValueError("sheet task was not selected for this snapshot")
    _path(root, "spreadsheet/verified.zip")
    return result


async def solve(root: Path, out: Path, ask, task: str) -> Path:
    root, out = _root(root), _root(out)
    partition, task_id = _task(root, task)
    reply = None

    async def record(prompt):
        nonlocal reply
        reply = await ask(prompt)
        return reply

    edit_record = out / _EDIT_RECORD
    if os.path.lexists(edit_record):
        raise FileExistsError("use a fresh submission directory")
    result = await sheet_batch.solve(root, out, record, partition=partition, task_id=task_id, max_calls=_MAX_CALLS)
    if result != _path(out, "submission.xlsx") or result.stat().st_size > _MAX_SUBMISSION:
        raise ValueError("invalid sheet trial artifact")
    with edit_record.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(reply)
    return result


def grade_preflight(root: Path, task: str) -> dict:
    """Check local grading prerequisites without opening LibreOffice."""
    from .sheet_batch_grader import _host_workbook, _task_books, runtime_status

    root = _root(root)
    partition, task_id = _task(root, task)
    status = runtime_status()
    if not status["ready"]:
        return status
    scorer = root / "sheet-grader"
    if not os.path.lexists(scorer):
        return {"ready": False, "reason": "configure DARA_EVAL_SHEET_GRADER before preparing the snapshot"}
    _grader_sources(scorer, staged=True)
    if status.get("method") == "upstream host --convert-to":
        _, original, reference = _task_books(root, partition, task_id)
        try:
            _host_workbook(original)
            _host_workbook(reference)
        except ValueError:
            return {"ready": False, "reason": "workbook is outside the Windows host subset; use isolated Linux/WSL UNO"}
    return status


async def grade(root: Path, out: Path, task: str) -> dict:
    from .sheet_batch_grader import _submission, runtime_status

    root, out = _root(root), _root(out)
    partition, task_id = _task(root, task)
    candidate = _path(out, "submission.xlsx")
    receipt = _path(out, "submission.json")
    if not 0 < candidate.stat().st_size <= _MAX_SUBMISSION:
        raise ValueError("invalid sheet trial artifact")
    seal, _ = _submission(out)
    if (seal["partition"], seal["task_id"]) != (partition, task_id) or seal["calls"] > _MAX_CALLS:
        raise ValueError("submission belongs to a different sheet task or exceeds the call limit")
    _, original = sheet_batch._load_input(root, partition, task_id)
    if sha256(original).hexdigest() != seal["input_sha256"]:
        raise ValueError("submission does not match the pinned sheet input")
    bound = {"task": task, "suite": "sheet", "partition": partition, "task_id": task_id,
             "judge": _JUDGE, "grader_commit": _COMMIT, "leaderboard": False, "official_environment": False,
             "submission_sha256": seal["submission_sha256"]}
    scorer = root / "sheet-grader"
    if not os.path.lexists(scorer):
        reason = runtime_status().get("reason", "configure DARA_EVAL_SHEET_GRADER before preparing the snapshot")
        return {**bound, "graded": False, "passed": False, "denominator": 0,
                "reason": reason}
    _grader_sources(scorer, staged=True)
    receipt_sha = sha256(receipt.read_bytes()).hexdigest()
    result = sheet_batch.grade(root, out)
    if (sha256(_path(out, "submission.xlsx").read_bytes()).hexdigest() != bound["submission_sha256"]
            or sha256(_path(out, "submission.json").read_bytes()).hexdigest() != receipt_sha):
        raise ValueError("sheet submission changed during scoring")
    if (type(result.get("graded")) is not bool or type(result.get("passed")) is not bool
            or result.get("judge") != _JUDGE or (result["passed"] and not result["graded"])):
        raise ValueError("invalid sheet grader result")
    if result["graded"] and any(result.get(key) != bound[key] for key in (
        "partition", "task_id", "grader_commit", "submission_sha256"
    )):
        raise ValueError("sheet grader result belongs to a different submission")
    return {**result, **bound, "denominator": int(result["graded"])}
