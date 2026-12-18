"""Prepared AppWorld development tasks with a separately authorized native judge."""

from contextlib import contextmanager
from hashlib import file_digest, sha256
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
from shutil import move
from tempfile import TemporaryDirectory
from time import sleep

from . import appworld_actions, appworld_trial
from .gaia2_native_data import verify_hash
from .probes.appworld_actions import APPS
from .probes.appworld_trial import APPWORLD_VERSION


JUDGE = "appworld.evaluator.evaluate_task"
GRADER_ENV = "DARA_EVAL_APPWORLD_GRADER"
PIN_ENV = "DARA_EVAL_APPWORLD_GRADER_SHA256"
_SHA = re.compile(r"[0-9a-f]{64}")
_COUNT_REQUEST = re.compile(
    r"how many (?:unique|distinct) songs (?:are there )?(?:across|in) (?:my |the )?"
    r"spotify song library, albums? library,? and all (?:my )?playlists[?.]?",
)


def supports_request(request):
    return isinstance(request, str) and bool(_COUNT_REQUEST.fullmatch(" ".join(request.lower().split())))


def supported_apps(apps):
    return (isinstance(apps, list) and bool(apps)
            and all(isinstance(app, str) and app in APPS for app in apps))


def _path(folder, name):
    path = folder / name
    if path.resolve() != path:
        raise ValueError("linked AppWorld input")
    return path


def _manifest():
    name = os.environ.get(GRADER_ENV, "")
    pin = os.environ.get(PIN_ENV, "")
    path = Path(name)
    if not path.is_absolute() or not _SHA.fullmatch(pin):
        raise ValueError("AppWorld requires an administrator-pinned grader manifest")
    path = path.resolve(strict=True)
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != pin:
        raise ValueError("AppWorld grader manifest SHA256 mismatch")
    manifest = json.loads(raw)
    if manifest["data_version"] != "0.1.0" or not isinstance(manifest["files"], dict):
        raise ValueError("unsupported AppWorld grader manifest")
    files = {}
    for name, digest in manifest["files"].items():
        relative = PurePosixPath(name)
        if (not relative.parts or relative.parts[0] != "data" or ".." in relative.parts
                or relative.as_posix() != name or ":" in name or "\\" in name
                or not isinstance(digest, str) or not _SHA.fullmatch(digest)):
            raise ValueError("invalid AppWorld grader pin")
        files[name] = digest
    return path.parent, files


def _inventory(folder):
    if not folder.is_dir():
        raise ValueError("missing AppWorld input inventory")
    files = set()
    for path in folder.rglob("*"):
        if path.resolve() != path:
            raise ValueError("linked AppWorld inventory")
        if path.is_file():
            files.add(path.relative_to(folder).as_posix())
    return files


def _check_tree(folder, prefix, pins):
    files = {name.removeprefix(prefix + "/") for name in pins if name.startswith(prefix + "/")}
    if not files or files != _inventory(_path(folder, prefix)):
        raise ValueError("AppWorld input inventory differs from the pinned release")
    for relative in files:
        name = f"{prefix}/{relative}"
        verify_hash(_path(folder, name), pins[name])


def _check_task(folder, task, pins):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", task):
        raise ValueError("invalid AppWorld task ID")
    if task not in _path(folder, "data/datasets/dev.txt").read_text(encoding="utf-8").split():
        raise ValueError("task is not an AppWorld development case")
    prefix = f"data/tasks/{task}"
    verify_hash(_path(folder, prefix + "/specs.json"), pins[prefix + "/specs.json"])
    _check_tree(folder, prefix + "/dbs", pins)
    return prefix


def _rename_grader_directory(source: Path, target: Path, stage: str) -> None:
    for attempt, delay in enumerate((0.005, 0.02, 0.05, 0.2, None), 1):
        if os.path.lexists(target):
            raise FileExistsError("AppWorld grader destination already exists")
        try:
            source.rename(target)
            return
        except PermissionError as error:
            code = getattr(error, "winerror", None)
            if delay is None or code not in {5, 32}:
                raise
            logging.getLogger(__name__).info("AppWorld %s rename retry %d, WinError %d", stage, attempt, code)
            sleep(delay)


