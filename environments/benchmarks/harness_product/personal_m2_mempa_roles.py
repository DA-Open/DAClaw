"""Call accounting and isolated upstream protocol for MemPABench behaviour pilots."""

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx

from harness.runtime.models.base import ModelError


_CODE_SHA = "75c8047bbd973d39afdf2bf3f6d4dc196d184c0405a54900897d6ec07420411c"
_CODE_ROOT = "mempabench-45dea874cc5cf9dad4bec5646cd2456eaab5bc3a"
_NATIVE = Path(__file__).with_name("personal_m2_mempa_native.py")


MAX_PILOT_CALLS = 16


class RoleLimit(RuntimeError):
    """No remaining authorized request for this role."""


@dataclass
class CallBudget:
    total: int
    solver: int
    simulator: int
    judge: int
    diagnostic: bool = field(default=False, kw_only=True)
    accumulation: bool = field(default=False, kw_only=True)
    extended_session: bool = field(default=False, kw_only=True)
    _used: dict = field(default_factory=lambda: {"solver": 0, "simulator": 0, "judge": 0}, init=False)

    def __post_init__(self):
        ceiling = MAX_PILOT_CALLS if self.diagnostic is True else 8
        if self.extended_session and self.accumulation is not True:
            raise ValueError("extended sessions are only available for accumulation")
        if self.accumulation is True:
            if self.diagnostic is not True or self.judge != 0:
                raise ValueError("accumulation sessions cannot run a probe judge")
            ceiling = 48 if self.extended_session is True else 32
        if (any(type(value) is not int or value < 0 for value in (self.total, self.solver, self.simulator, self.judge))
                or (self.extended_session and max(self.solver, self.simulator) > 24)
                or self.total > ceiling or self.solver + self.simulator + self.judge > self.total or not self.solver):
            raise ValueError("role allocations must fit the existing model call limit")

    def remaining(self, role):
        return getattr(self, role) - self._used[role]

    def use(self, role, count=1):
        if count < 1 or self.remaining(role) < count:
            raise RoleLimit(role)
        self._used[role] += count

    def snapshot(self):
        return self._used.copy()


class MeteredSolver:
    def __init__(self, model, budget):
        self._adapter, self.budget = model, budget

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    async def next_step(self, context, *, max_output_tokens=None):
        try:
            self.budget.use("solver")
        except RoleLimit as exc:
            raise ModelError("MemPABench solver call allocation exhausted") from exc
        return await self._adapter.next_step(context, max_output_tokens=max_output_tokens)


def separate_models(solver, role, *, allow_same_backbone=False):
    if not isinstance(solver, str) or not isinstance(role, str) or not solver.strip() or not role.strip():
        raise ValueError("solver and role model identifiers are required")
    same = solver.rsplit("/", 1)[-1].casefold().strip() == role.rsplit("/", 1)[-1].casefold().strip()
    if same and not allow_same_backbone:
        raise ValueError("a distinct model is required unless same-backbone diagnostics were explicitly enabled")
    return "same_backbone_diagnostic" if same else "distinct_declared_models"


@dataclass(frozen=True)
class LoopbackSimulator:
    """One request to an operator-provided native simulator service per call."""

    base_url: str
    model: str

    def __post_init__(self):
        url = urlsplit(self.base_url)
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"} or url.port is None
                or url.username is not None or url.password is not None or url.query or url.fragment
                or url.path.rstrip("/") != "/v1" or not self.model.strip()):
            raise ValueError("the MemPABench simulator requires a declared model and explicit loopback /v1 endpoint")

    async def __call__(self, transcript):
        body = {"model": self.model, "transcript": [{"role": role, "text": text} for role, text in transcript]}
        try:
            async with httpx.AsyncClient(timeout=60, trust_env=False, follow_redirects=False) as client:
                async with client.stream("POST", self.base_url.rstrip("/") + "/mempa/user-turn", json=body) as response:
                    response.raise_for_status()
                    encoded = bytearray()
                    async for chunk in response.aiter_bytes():
                        encoded.extend(chunk)
                        if len(encoded) > 140_000:
                            raise ValueError("simulator response exceeds protocol limit")
        except httpx.HTTPError as exc:
            raise RuntimeError("native simulator could not be reached") from exc
        result = json.loads(encoded)
        if not isinstance(result, dict) or result.get("model") != self.model:
            raise ValueError("unbound simulator result")
        if set(result) == {"status", "model"} and result["status"] == "session_end":
            return None
        if (set(result) == {"status", "model", "raw"} and result["status"] == "turn"
                and isinstance(result["raw"], str)):
            return result["raw"]
        raise ValueError("invalid simulator result")


