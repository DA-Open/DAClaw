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
from .research_benchmarks import PERSONAL, SAMPLES, check_files, input_scope, spider_replay_available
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


def _same_task(document: dict, suite: str) -> bool:
    return (document.get("suite") == suite and document.get("task") == _SPECS[suite][0]
            and type(document.get("denominator")) is int and document["denominator"] == 1)


def _receipt(suite: str) -> dict:
    task = SAMPLES[suite].task if suite in SAMPLES else _SPECS[suite][0]
    return dict(suite=suite, task=task, model=_MODEL, reasoning_effort=FORMAL_EFFORT, denominator=1, model_calls=None,
                elapsed_seconds=None, submission_sha256=None, grading="ungraded", judge=None,
                official_environment=None, recalc_method=None)


def _project_build(meta: dict, result: dict) -> None:
    # Only project a version and short commit, never Git paths or operator details.
    version, sha = meta.get("candidate_version"), meta.get("commit")
    if (isinstance(version, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}", version)
            and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
            and (meta.get("source") == "packaged_snapshot" or type(meta.get("tracked_harness_dirty")) is bool)):
        result["build"] = dict(version=version, revision=sha[:12],
                               modified=bool(meta.get("tracked_harness_dirty") or meta.get("untracked_harness_sha256")))


def _bind_run(output, info, result, limit):
    if "run_sha256" not in info:
        return  # Legacy receipts have no provable build.
    payload = _read(output / "run.json", _JSON_LIMIT)
    meta = _document(payload)
    if (sha256(payload).hexdigest() != info["run_sha256"] or meta.get("max_calls") != limit
            or any(meta.get(k) != info.get(k) for k in ("suite", "task", "model", "reasoning_effort"))):
        raise ValueError("submission belongs to a different run configuration")
    _project_build(meta, result)


def _submission(output: Path, suite: str) -> tuple[bytes, dict]:
    payload = _read(output / "summary.json", _JSON_LIMIT)
    summary = _document(payload)
    calls, elapsed, steps = summary.get("model_calls"), summary.get("elapsed_sec"), summary.get("steps")
    submission_hash = sha256(_read(output / _SPECS[suite][3], _ARTIFACT_LIMIT)).hexdigest()
    if (not _same_task(summary, suite) or summary.get("model") != _MODEL
            or summary.get("reasoning_effort") != FORMAL_EFFORT or summary.get("status") != "submitted"
            or type(calls) is not int or not 1 <= calls <= _MAX_MODEL_CALLS
            or type(elapsed) not in (float, int) or not 0 <= elapsed <= _TIMEOUT
            or not isinstance(steps, list) or len(steps) != calls
            or any(not isinstance(step, dict) or step.get("status") != "delivered"
                   or type(step.get("adapter_calls")) is not int or step["adapter_calls"] != 1 for step in steps)
            or "score" not in summary or summary["score"] is not None
            or summary.get("submission_sha256") != submission_hash):
        raise ValueError("invalid formal evaluation submission receipt")
    result = dict(model_calls=calls, elapsed_seconds=elapsed, submission_sha256=submission_hash)
    _bind_run(output, summary, result, _MAX_MODEL_CALLS)
    return payload, result


def _grade(output: Path, suite: str, result: dict) -> dict:
    grade = _document(_read(output / "grade.json", _JSON_LIMIT))
    passed = grade.get("passed")
    if (not _same_task(grade, suite) or type(passed) is not bool or grade.get("leaderboard") is not False
            or grade.get("graded", True) is not True or grade.get("submission_sha256") != result["submission_sha256"]):
        raise ValueError("invalid formal evaluation grade")
    projection = {"grading": "passed" if passed else "failed"}
    if suite == "appworld":
        criteria, count = grade.get("criteria"), grade.get("passed_criteria")
        if (grade.get("judge") != _APPWORLD_JUDGE or type(criteria) is not int or type(count) is not int
                or not 1 <= criteria <= 1_000 or not 0 <= count <= criteria or passed and count != criteria):
            raise ValueError("invalid AppWorld grade")
        return projection | {"judge": _APPWORLD_JUDGE}

    method = grade.get("recalc_method")
    if (grade.get("judge") != _SHEET_JUDGE or grade.get("graded") is not True
            or grade.get("grader_commit") != _SHEET_GRADER or grade.get("official_environment") is not False
            or method not in ("upstream host --convert-to", "upstream LibreOffice UNO")):
        raise ValueError("invalid spreadsheet grade")
    return projection | {"judge": _SHEET_JUDGE, "official_environment": False, "recalc_method": method}


