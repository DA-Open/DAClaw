"""Run the fixed offline research workbench and project its receipt for the API."""

import asyncio
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
from tempfile import TemporaryDirectory, mkdtemp
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .evaluation_profile import FORMAL_MODEL


_CARDS = (
    ("data", "数据分析合成验证", "验证 DAComp-DA 产品轨的分析和交付链路。"),
    ("memory", "跨对话记忆验证", "通过五次新对话检查偏好确认、召回、修改和忘记。"),
    ("sheet", "Excel 跨表分析与重算", "用样例数值构造双表，核对项目分析与独立重算结果。"),
    ("events", "跨应用动态任务", "回放模拟日历，验证时钟推进、变更检测与站内通知去重。"),
    ("replan", "跨应用重规划", "回放模拟日历改期，验证待办与站内提醒的重排、冲突恢复和去重。"),
)
CARD_IDS = tuple(card[0] for card in _CARDS)
_MODULE = "environments.benchmarks.harness_product.workbench"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_OS_VARIABLES = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
_TIMEOUT = 150
_SUMMARY_LIMIT = 64 * 1024
_UNAVAILABLE = "服务端未配置离线验证目录。"
_NO_RUNNER = "当前服务包缺少离线验证执行模块。"
_NO_SPREADSHEET = "服务端尚未配置 Excel 样例和重算程序。"
_EXECUTION_ERROR = "离线验证执行失败，请稍后重试。"
_BAD_RECEIPT = "离线验证回执缺失或格式有误。"
_OFFICE_NAMES = frozenset({"soffice", "soffice.com"})


class EvaluationFailure(Exception):
    """An execution error safe to display to the requester."""


class EvaluationTimeout(EvaluationFailure):
    """The workbench exceeded its execution time limit."""


class _CaseReceipt(BaseModel):
    id: Literal["data", "memory", "sheet", "events", "replan"]
    status: Literal["delivered", "failed", "unsupported"]
    verified: Annotated[bool, Field(strict=True)]
    elapsed_ms: Annotated[int, Field(strict=True, ge=0, le=150_000)]
    model_calls: Annotated[int, Field(strict=True, ge=0, le=10_000)]
    tool_actions: Annotated[int, Field(strict=True, ge=0, le=10_000)]
    sha256: Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")] | None
    trace: Annotated[list[Annotated[str, Field(max_length=512)]], Field(max_length=24)]
    detail: Annotated[str, Field(max_length=1500)]


class _Receipt(BaseModel):
    denominator: Annotated[int, Field(strict=True, ge=1, le=2)]
    official_judge: Annotated[bool, Field(strict=True)]
    model: Literal["scripted"]
    cases: Annotated[list[_CaseReceipt], Field(min_length=1, max_length=2)]


def _root(value):
    if not value or not Path(value).is_absolute():
        return None
    try:
        path = Path(value).resolve(strict=True)
        return path if path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _office(value):
    if not value or Path(value).name.lower() not in _OFFICE_NAMES:
        return None
    if not Path(value).is_absolute():
        if value != Path(value).name:
            return None
        value = shutil.which(value)
        if not value:
            return None
    path = Path(value)
    if path.is_absolute() and path.name.lower() in _OFFICE_NAMES and path.is_file() and os.access(path, os.X_OK):
        return path
    return None


def _inside_file(root, path):
    try:
        return path.resolve(strict=True).is_relative_to(root) and path.is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _new_output(root):
    runs = root / "runs"
    runs.mkdir(mode=0o700, exist_ok=True)
    if runs.resolve(strict=True) != runs:
        raise OSError("evaluation output root must be a directory inside the configured root")
    return Path(mkdtemp(prefix="eval-", dir=runs))


def _redact_path(value, paths):
    for path in paths:
        value = value.replace(str(path), "[本地路径]").replace(path.as_posix(), "[本地路径]")
    return value


def _read_receipt(output, cases, paths):
    summary = output / "summary.json"
    if summary.resolve(strict=True) != summary or not stat.S_ISREG(summary.stat().st_mode):
        raise ValueError("invalid summary location")
    with summary.open("rb") as file:
        published = file.read(_SUMMARY_LIMIT + 1)
    if len(published) > _SUMMARY_LIMIT:
        raise ValueError("summary exceeds receipt size limit")
    receipt = _Receipt.model_validate_json(published)
    indexed = {case.id: case for case in receipt.cases}
    if (receipt.official_judge or receipt.denominator != len(cases)
            or len(receipt.cases) != len(cases) or indexed.keys() != set(cases)):
        raise ValueError("unexpected cases or scoring mode")
    for case in indexed.values():
        if case.verified and case.status != "delivered":
            raise ValueError("invalid case status")
        case.detail = _redact_path(case.detail, paths)
        case.trace = [_redact_path(line, paths) for line in case.trace]
    receipt.cases = [indexed[case] for case in cases]
    return receipt.model_dump()