def prepare(root: Path, ids: tuple[str, ...]) -> None:
    folder = _path(root.resolve(strict=True), "appworld")
    source, pins = _manifest()
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("select distinct AppWorld task IDs")
    for name in ("data/version.txt", "data/datasets/dev.txt"):
        verify_hash(_path(folder, name), pins[name])
    _check_tree(folder, "data/base_dbs", pins)
    prepared = _path(folder, ".dara-appworld-grader")
    if prepared.exists():
        raise FileExistsError("AppWorld requires a fresh grader snapshot")
    with TemporaryDirectory(prefix=".appworld-", dir=folder) as temporary:
        stage = Path(temporary) / "grader"
        for task in ids:
            prefix = _check_task(folder, task, pins) + "/ground_truth"
            if _path(folder, prefix).exists():
                raise ValueError("task snapshot contains an unauthorized grade directory")
            selected = {name: digest for name, digest in pins.items() if name.startswith(prefix + "/")}
            if prefix + "/evaluation.py" not in selected:
                raise ValueError("missing pinned original AppWorld evaluator")
            for name, digest in selected.items():
                data = _path(source, name).read_bytes()
                if sha256(data).hexdigest() != digest:
                    raise ValueError("AppWorld grader input SHA256 mismatch")
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(data)
        _rename_grader_directory(stage, prepared, "prepare")


def _verified_task(root, task, count_only=False):
    folder = _path(root.resolve(strict=True), "appworld")
    _, pins = _manifest()
    for name in ("data/version.txt", "data/datasets/dev.txt"):
        verify_hash(_path(folder, name), pins[name])
    _check_tree(folder, "data/base_dbs", pins)
    task_path = _check_task(folder, task, pins)
    if count_only:
        specs = _path(folder, task_path + "/specs.json")
        if not supports_request(json.loads(specs.read_bytes())["instruction"]):
            raise ValueError("requested operation is outside the legacy AppWorld read-only adapter")
    prefix = task_path + "/ground_truth"
    prepared = _path(folder, ".dara-appworld-grader")
    if _path(folder, prefix).exists():
        raise ValueError("unexpected AppWorld grade directory")
    _check_tree(prepared, prefix, pins)
    return folder, prepared, prefix


async def solve(root: Path, out: Path, ask, task: str) -> Path:
    _verified_task(root, task, True)
    return await appworld_trial.solve(root, out, ask, task=task)


@contextmanager
def _grader_inputs(root, task):
    folder, prepared, prefix = _verified_task(root, task)
    staged = prepared / prefix
    destination = folder / prefix
    _rename_grader_directory(staged, destination, "grade")
    try:
        yield
    finally:
        _rename_grader_directory(destination, staged, "restore")