def _sample_artifact(suite):
    return {
        "longmemeval": "hypotheses.jsonl", "memoryagentbench": "hypotheses.jsonl",
        "agenticdatabench": "product/output.csv", "dacomp-da": "product/report.md",
        "miulife": "run.json", "gaia2-cli": "run.json", "tau2": "native/tau2-text.json",
        "halo": "native/run.json", "pare": "native/run.json", "dabstep": f"case-{SAMPLES['dabstep'].task}.json",
    }.get(suite, "result.json" if suite in PERSONAL else "product-evidence.json")


def _recover_attempts(output, suite, result):
    """Recover bounded usage only. An interrupted solver cannot attest a submission."""
    if result["model_calls"] is not None:
        return
    limit = SAMPLES[suite].calls if suite in SAMPLES else _MAX_MODEL_CALLS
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
    if str(record.get("case")) != SAMPLES[suite].task or (not miu and record.get("suite") != suite):
        return
    calls = record.get("model_calls" if miu else "adapter_calls")
    if type(calls) is int and 1 <= calls <= SAMPLES[suite].calls:
        result["model_calls"] = calls


def _trial_digest(output):
    # Even identical submissions from separate attempts must not share a verdict.
    return sha256(output.name.encode() + b"\0" + _read(output / "sample.json", _JSON_LIMIT)).hexdigest()


