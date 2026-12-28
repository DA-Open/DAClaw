"""Opt-in formal research runs and bounded samples in isolated processes."""

import asyncio
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .evaluation_profile import FORMAL_EFFORT, FORMAL_MODEL as _MODEL
from .research_evaluation_runner import _office, _root, _stop
from .research_benchmarks import (PERSONAL, SAMPLES, SELECTED_APPWORLD_CALLS, check_files, checked_case_id, input_scope,
                                  gaia2_case, selected_sample, spider_replay_available)
from .research_assessment import FAILURES, GRADERS, assessment_kind, pending, project


_MODULE = "environments.benchmarks.harness_product.trial"
_SAMPLE_MODULE = "environments.benchmarks.harness_product.sample_run"
_GRADE_MODULE = "environments.benchmarks.harness_product.sample_grade"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_MAX_MODEL_CALLS = 2
_TIMEOUT = 240
_JSON_LIMIT = 128_000
_ARTIFACT_LIMIT = 8_000_000
_CREDENTIAL_NAMES = {"OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY"}
_OS_VARIABLES = ("SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "LC_CTYPE")
_SPECS = {
    "appworld": ("82e2fac_1", "AppWorld", "由真实模型完成一道任务，使用 AppWorld 评分。", "submission.json"),
    "sheet": ("Template/11_02", "SpreadsheetBench 2 Verified", "由真实模型编辑一份工作簿，使用上游规则评分。",
              "submission.xlsx"),
}
FORMAL_SUITES = tuple(_SPECS)
_APPWORLD_JUDGE = "appworld.evaluator.evaluate_task"
_SHEET_JUDGE = "SpreadsheetBench 2 Verified (pinned upstream evaluator)"
_SHEET_GRADER = "3f71185636520f659f1edf303bd1b4d5451bb46b"


def _check_path(path: Path, *, directory=False) -> bool:
    try:
        return path.resolve(strict=True) == path and (path.is_dir() if directory else path.is_file())
    except (OSError, RuntimeError, ValueError):
        return False


def _git() -> Path | None:
    found = shutil.which("git")
    if not found:
        return None
    try:
        path = Path(found).resolve(strict=True)
        return path if path.name.lower() in {"git", "git.exe"} and path.is_file() and os.access(path, os.X_OK) else None
    except (OSError, RuntimeError, ValueError):
        return None


def _read(path: Path, limit: int) -> bytes:
    if not _check_path(path):
        raise ValueError("invalid formal evaluation file")
    with path.open("rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= limit:
            raise ValueError("invalid formal evaluation file size")
        payload = source.read(limit + 1)
    if not 0 < len(payload) <= limit:
        raise ValueError("invalid formal evaluation payload")
    return payload


def _unique_json(pairs):
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("ambiguous formal evaluation JSON")
    return document


def _document(payload: bytes) -> dict:
    data = json.loads(payload, object_pairs_hook=_unique_json)
    if not isinstance(data, dict):
        raise ValueError("invalid formal evaluation receipt")
    return data


def _same_task(document: dict, suite: str, case_id=None, *, denominator=1) -> bool:
    expected = _SPECS[suite][0] if case_id is None else case_id
    return (document.get("suite") == suite and document.get("task") == expected
            and type(document.get("denominator")) is int and document["denominator"] == denominator)


def _receipt(suite: str) -> dict:
    task = SAMPLES[suite].task if suite in SAMPLES else _SPECS[suite][0]
    return dict(suite=suite, task=task, model=_MODEL, reasoning_effort=FORMAL_EFFORT, denominator=1, model_calls=None,
                elapsed_seconds=None, submission_sha256=None, grading="ungraded", judge=None,
                official_environment=None, recalc_method=None)


def packaged_origin(root: Path) -> dict | None:
    if (root / ".git").exists():
        return None
    release, preview = root / "benchmark-revision.txt", root / "benchmark-preview.json"
    if preview.exists():
        info = _document(_read(preview, 1024))
        if (release.exists() or set(info) != {"base_commit", "snapshot_sha256"}
                or not re.fullmatch("[0-9a-f]{40}", str(info["base_commit"]))
                or not re.fullmatch("[0-9a-f]{64}", str(info["snapshot_sha256"]))
                or not all(isinstance(v, str) for v in info.values())):
            raise ValueError("invalid preview identity")
        return dict(source="local_uncommitted_preview", **info)
    if release.exists():
        commit = _read(release, 128).decode("ascii").strip()
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("invalid packaged revision")
        return dict(source="packaged_snapshot", commit=commit)
    return None


def _project_build(meta: dict, result: dict) -> None:
    version = meta.get("candidate_version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}", version):
        return
    if meta.get("source") == "local_uncommitted_preview":
        digest = meta.get("snapshot_sha256")
        if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
            result["build"] = dict(version=version, revision=digest[:12], modified=True)
        return
    sha = meta.get("commit")
    if (isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha)
            and (meta.get("source") == "packaged_snapshot" or type(meta.get("tracked_harness_dirty")) is bool)):
        result["build"] = dict(version=version, revision=sha[:12],
                               modified=bool(meta.get("tracked_harness_dirty") or meta.get("untracked_harness_sha256")))


def _bind_run(output, info, result, limit, *, required=False):
    if "run_sha256" not in info:
        if required:
            raise ValueError("selected task has no run binding")
        return None
    payload = _read(output / "run.json", _JSON_LIMIT)
    meta = _document(payload)
    fingerprint = sha256(payload).hexdigest()
    if (fingerprint != info["run_sha256"] or meta.get("max_calls") != limit
            or (required and type(meta.get("max_calls")) is not int)
            or any(meta.get(k) != info.get(k) for k in ("suite", "task", "model", "reasoning_effort"))):
        raise ValueError("submission belongs to a different run configuration")
    _project_build(meta, result)
    return fingerprint


def _submission(output: Path, suite: str, case_id=None, *, model=_MODEL, effort=FORMAL_EFFORT) -> tuple[bytes, dict]:
    payload = _read(output / "summary.json", _JSON_LIMIT)
    summary = _document(payload)
    calls, elapsed, steps = summary.get("model_calls"), summary.get("elapsed_sec"), summary.get("steps")
    submission_hash = sha256(_read(output / _SPECS[suite][3], _ARTIFACT_LIMIT)).hexdigest()
    actions = suite == "appworld" and case_id is not None
    limit = SELECTED_APPWORLD_CALLS if actions else _MAX_MODEL_CALLS
    if (not _same_task(summary, suite, case_id) or summary.get("model") != model
            or summary.get("reasoning_effort") != effort or summary.get("status") != "submitted"
            or type(calls) is not int or not 1 <= calls <= limit
            or type(elapsed) not in (float, int) or not 0 <= elapsed <= _TIMEOUT
            or not isinstance(steps, list) or not 1 <= len(steps) <= limit
            or any(not isinstance(step, dict) or type(step.get("adapter_calls")) is not int
                   or step["adapter_calls"] < 0 for step in steps)
            or sum(step["adapter_calls"] for step in steps) != calls
            or (actions and steps[-1].get("name") != "finish")
            or (not actions and any(step.get("status") != "delivered" or step["adapter_calls"] != 1
                                    for step in steps))
            or "score" not in summary or summary["score"] is not None
            or summary.get("submission_sha256") != submission_hash):
        raise ValueError("invalid formal evaluation submission receipt")
    result = dict(model_calls=calls, elapsed_seconds=elapsed, submission_sha256=submission_hash)
    _bind_run(output, summary, result, limit, required=case_id is not None)
    return payload, result


def _sheet_grade_state(grade: dict, *, allow_pending: bool) -> bool:
    method, graded = grade.get("recalc_method"), grade.get("graded")
    methods = ("upstream host --convert-to", "upstream LibreOffice UNO")
    if (grade.get("judge") != _SHEET_JUDGE or grade.get("grader_commit") != _SHEET_GRADER
            or grade.get("official_environment") is not False or type(graded) is not bool):
        raise ValueError("invalid spreadsheet grade")
    if graded and type(grade.get("passed")) is bool and method in methods:
        return True
    if (allow_pending and not graded and "passed" not in grade
            and (method is None or method in methods)):
        return False
    raise ValueError("invalid spreadsheet grade")


def _grade(output: Path, suite: str, result: dict, *, case_id=None, run_sha256=None) -> dict:
    grade = _document(_read(output / "grade.json", _JSON_LIMIT))
    selected = case_id is not None
    if selected and (grade.get("run_sha256") != run_sha256
                     or sha256(_read(output / "run.json", _JSON_LIMIT)).hexdigest() != run_sha256):
        raise ValueError("grade does not match this run")
    if grade.get("leaderboard") is not False or grade.get("submission_sha256") != result["submission_sha256"]:
        raise ValueError("invalid formal evaluation grade")
    if suite == "appworld":
        passed = grade.get("passed")
        criteria, count = grade.get("criteria"), grade.get("passed_criteria")
        if (not _same_task(grade, suite, case_id) or grade.get("graded", True) is not True
                or type(passed) is not bool or grade.get("judge") != _APPWORLD_JUDGE
                or type(criteria) is not int or type(count) is not int
                or not 1 <= criteria <= 1_000 or not 0 <= count <= criteria or passed and count != criteria):
            raise ValueError("invalid AppWorld grade")
        return {"grading": "passed" if passed else "failed", "judge": _APPWORLD_JUDGE}

    graded = _sheet_grade_state(grade, allow_pending=selected)
    if (not _same_task(grade, suite, case_id, denominator=int(graded))
            or (selected and (f"{grade.get('partition')}/{grade.get('task_id')}" != case_id
                              or graded and grade.get("recalc_failed") is True))):
        raise ValueError("invalid spreadsheet grade")
    if not graded:
        assessment = pending(suite)
        assessment["detail"] = "工作簿已提交，当前评分环境无法完成核验。"
        return {"denominator": 0, "grading": "ungraded", "assessment": assessment}
    projection = {"grading": "passed" if grade["passed"] else "failed", "judge": _SHEET_JUDGE,
                  "official_environment": False, "recalc_method": grade["recalc_method"]}
    if selected:
        projection["denominator"] = 1
    return projection


def _sample_artifact(suite, case_id=None, *, declared=None):
    if suite == "agenticdatabench" and declared == "product/tables.json":
        return "product/tables.json"
    return {
        "longmemeval": "hypotheses.jsonl", "memoryagentbench": "hypotheses.jsonl",
        "agenticdatabench": "product/output.csv", "dacomp-da": "product/report.md",
        "miulife": "run.json", "gaia2-cli": "run.json", "tau2": "native/tau2-text.json",
        "halo": "native/run.json", "pare": "native/run.json", "dabstep": f"case-{case_id or SAMPLES['dabstep'].task}.json",
    }.get(suite, "result.json" if suite in PERSONAL else "product-evidence.json")


def _recover_attempts(output, suite, result, case_id=None):
    """Recover bounded usage only. An interrupted solver cannot attest a submission."""
    if result["model_calls"] is not None:
        return
    limit = SAMPLES[suite].calls if suite in SAMPLES else _MAX_MODEL_CALLS
    if suite == "appworld" and case_id:
        limit = SELECTED_APPWORLD_CALLS
    if os.path.lexists(output / "attempts.txt"):
        try:
            meta = _document(_read(output / "run.json", _JSON_LIMIT))
            records = _read(output / "attempts.txt", limit * 66).splitlines()
            user_log = output / "sample/native-user-attempts.txt"
            user_calls = []
            if suite == "miulife" and os.path.lexists(user_log):
                user_calls = _read(user_log, limit * 6).splitlines()
                if any(role != b"user" for role in user_calls):
                    return
        except (OSError, ValueError, RecursionError):
            return
        if (all(meta.get(k) == result[k] for k in ("suite", "task", "model", "reasoning_effort"))
                and meta.get("max_calls") == limit and 1 <= len(records) <= limit - len(user_calls)
                and all(re.fullmatch(b"[0-9a-f]{64}", line) for line in records)):
            result["model_calls"] = len(records) + len(user_calls)
            _project_build(meta, result)
        return
    if suite not in ("agenticdatabench", "dacomp-da", "miulife"):
        return
    miu = suite == "miulife"
    path = output / "sample" / ("progress.json" if miu else "run.json")
    try:
        record = _document(_read(path, _ARTIFACT_LIMIT))
    except (ValueError, OSError, RecursionError):
        return
    if str(record.get("case")) != result["task"] or (not miu and record.get("suite") != suite):
        return
    calls = record.get("model_calls" if miu else "adapter_calls")
    if type(calls) is int and 1 <= calls <= SAMPLES[suite].calls:
        result["model_calls"] = calls


def _trial_digest(output):
    # Even identical submissions from separate attempts must not share a verdict.
    return sha256(output.name.encode() + b"\0" + _read(output / "sample.json", _JSON_LIMIT)).hexdigest()


def _check_proactive_evidence(output, suite, receipt, case_id=None):
    task = case_id or SAMPLES[suite].task
    rows = receipt.get("trials")
    if (receipt.get("dataset") != suite or receipt.get("case") != task
            or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get("path") != "trial-000" or receipt.get("trials_failed") != 0):
        raise ValueError("unbound proactive run")
    row = rows[0]
    trial = output / "sample/native/trial-000"

    def checked(name, expected):
        data = _read(trial / name, _ARTIFACT_LIMIT)
        if sha256(data).hexdigest() != expected:
            raise ValueError("proactive evidence digest mismatch")
        return data

    if suite == "pare":
        # Both the oracle trace and actual end state must still be present.
        path = Path("environment") / f"{task}_run_1.json"
        if (Path(str(row.get("trace"))) != path or row.get("terminal_state") != "terminal-state.json"
                or row.get("status") != "native_evaluated" or type(row.get("native_task_success")) is not bool):
            raise ValueError("unverified terminal state")
        checked(path, row.get("trace_sha256"))
        checked("terminal-state.json", row.get("terminal_state_sha256"))
        return
    if row.get("status") != "ready_for_human_review" or row.get("review_evidence") != "review-evidence.json":
        raise ValueError("missing human review evidence")
    proof = _document(checked("review-evidence.json", row.get("review_evidence_sha256")))
    checked("arena-run.json", proof.get("arena_run_sha256"))
    checkpoints = proof.get("checkpoints")
    if (proof.get("input_fingerprint") != row.get("input_fingerprint") or not isinstance(checkpoints, list)
            or not checkpoints or len(checkpoints) != row.get("checkpoint_count")
            or len(checkpoints) != row.get("completed_checkpoints") or any(
                not isinstance(item, dict) or item.get("checkpoint_index") != index or item.get("decision") != "final"
                for index, item in enumerate(checkpoints))):
        raise ValueError("incomplete human review evidence")


def miulife_submission_matches(report: dict, task: str, calls: int) -> bool:
    case = report.get("case")
    count = report.get("model_calls")
    return (report.get("suite") == "miulife" and report.get("task") == task
            and type(case) is int and str(case) == task
            and report.get("status") == "submitted" and report.get("completed") is True
            and bool(report.get("submission_sha256")) and type(count) is int and count == calls)


def _sample_receipt(output, suite, result, case_id=None):
    spec = selected_sample(suite, case_id)
    info = _document(_read(output / "sample.json", _JSON_LIMIT))
    calls, elapsed = info.get("model_calls"), info.get("elapsed_seconds")
    if (any(info.get(k) != result[k] for k in ("suite", "task", "model", "reasoning_effort"))
            or type(info.get("denominator")) is not int or info["denominator"] != 1
            or type(calls) is not int or not 1 <= calls <= spec.calls
            or type(elapsed) not in (float, int) or not 0 <= elapsed <= _TIMEOUT
            or type(info.get("verified")) is not bool):
        raise ValueError("invalid sample receipt")
    _bind_run(output, info, result, spec.calls, required=case_id is not None)
    result.update(model_calls=calls, elapsed_seconds=elapsed)
    if type(info.get("product_worker")) is bool:
        result["product_worker"] = info["product_worker"]
    if not info["verified"]:
        reason = info.get("failure_code")
        return "failed", FAILURES.get(reason if isinstance(reason, str) else "", "此题未通过执行核验，未计分。"), result
    name = info.get("evidence")
    if name != _sample_artifact(suite, spec.task, declared=name) or result["task"] != spec.task:
        raise ValueError("invalid sample evidence")
    evidence = _read(output / "sample" / name, _ARTIFACT_LIMIT)
    fingerprint = sha256(evidence).hexdigest()
    if info.get("submission_sha256") != fingerprint:
        raise ValueError("sample digest mismatch")
    if suite == "gaia2-cli":
        report = _document(evidence)
        if ((report.get("partition"), report.get("scenario_id")) != gaia2_case(spec.task)
                or report.get("status") != "submitted" or report.get("model_calls") != calls):
            raise ValueError("unbound Gaia2-CLI sample submission")
    if suite == "miulife" and not miulife_submission_matches(_document(evidence), spec.task, calls):
        raise ValueError("unbound MiuLife sample submission")
    if suite in ("pare", "halo"):
        _check_proactive_evidence(output, suite, _document(evidence), spec.task)
    result.update(submission_sha256=fingerprint)
    if suite == "dabstep":
        case = _document(evidence)
        prediction = _document(_read(output / "sample" / "predictions.jsonl", _JSON_LIMIT))
        if (case.get("id") != spec.task or case.get("verified") is not True
                or case.get("successful_data_query") is not True or not case.get("answer")
                or prediction != {"task_id": spec.task, "agent_answer": case["answer"]}):
            raise ValueError("development sample and prediction disagree")
        graded = _document(_read(output / "sample" / "score.json", _JSON_LIMIT))
        passed = graded.get("by_task", {}).get(spec.task) if isinstance(graded.get("by_task"), dict) else None
        if (type(passed) is not bool or graded.get("split") != "public-dev"
                or type(graded.get("correct")) is not int or type(graded.get("selected")) is not int
                or graded["selected"] != 1
                or graded["by_task"] != {spec.task: passed} or graded.get("correct") != int(passed)):
            raise ValueError("unbound development score")
        result.update(grading="passed" if passed else "failed", judge="DABstep public-dev", official_environment=False)
    return "completed", None, result


class FormalEvaluationRunner:
    """Read deployment policy again at launch and never reuse a trial directory."""

    def __init__(self, *, repo_root=_REPO_ROOT, environ=None):
        self.repo_root = repo_root.resolve()
        self.environ = os.environ if environ is None else environ

    def _actors(self):
        try:
            entries = json.loads(self.environ.get("DARA_EVAL_FORMAL_ACTORS", ""), object_pairs_hook=_unique_json)
        except ValueError:
            return set()
        if not isinstance(entries, list):
            return set()
        authorized = set()
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != {"scope_id", "actor_id"}
                    or not all(isinstance(value, str) and value.strip() for value in entry.values())):
                return set()
            authorized.add((entry["scope_id"], entry["actor_id"]))
        return authorized

    def authorized(self, actor) -> bool:
        return (self.environ.get("DARA_EVAL_FORMAL_ENABLED") == "1"
                and (actor.scope_id, actor.actor_id) in self._actors())

    def limit(self) -> int:
        value = self.environ.get("DARA_EVAL_FORMAL_MAX_RUNS", "2")
        if not re.fullmatch(r"(?:[1-9]|1[0-9]|20)", value):
            return 0
        return int(value)

    def _key_name(self):
        name = self.environ.get("DARA_EVAL_FORMAL_KEY_ENV")
        return name if name in _CREDENTIAL_NAMES else None

    def _packaged(self):
        try:
            return packaged_origin(self.repo_root) is not None
        except (OSError, ValueError, RuntimeError):
            return False

    def _setup(self) -> tuple[Path | None, str | None]:
        if self.environ.get("DARA_EVAL_FORMAL_ENABLED") != "1":
            return None, "正式评测未启用。"
        if not self._actors() or not self.limit():
            return None, "正式评测需要有效的账号白名单和总量上限。"
        name = self._key_name()
        if name is None or not self.environ.get(name, "").strip():
            return None, "服务端未配置正式评测模型。"
        root = _root(self.environ.get("DARA_EVAL_ROOT"))
        if root is None:
            return None, "服务端未配置正式评测工作目录。"
        if not _check_path(self.repo_root.joinpath(*_MODULE.split(".")).with_suffix(".py")):
            return None, "当前服务包缺少正式评测模块。"
        if not self._packaged() and _git() is None:
            return None, "服务端缺少记录正式评测版本所需的 Git。"
        runs = root / "runs"
        if os.path.lexists(runs) and not _check_path(runs, directory=True):
            return None, "正式评测运行目录不可用。"
        return root, None

    def _system_dir(self):
        value = self.environ.get("SYSTEMROOT") or self.environ.get("WINDIR")
        system = Path(value) if value else Path()
        return system / "System32" if system.is_absolute() else None

    def selected_dependencies(self, root, suite):
        """A desktop selection has its own registered inventory and per-run consent."""
        return self._dependency(root, suite, inputs="present", selected=True)

    def _dependency(self, root: Path, suite: str, *, inputs=None, selected=False) -> tuple[dict[str, str], str | None]:
        if suite in SAMPLES:
            spec = SAMPLES[suite]
            if spec.blocked or not spec.calls:
                return {}, spec.blocked or "此项仅支持材料检查。"
            if not _check_path(self.repo_root.joinpath(*_SAMPLE_MODULE.split(".")).with_suffix(".py")):
                return {}, "当前安装包缺少评测入口。"
            if (inputs or check_files(root / "official" / suite, spec)) != "present":
                return {}, "需授权的 GAIA 验证集题目。" if suite == "gaia" else "服务端缺少该任务的输入材料。"
            if not selected and suite in PERSONAL and self._key_name() != "OPENAI_OFFICIAL_KEY":
                return {}, "此样本需要在服务端明确配置指定模型的评测凭据。"
            if selected and suite == "datascibench":
                return self._datasci_grader(), None
            if suite == "gaia2-cli":
                native = self.environ.get("DARA_EVAL_GAIA2_PYTHON", "")
                clock = Path(self.environ.get("DARA_EVAL_GAIA2_CLOCK", ""))
                if (not native.startswith("/") or ".." in PurePosixPath(native).parts
                        or not clock.is_absolute() or not _check_path(clock)
                        or (os.name != "nt" and not os.access(native, os.X_OK))
                        or (os.name == "nt" and not shutil.which("wsl.exe"))):
                    return {}, "需设置 Gaia2 隔离环境及场景时钟。"
                return {"DARA_EVAL_GAIA2_PYTHON": native, "DARA_EVAL_GAIA2_CLOCK": str(clock)}, None
            if spec.runtime:
                variable = "DARA_EVAL_" + spec.runtime
                runtime = Path(self.environ.get(variable, ""))
                if not runtime.is_absolute() or not _check_path(runtime) or not os.access(runtime, os.X_OK):
                    return {}, "需要为此模拟器指定可执行的运行环境。"
                return {variable: str(runtime)}, None
            return {}, None
        if suite == "appworld":
            value = self.environ.get("DARA_APPWORLD_PYTHON", "")
            python = PurePosixPath(value)
            if python.root != "/" or ".." in python.parts or not python.name:
                return {}, "服务端未配置 AppWorld Python 环境。"
            if os.name == "nt":
                system = self._system_dir()
                if (system is None or not (system / "wsl.exe").is_file()
                        or any(not re.fullmatch(r"[A-Za-z]:", path.drive) for path in (self.repo_root, root))):
                    return {}, "当前节点缺少 AppWorld 所需的 WSL 或本地驱动器。"
            elif not Path(value).is_file() or not os.access(value, os.X_OK):
                return {}, "AppWorld Python 环境不可用。"
            if selected:
                inputs = {name: self.environ.get(name, "") for name in
                          ("DARA_EVAL_APPWORLD_GRADER", "DARA_EVAL_APPWORLD_GRADER_SHA256")}
                manifest = Path(inputs["DARA_EVAL_APPWORLD_GRADER"])
                if (not manifest.is_absolute() or not _check_path(manifest)
                        or not re.fullmatch("[a-f0-9]{64}", inputs["DARA_EVAL_APPWORLD_GRADER_SHA256"])):
                    return {}, "需配置 AppWorld 评分清单。"
                return {"DARA_APPWORLD_PYTHON": value, **inputs}, None
            paths = ("appworld/data/datasets/train.txt", "appworld/data/tasks/82e2fac_1/specs.json")
            if not all(_check_path(root / relative) for relative in paths):
                return {}, "服务端缺少固定 AppWorld 评测数据。"
            return {"DARA_APPWORLD_PYTHON": value}, None

        if selected:
            from environments.benchmarks.harness_product.local_sheet import grading_options

            return grading_options(self.environ), None
        value = self.environ.get("DARA_EVAL_SOFFICE", "")
        office = _office(value) if Path(value).is_absolute() else None
        if office is None:
            return {}, "服务端未配置表格评分所需的 LibreOffice。"
        if sys.platform.startswith("linux"):
            try:
                office = office.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                return {}, "无法解析表格评分所需的 LibreOffice 程序路径。"
            if _office(str(office)) is None:
                return {}, "表格评分所需的 LibreOffice 程序不可用。"
            python = office.with_name("python")
            if not python.is_file() or not os.access(python, os.X_OK):
                return {}, "LibreOffice 程序目录缺少可执行的 UNO Python。"
        paths = ("spreadsheet/case.json", "spreadsheet/input.xlsx", "spreadsheet/verified.zip",
                 "sheet-grader/evaluation/evaluation.py", "sheet-grader/evaluation/recalc.py",
                 "sheet-grader/evaluation/open_spreadsheet.py", "sheet-grader/evaluation/root_failures.py",
                 "sheet-grader/evaluation/datatables.py", "sheet-grader/harbor/oracle/apply_edits.py")
        if not all(_check_path(root / relative) for relative in paths):
            return {}, "服务端缺少固定表格样例或上游评分素材。"
        return {"DARA_EVAL_SOFFICE": str(office)}, None

    def _csv_grader(self) -> dict[str, str] | None:
        """Only the independent comparison process uses this optional interpreter."""
        python = self.environ.get("DARA_METRIC_PYTHON")
        if python:
            path = Path(python)
            if path.is_absolute() and _check_path(path) and os.access(path, os.X_OK):
                return {"DARA_METRIC_PYTHON": python}
            return None
        return {} if all(find_spec(name) for name in ("numpy", "pandas", "scipy")) else None

    def _datasci_grader(self) -> dict[str, str]:
        if not self.environ.get("DARA_EVAL_DATASCI_RUNTIME"):
            return {}
        from environments.benchmarks.harness_product.isolated_datasci import RUNTIME_ENV, wsl_launcher

        return {RUNTIME_ENV: self.environ[RUNTIME_ENV]} if wsl_launcher(self.environ) else {}

    def configured(self) -> bool:
        root, problem = self._setup()
        return problem is None and any(self._dependency(root, suite)[1] is None for suite in (*FORMAL_SUITES, *SAMPLES))

    def catalog(self, actor) -> dict:
        if self.environ.get("DARA_EVAL_FORMAL_ENABLED") != "1" or self.authorized(actor):
            root, reason = self._setup()
        else:
            root, reason = None, "此账号未获正式评测授权。"
        cards = []
        for suite, (task, label, description, _) in _SPECS.items():
            problem = reason or self._dependency(root, suite)[1]
            cards.append(dict(id=suite, task=task, label=label, description=description,
                              available=problem is None, reason=problem))
        benchmarks = [dict(card, group="data" if card["id"] == "sheet" else "action",
                           mode="graded", assessment_kind="task", inputs="present" if card["available"] else "unknown",
                           max_model_calls=_MAX_MODEL_CALLS) for card in cards]
        isolated = not reason and bool(self._datasci_grader())
        for suite, spec in SAMPLES.items():
            inputs = "unknown" if reason else check_files(root / "official" / suite, spec)
            problem = reason or self._dependency(root, suite, inputs=inputs)[1]
            mode = "inspect" if spec.blocked or not spec.calls else ("graded" if suite == "dabstep" else "sample")
            replay = suite == "spider2" and not reason and spider_replay_available(root / "official" / suite)
            kind = assessment_kind(suite, isolated_datasci=isolated, replay=replay)
            description = spec.description
            if suite == "agenticdatabench" and not problem and self._csv_grader() is None:
                kind, description = "pending", "可生成 CSV。服务端需配置独立表格评分环境。"
            benchmarks.append(dict(id=suite, group=spec.group, label=spec.label, task=spec.task,
                                   description=description, available=problem is None, reason=problem,
                                   mode=mode, inputs=input_scope(suite, inputs, replay=replay), max_model_calls=spec.calls,
                                   assessment_kind=kind))
        enabled = any(card["available"] for card in benchmarks)
        return dict(enabled=enabled, benchmarks=benchmarks, reason=reason or (None if enabled else "正式评测依赖尚未就绪。"),
                    mode="formal", model=_MODEL, reasoning_effort=FORMAL_EFFORT,
                    max_model_calls=_MAX_MODEL_CALLS, cards=cards)

    def _child_environment(self, home, dependencies):
        env = {name: self.environ[name] for name in _OS_VARIABLES if name in self.environ}
        system = self._system_dir()
        env.update(dependencies, PATH=str(system) if os.name == "nt" and system else os.defpath,
                   HOME=home, USERPROFILE=home, TEMP=home, TMP=home, TMPDIR=home,
                   PYTHONPATH=os.pathsep.join(map(str, (self.repo_root / "src", self.repo_root))),
                   PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        return env

    async def _invoke(self, root, output, stage, args, env, solve_key=None):
        if os.name == "posix" and stage == "grade":
            env = env | {"DARA_EVAL_MANAGED_GRADE": "1"}
        module = _MODULE
        if len(args) > 1 and args[1] in SAMPLES:
            module = _SAMPLE_MODULE if stage == "solve" else _GRADE_MODULE
        if stage != "solve" and solve_key is not None:
            raise ValueError("a grade must not inherit model access")
        process_env = env
        if solve_key is not None:
            key = "OPENAI_OFFICIAL_KEY" if module == _SAMPLE_MODULE and args[1] in PERSONAL else "OPENAI_API_KEY"
            process_env = env | {key: solve_key}
            if key == "OPENAI_OFFICIAL_KEY":
                process_env["DARA_EVAL_FORMAL_KEY_ENV"] = key
        start = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-m", module, "--root", str(root), "--output", str(output), stage, *args,
            cwd=self.repo_root, env=process_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.name == "nt" else 0,
        ))
        try:
            async with asyncio.timeout(_TIMEOUT):
                child = await asyncio.shield(start)
                return await child.wait()
        except (TimeoutError, asyncio.CancelledError):
            try:
                child = await asyncio.shield(start)
            except OSError:
                pass
            else:
                # The cleanup helper uses this environment for Windows taskkill.
                await _stop(child, env)
            raise

    async def _assess(self, root, output, suite, result, case_id=None, *, selected_dependencies=None):
        result["assessment"] = pending(suite)
        if suite not in GRADERS:
            return
        assessment = output / "assessment.json"
        if os.path.lexists(assessment):
            raise ValueError("assessment predates grade")
        binding = _trial_digest(output)
        run_sha = None
        if case_id is not None:
            info = _document(_read(output / "sample.json", _JSON_LIMIT))
            run_sha = _bind_run(output, info, {}, SAMPLES[suite].calls, required=True)
        dependencies = {}
        if suite == "datascibench":
            available = self._datasci_grader()
            if selected_dependencies is not None:
                available = {name: value for name, value in available.items()
                             if selected_dependencies.get(name) == value}
            if not available:
                return
            dependencies.update(available)
        if suite == "agenticdatabench":
            grader = self._csv_grader()
            if grader is None:
                result["assessment"]["detail"] = "已保留 CSV，服务端需配置独立表格评分环境。"
                return
            dependencies.update(grader)
        if suite == "memoryagentbench":
            python = self.environ.get("DARA_EVAL_MAB_PYTHON")
            if python and Path(python).is_absolute() and _check_path(Path(python)):
                dependencies["DARA_EVAL_MAB_PYTHON"] = python
        with TemporaryDirectory(prefix=".formal-grade-", dir=output.parent, ignore_cleanup_errors=True) as home:
            env = self._child_environment(home, dependencies)
            args = ("--suite", suite) + ((f"--case-id={case_id}",) if case_id else ())
            code = await self._invoke(root, output, "grade", args, env)
        declared = None
        if suite == "agenticdatabench":
            declared = _document(_read(output / "sample.json", _JSON_LIMIT)).get("evidence")
        artifact = output / "sample" / _sample_artifact(suite, result["task"], declared=declared)
        payload = _read(artifact, _ARTIFACT_LIMIT)
        if sha256(payload).hexdigest() != result["submission_sha256"]:
            raise ValueError("sample changed during grade")
        if code:
            result["assessment"]["detail"] = "独立评分环境未完成核验，已保留交付结果。"
            return
        report = _document(_read(assessment, _JSON_LIMIT))
        if binding != _trial_digest(output) or report.pop("trial_sha256", None) != binding:
            raise ValueError("assessment does not match this run")
        if run_sha is not None and sha256(_read(output / "run.json", _JSON_LIMIT)).hexdigest() != run_sha:
            raise ValueError("sample run changed during grade")
        if suite == "agenticdatabench":
            scores = report.get("csv_scores")
            if declared == "product/tables.json":
                tables = _document(payload).get("tables")
                if (not isinstance(tables, list) or not 2 <= len(tables) <= 4
                        or not isinstance(scores, list) or len(scores) != len(tables)):
                    raise ValueError("incomplete CSV assessment")
            # Legacy output.csv receipts carry only a boolean verdict.
            elif "csv_scores" in report and (not isinstance(scores, list) or len(scores) != 1):
                raise ValueError("incomplete CSV assessment")
        project(result, report)

    async def run(self, suite: str, actor, *, features=None) -> tuple[str, str | None, dict]:
        if suite not in _SPECS and suite not in SAMPLES:
            raise ValueError("未登记的正式评测项目。")
        result = _receipt(suite)
        if suite in SAMPLES:
            result["mode"] = "graded" if suite == "dabstep" else "sample"
        if not self.authorized(actor):
            return "failed", "此账号未获正式评测授权。", result
        root, reason = self._setup()
        if reason:
            return "failed", reason, result
        dependencies, reason = self._dependency(root, suite)
        if reason:
            return "failed", reason, result

        async def key_at_dispatch():
            if not self.authorized(actor):
                raise PermissionError
            name = self._key_name()
            return self.environ.get(name, "").strip() if name else ""

        return await self._execute(result, root, None, dependencies, key_at_dispatch, features)

    async def run_selected(self, suite, case_id, root, output, dependencies, key_at_dispatch, *, features):
        """Internal desktop call on an approved private snapshot, never an HTTP-selected ID."""
        from .evaluation_profile import validate_solver

        result = _receipt(suite)
        dependencies = dict(dependencies)
        model, effort = validate_solver(dependencies.pop("DARA_EVAL_DESKTOP_MODEL", _MODEL),
                                        dependencies.pop("DARA_EVAL_DESKTOP_EFFORT", FORMAL_EFFORT))
        result.update(model=model, reasoning_effort=effort)
        result.update(task=checked_case_id(suite, case_id),
                      mode="sample" if suite in SAMPLES and suite != "dabstep" else "graded")
        if suite == "sheet":
            result["denominator"] = 0
        relay = dependencies.pop("DARA_EVAL_DESKTOP_RELAY", None)
        return await self._execute(result, root, output, dependencies, key_at_dispatch, features, case_id, relay)

    async def _execute(self, result, root, output, dependencies, key_at_dispatch, features, case_id=None, relay=None):
        from .evaluation_profile import product_environment

        suite, phase = result["suite"], "求解"
        extra = (f"--case-id={case_id}",) if case_id else ()
        settings = dict(DARA_EVAL_DESKTOP_MODEL=result["model"],
                        DARA_EVAL_DESKTOP_EFFORT=result["reasoning_effort"]) if case_id else {}
        try:
            runs = output.parent if output is not None else root / "runs"
            runs.mkdir(mode=0o700, exist_ok=True)
            if not _check_path(runs, directory=True):
                raise ValueError("invalid formal evaluation runs directory")
            output = output or runs / f"formal-{uuid4().hex}"
            if os.path.lexists(output):
                raise ValueError("formal evaluation output already exists")
            with TemporaryDirectory(prefix=".formal-solve-", dir=runs, ignore_cleanup_errors=True) as home:
                git = _git()
                if git is None and not self._packaged():
                    return "failed", "服务端缺少记录正式评测版本所需的 Git。", result
                solve_dependencies = {} if case_id is not None and suite in {"sheet", "datascibench"} else dependencies
                env = self._child_environment(home, solve_dependencies | ({"DARA_EVAL_GIT": str(git)} if git else {}))
                await asyncio.sleep(0)
                env.update(product_environment(features))
                env.update(settings)
                if relay:
                    env["DARA_EVAL_DESKTOP_RELAY"] = relay
                try:
                    key = await key_at_dispatch()
                except PermissionError:
                    return "failed", "此账号的正式评测授权已撤销。", result
                if not key:
                    return "failed", "服务端未配置正式评测模型。", result
                args = ("--suite", suite, "--formal-gpt", *extra)
                success = await self._invoke(root, output, "solve", args, env, key)
                del key
            if success:
                _recover_attempts(output, suite, result, case_id)
                return "failed", "正式评测求解失败，未评分。", result
            if suite in SAMPLES:
                status, problem, result = _sample_receipt(output, suite, result, case_id)
                if status == "completed" and suite != "dabstep":
                    phase = "评分"
                    await self._assess(root, output, suite, result, case_id,
                                       selected_dependencies=dependencies if case_id is not None else None)
                return status, problem, result
            summary, proof = _submission(output, suite, case_id, model=result["model"], effort=result["reasoning_effort"])
            result.update(proof)
            phase = "评分"
            if os.path.lexists(output / "grade.json"):
                raise ValueError("grade file predates the grading process")
            with TemporaryDirectory(prefix=".formal-grade-", dir=runs, ignore_cleanup_errors=True) as home:
                env = self._child_environment(home, dependencies)
                env.update(settings)
                args = ("--suite", suite, *extra) if case_id else ()
                if await self._invoke(root, output, "grade", args, env):
                    return "failed", "正式评测评分失败，未取得有效评分。", result
            if (_read(output / "summary.json", _JSON_LIMIT) != summary
                    or sha256(_read(output / _SPECS[suite][3], _ARTIFACT_LIMIT)).hexdigest()
                    != result["submission_sha256"]):
                raise ValueError("formal evaluation submission changed during grading")
            run_sha = _document(summary).get("run_sha256") if case_id is not None else None
            result.update(_grade(output, suite, result, case_id=case_id, run_sha256=run_sha))
            return "completed", None, result
        except TimeoutError:
            if output is not None:
                _recover_attempts(output, suite, result, case_id)
            return "timed_out", f"正式评测{phase}超时，未取得有效评分。", result
        except (OSError, ValueError, RuntimeError):
            if output is not None:
                _recover_attempts(output, suite, result, case_id)
            return "failed", f"正式评测{phase}回执不可用，未取得有效评分。", result