async def grade(root: Path, out: Path, task: str) -> dict:
    if any(key in os.environ for key in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY")):
        raise ValueError("run AppWorld scoring without model credentials")
    with _grader_inputs(root, task):
        score = await appworld_trial.grade(root, out, task=task)
    return _validated_score(score)


def _validated_score(score):
    if (score.get("judge") != JUDGE or type(score.get("passed")) is not bool
            or type(score.get("criteria")) is not int or type(score.get("passed_criteria")) is not int
            or not 0 <= score["passed_criteria"] <= score["criteria"] <= 1_000 or not score["criteria"]
            or score["passed"] != (score["criteria"] == score["passed_criteria"])):
        raise ValueError("missing valid AppWorld criteria")
    return score


def _action_inputs(root, task):
    folder, prepared, prefix = _verified_task(root, task)
    required = json.loads(_path(prepared, prefix + "/required_apps.json").read_bytes())
    if not supported_apps(required):
        raise ValueError("AppWorld task requires an unavailable application")
    _, pins = _manifest()
    for app in APPS:
        name = f"data/api_docs/standard/{app}.json"
        verify_hash(_path(folder, name), pins[name])


def _experiment(root, name):
    if not isinstance(name, str) or not re.fullmatch(r"dara-action-[0-9a-f]{32}", name):
        raise ValueError("invalid AppWorld experiment ID")
    return _path(root.resolve(strict=True), "appworld/experiments/outputs/" + name)


def _move_experiment(source, target):
    if target.exists() or target.is_symlink():
        raise FileExistsError("AppWorld experiment destination already exists")
    _inventory(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    move(source, target)


def _db_state(folder, task):
    tasks = _path(folder, "tasks")
    if {entry.name for entry in tasks.iterdir()} != {task}:
        raise ValueError("AppWorld experiment task binding mismatch")
    dbs = _path(tasks, task + "/dbs")
    files = _inventory(dbs)
    if "supervisor.jsonl" not in files or len(files) < 2:
        raise ValueError("AppWorld persisted state is incomplete")
    state = {}
    for name in sorted(files):
        with _path(dbs, name).open("rb") as stream:
            state[name] = file_digest(stream, "sha256").hexdigest()
    return state


def _run_metadata(out, task):
    raw = _path(out, "run.json").read_bytes()
    meta = json.loads(raw)
    limit = meta.get("max_calls")
    if (meta.get("suite") != "appworld" or meta.get("task") != task
            or type(limit) is not int or not 1 <= limit <= 24):
        raise ValueError("invalid AppWorld run binding or budget")
    return sha256(raw).hexdigest(), limit


def _submission(run, task, limit):
    ack = run.get("submission")
    calls = run.get("model_calls")
    steps = run.get("steps")
    if (run.get("status") != "submitted" or run.get("task") != task or run.get("split") != "dev"
            or run.get("version") != APPWORLD_VERSION or run.get("max_calls") != limit
            or run.get("budget") != limit or type(calls) is not int or not 1 <= calls <= limit
            or not isinstance(steps, list) or not 1 <= len(steps) <= limit
            or any(not isinstance(step, dict) or type(step.get("adapter_calls")) is not int
                   or step["adapter_calls"] < 0 for step in steps)
            or steps[-1].get("name") != "finish" or sum(step["adapter_calls"] for step in steps) != calls
            or not isinstance(ack, dict) or set(ack) != {"task", "experiment", "submitted", "answer_sha256"}
            or ack["task"] != task or ack["experiment"] != run.get("experiment") or ack["submitted"] is not True
            or not isinstance(ack["answer_sha256"], str) or not _SHA.fullmatch(ack["answer_sha256"])):
        raise ValueError("unconfirmed AppWorld action submission")
    return ack


async def solve_actions(root: Path, out: Path, task: str, limit: int) -> dict:
    """Reuse the product Worker and planner for a prepared AppWorld case."""
    out = out.resolve(strict=True)
    run_sha, budget = _run_metadata(out, task)
    if type(limit) is not int or limit != budget:
        raise ValueError("invalid AppWorld action budget")
    entries = {entry.name for entry in out.iterdir()}
    if (entries - {"run.json", "attempts.txt"} or
            "attempts.txt" in entries and _path(out, "attempts.txt").stat().st_size):
        raise ValueError("AppWorld needs a fresh action output")
    _action_inputs(root, task)
    actions = out / "actions"
    action_run = actions / "run.json"
    state = out / "simulator"
    try:
        run = await appworld_actions.solve(root, actions, "dev", task, limit,
                                           required_version=APPWORLD_VERSION)
    finally:
        if action_run.is_file():
            recorded = json.loads(action_run.read_bytes())
            experiment = _experiment(root, recorded["experiment"])
            if experiment.is_dir():
                _move_experiment(experiment, state)
    receipt = _submission(run, task, limit) | {
        "run_sha256": run_sha,
        "action_run_sha256": sha256(action_run.read_bytes()).hexdigest(),
        "dbs_sha256": _db_state(state, task),
    }
    with (out / "submission.json").open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False)
    fields = ("task_id", "name", "verified", "adapter_calls", "operation", "observation_sha256", "local")
    steps = [{key: step[key] for key in fields if key in step} for step in run["steps"]]
    return {"model_calls": run["model_calls"], "task": task, "steps": steps, "status": "submitted"}


async def grade_actions(root: Path, out: Path, task: str) -> dict:
    if any(key in os.environ for key in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY")):
        raise ValueError("run AppWorld scoring without model credentials")
    out = out.resolve(strict=True)
    run_sha, limit = _run_metadata(out, task)
    raw = _path(out, "actions/run.json").read_bytes()
    run = json.loads(raw)
    state = _path(out, "simulator")
    dbs = _db_state(state, task)
    receipt = _submission(run, task, limit) | {
        "run_sha256": run_sha, "action_run_sha256": sha256(raw).hexdigest(), "dbs_sha256": dbs,
    }
    if json.loads(_path(out, "submission.json").read_bytes()) != receipt:
        raise ValueError("AppWorld action submission binding mismatch")
    _action_inputs(root, task)
    experiment = _experiment(root, receipt["experiment"])
    scratch = _path(out, "grader-scratch")
    scratch.mkdir(exist_ok=True)
    with _grader_inputs(root, task):
        _move_experiment(state, experiment)
        try:
            score = await appworld_actions.judge_run(root, run, scratch=scratch)
            if _db_state(experiment, task) != dbs:
                raise ValueError("AppWorld grading changed the bound simulator state")
        finally:
            _move_experiment(experiment, state)
    return _validated_score(score)