def _unpack_code(archive_path, work):
    path = Path(archive_path)
    if path.stat().st_size > 5_000_000 or sha256(path.read_bytes()).hexdigest() != _CODE_SHA:
        raise ValueError("MemPABench source archive hash mismatch")
    with ZipFile(path) as archive:
        for entry in archive.infolist():
            parts = PurePosixPath(entry.filename).parts
            if entry.is_dir() or len(parts) < 3 or parts[0] != _CODE_ROOT or parts[1] not in {
                "simulator", "judge", "harness", "pa", "data", "scripts", "configs", "state_server", "memory",
            }:
                continue
            if any(part in {".", ".."} or "\\" in part or ":" in part for part in parts):
                raise ValueError("invalid MemPABench source path")
            dest = work.joinpath(*parts[1:])
            dest.parent.mkdir(exist_ok=True, parents=True)
            with dest.open("xb") as stream:
                stream.write(archive.read(entry))


def native_call(source, operation, payload, *, timeout=30, python=None):
    """Execute only pinned source and pass no solver credentials to the process."""
    if operation not in ("project", "judge", "capabilities", "verify_evidence", "ix_menu", "ix_commit"):
        return {"status": "blocked", "reason": "invalid_role_materials"}
    request_json = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(request_json) > 200_000:
        raise ValueError("MemPABench role input exceeds the protocol limit")
    with TemporaryDirectory(prefix="dara-mempa-native-") as tmp:
        work = Path(tmp)
        _unpack_code(source, work)
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
        env.update(HOME=str(work), USERPROFILE=str(work), TMPDIR=str(work))
        try:
            executable = str(Path(python).resolve(strict=True)) if python else sys.executable
            command = [executable, "-I", "-B", str(_NATIVE), operation, str(work)]
            completed = subprocess.run(command, input=request_json, capture_output=True,
                                       timeout=timeout, env=env, cwd=work, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return {"status": "blocked", "reason": "native_role_unavailable"}
        if completed.returncode or len(completed.stdout) > 32_000:
            return {"status": "blocked", "reason": "native_role_protocol_failure"}
        try:
            result = json.loads(completed.stdout)
        except ValueError:
            result = None
        return result if isinstance(result, dict) else {"status": "blocked", "reason": "native_role_protocol_failure"}


def grade_behavior(source, submission, expected_sha256, private_metadata, *, model=None, endpoint=None,
                   budget=None, dry_run=False, allow_same_backbone=False, native_python=None):
    """Run upstream text and optional IX checks outside the solver, without an official aggregate."""
    result = {"official_score": None, "ix_selection": None, "behavior_score": None,
              "status": "unscored", "reason": "independent_judge_required"}
    if not dry_run and (model is None or endpoint is None or budget is None or not budget.remaining("judge")):
        return result
    transcript = Path(submission).resolve(strict=True)
    criteria = Path(private_metadata).resolve(strict=True)
    calls = 0
    if not dry_run:
        preflight = native_call(source, "capabilities", {}, python=native_python)
        if not preflight.get("imports", {}).get("judge_text", {}).get("available"):
            return result | {"reason": "upstream_dependencies_missing", "judge_calls": 0, "reserved_judge_calls": 0}
        # Reserve before starting the separate process. A lost receipt must not
        # let the caller reuse requests the judge might already have dispatched.
        calls = min(2, budget.remaining("judge"))
        try:
            with (transcript.parent / "behavior-judge-dispatch.json").open("x", encoding="utf-8") as stream:
                json.dump({"transcript_sha256": expected_sha256, "reserved_judge_calls": calls}, stream)
        except FileExistsError:
            return result | {"reason": "judge_already_dispatched", "judge_calls": 0, "reserved_judge_calls": 0}
        budget.use("judge", calls)
    request = {"submission": str(transcript), "sha256": expected_sha256,
               "private_metadata": str(criteria), "model": model,
               "endpoint": endpoint, "max_calls": calls, "dry_run": dry_run, "allow_same_backbone": allow_same_backbone}
    return (result | native_call(source, "judge", request, timeout=140 if calls else 30, python=native_python)
            | {"reserved_judge_calls": calls})