def _check_proactive_evidence(output, suite, receipt):
    rows = receipt.get("trials")
    if (receipt.get("dataset") != suite or receipt.get("case") != SAMPLES[suite].task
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
        path = Path("environment") / f"{SAMPLES[suite].task}_run_1.json"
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


def _sample_receipt(output, suite, result):
    spec = SAMPLES[suite]
    info = _document(_read(output / "sample.json", _JSON_LIMIT))
    calls, elapsed = info.get("model_calls"), info.get("elapsed_seconds")
    if (any(info.get(k) != result[k] for k in ("suite", "task", "model", "reasoning_effort"))
            or type(info.get("denominator")) is not int or info["denominator"] != 1
            or type(calls) is not int or not 1 <= calls <= spec.calls
            or type(elapsed) not in (float, int) or not 0 <= elapsed <= _TIMEOUT
            or type(info.get("verified")) is not bool):
        raise ValueError("invalid sample receipt")
    result.update(model_calls=calls, elapsed_seconds=elapsed)
    _bind_run(output, info, result, spec.calls)
    if type(info.get("product_worker")) is bool:
        result["product_worker"] = info["product_worker"]
    if not info["verified"]:
        reason = info.get("failure_code")
        return "failed", FAILURES.get(reason if isinstance(reason, str) else "", "此题未通过执行核验，未计分。"), result
    name = info.get("evidence")
    if name != _sample_artifact(suite):
        raise ValueError("invalid sample evidence")
    evidence = _read(output / "sample" / name, _ARTIFACT_LIMIT)
    fingerprint = sha256(evidence).hexdigest()
    if info.get("submission_sha256") != fingerprint:
        raise ValueError("sample digest mismatch")
    if suite in ("pare", "halo"):
        _check_proactive_evidence(output, suite, _document(evidence))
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
        if (self.repo_root / ".git").exists():
            return False
        try:
            marker = self.repo_root / "benchmark-revision.txt"
            return _check_path(marker) and bool(re.fullmatch(r"[a-f0-9]{40}", marker.read_text("ascii").strip()))
        except (OSError, UnicodeError):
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

    def _dependency(self, root: Path, suite: str, *, inputs=None) -> tuple[dict[str, str], str | None]:
        if suite in SAMPLES:
            spec = SAMPLES[suite]
            if spec.blocked or not spec.calls:
                return {}, spec.blocked or "此项仅支持材料检查。"
            if not _check_path(self.repo_root.joinpath(*_SAMPLE_MODULE.split(".")).with_suffix(".py")):
                return {}, "当前安装包缺少评测入口。"
            if (inputs or check_files(root / "official" / suite, spec)) != "present":
                return {}, "需授权的 GAIA 验证集题目。" if suite == "gaia" else "服务端缺少该任务的输入材料。"
            if suite in PERSONAL and self._key_name() != "OPENAI_OFFICIAL_KEY":
                return {}, "此样本需要在服务端明确配置指定模型的评测凭据。"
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
            paths = ("appworld/data/datasets/train.txt", "appworld/data/tasks/82e2fac_1/specs.json")
            if not all(_check_path(root / relative) for relative in paths):
                return {}, "服务端缺少固定 AppWorld 评测数据。"
            return {"DARA_APPWORLD_PYTHON": value}, None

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
        isolated = not reason and self.environ.get("DARA_EVAL_DATASCI_RUNTIME") == "wsl-ubuntu-docker"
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
                   PYTHONNOUSERSITE="1", PYTHONUTF8="1")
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

    async def _assess(self, root, output, suite, result):
        result["assessment"] = pending(suite)
        if suite not in GRADERS:
            return
        assessment = output / "assessment.json"
        if os.path.lexists(assessment):
            raise ValueError("assessment predates grade")
        binding = _trial_digest(output)
        dependencies = {}
        if suite == "datascibench" and self.environ.get("DARA_EVAL_DATASCI_RUNTIME") == "wsl-ubuntu-docker":
            dependencies["DARA_EVAL_DATASCI_RUNTIME"] = "wsl-ubuntu-docker"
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
            code = await self._invoke(root, output, "grade", ("--suite", suite), env)
        artifact = output / "sample" / _sample_artifact(suite)
        if sha256(_read(artifact, _ARTIFACT_LIMIT)).hexdigest() != result["submission_sha256"]:
            raise ValueError("sample changed during grade")
        if code:
            result["assessment"]["detail"] = "独立评分环境未完成核验，已保留交付结果。"
            return
        report = _document(_read(assessment, _JSON_LIMIT))
        if binding != _trial_digest(output) or report.pop("trial_sha256", None) != binding:
            raise ValueError("assessment does not match this run")
        project(result, report)

    async def run(self, suite: str, actor, *, features=None) -> tuple[str, str | None, dict]:
        from .evaluation_profile import product_environment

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

        phase = "求解"
        output = None
        try:
            runs = root / "runs"
            runs.mkdir(mode=0o700, exist_ok=True)
            if not _check_path(runs, directory=True):
                raise ValueError("invalid formal evaluation runs directory")
            output = runs / f"formal-{uuid4().hex}"
            if os.path.lexists(output):
                raise ValueError("formal evaluation output already exists")
            with TemporaryDirectory(prefix=".formal-solve-", dir=runs, ignore_cleanup_errors=True) as home:
                git = _git()
                if git is None and not self._packaged():
                    return "failed", "服务端缺少记录正式评测版本所需的 Git。", result
                env = self._child_environment(home, dependencies | ({"DARA_EVAL_GIT": str(git)} if git else {}))
                await asyncio.sleep(0)
                # Consult policy again at the last point before loading and using the credential.
                name = self._key_name()
                if not self.authorized(actor):
                    return "failed", "此账号的正式评测授权已撤销。", result
                env.update(product_environment(features))
                key = self.environ.get(name, "").strip() if name else ""
                if not key:
                    return "failed", "服务端未配置正式评测模型。", result
                success = await self._invoke(root, output, "solve", ("--suite", suite, "--formal-gpt"), env, key)
                del key
            if success:
                _recover_attempts(output, suite, result)
                return "failed", "正式评测求解失败，未评分。", result
            if suite in SAMPLES:
                status, problem, result = _sample_receipt(output, suite, result)
                if status == "completed" and suite != "dabstep":
                    phase = "评分"
                    await self._assess(root, output, suite, result)
                return status, problem, result
            summary, proof = _submission(output, suite)
            result.update(proof)
            phase = "评分"
            if os.path.lexists(output / "grade.json"):
                raise ValueError("grade file predates the grading process")
            with TemporaryDirectory(prefix=".formal-grade-", dir=runs, ignore_cleanup_errors=True) as home:
                env = self._child_environment(home, dependencies)
                if await self._invoke(root, output, "grade", (), env):
                    return "failed", "正式评测评分失败，未取得有效评分。", result
            if (_read(output / "summary.json", _JSON_LIMIT) != summary
                    or sha256(_read(output / _SPECS[suite][3], _ARTIFACT_LIMIT)).hexdigest()
                    != result["submission_sha256"]):
                raise ValueError("formal evaluation submission changed during grading")
            result.update(_grade(output, suite, result))
            return "completed", None, result
        except TimeoutError:
            if output is not None:
                _recover_attempts(output, suite, result)
            return "timed_out", f"正式评测{phase}超时，未取得有效评分。", result
        except (OSError, ValueError, RuntimeError):
            if output is not None:
                _recover_attempts(output, suite, result)
            return "failed", f"正式评测{phase}回执不可用，未取得有效评分。", result