async def _stop(child, env):
    if os.name != "nt":
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif child.returncode is None:
        # LibreOffice may be a descendant. Use the operating system's tree kill
        # before falling back to killing the Python workbench itself.
        system_root = env.get("SYSTEMROOT") or env.get("WINDIR")
        if system_root:
            command = Path(system_root) / "System32" / "taskkill.exe"
            try:
                terminator = await asyncio.create_subprocess_exec(
                    str(command), "/PID", str(child.pid), "/T", "/F", env=env,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(terminator.wait(), 3)
                except TimeoutError:
                    if terminator.returncode is None:
                        try:
                            terminator.kill()
                        except (ProcessLookupError, PermissionError):
                            pass
                    await terminator.wait()
            except OSError:
                pass
        try:
            await asyncio.wait_for(child.wait(), 1)
            return
        except TimeoutError:
            pass
        if child.returncode is None:
            try:
                child.kill()
            except (ProcessLookupError, PermissionError):
                # Windows can report access denied while an already-terminated child exits.
                pass
    await child.wait()


class EvaluationRunner:
    def __init__(self, *, repo_root=_REPO_ROOT):
        self.repo_root = repo_root.resolve()
        self.root = _root(os.environ.get("DARA_EVAL_ROOT"))
        self.office = _office(os.environ.get("DARA_EVAL_SOFFICE"))
        self.environment = {key: os.environ[key] for key in _OS_VARIABLES if key in os.environ}
        self.environment.update({
            "PYTHONPATH": os.pathsep.join(map(str, (self.repo_root / "src", self.repo_root))),
            "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1",
        })

    def catalog(self):
        reason = None
        if self.root is None or not self.root.is_dir():
            reason = _UNAVAILABLE
        elif not _inside_file(self.repo_root, self.repo_root.joinpath(*_MODULE.split(".")).with_suffix(".py")):
            reason = _NO_RUNNER
        sheet_ready = reason is None and self.office and self.office.is_file() and all(
            _inside_file(self.root, self.root / "spreadsheet" / filename)
            for filename in ("case.json", "input.xlsx")
        )
        cards = []
        for identifier, label, description in _CARDS:
            blocked = reason or (_NO_SPREADSHEET if identifier == "sheet" and not sheet_ready else None)
            cards.append(dict(id=identifier, label=label, description=description, available=blocked is None,
                              reason=blocked))
        return dict(enabled=reason is None, reason=reason, cards=cards, mode="offline_validation",
                    formal_model=FORMAL_MODEL)

    async def run(self, cases: list[str], *, features=None) -> dict:
        from .evaluation_profile import product_environment

        if not 1 <= len(cases) <= 2 or any(case not in CARD_IDS for case in cases) or len(set(cases)) != len(cases):
            raise EvaluationFailure("请选择一至两张不同的评测卡。")
        catalog = self.catalog()
        for card in catalog["cards"]:
            if card["id"] in cases and not card["available"]:
                raise EvaluationFailure(card["reason"])
        env = self.environment | product_environment(features)
        if "sheet" in cases:
            env["DARA_EVAL_SOFFICE"] = str(self.office)
        try:
            output = _new_output(self.root)
            with TemporaryDirectory(prefix=".eval-home-", dir=output.parent, ignore_cleanup_errors=True) as home:
                # Imported tools resolve a home directory even in an offline run.
                env.update(HOME=home, USERPROFILE=home, TMP=home, TEMP=home, TMPDIR=home)
                await self._execute(output, cases, env)
        except (OSError, RuntimeError):
            raise EvaluationFailure(_EXECUTION_ERROR) from None
        paths = tuple(path for path in (output, Path(home), self.root, self.repo_root, self.office) if path is not None)
        try:
            return _read_receipt(output, cases, paths)
        except (OSError, RuntimeError, ValueError):
            raise EvaluationFailure(_BAD_RECEIPT) from None

    async def _execute(self, output, cases, env):
        start = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-B", "-m", _MODULE, "run", "--root", str(self.root), "--output", str(output), "--cases", *cases,
            cwd=self.repo_root, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name != "nt",
        ))
        try:
            async with asyncio.timeout(_TIMEOUT):
                child = await asyncio.shield(start)
                returncode = await child.wait()
        except (TimeoutError, asyncio.CancelledError) as exc:
            try:
                child = await asyncio.shield(start)
            except OSError:
                pass
            else:
                await _stop(child, env)
            if isinstance(exc, TimeoutError):
                raise EvaluationTimeout("离线验证已超过 150 秒时限。") from None
            raise
        if returncode:
            raise EvaluationFailure(_EXECUTION_ERROR)
