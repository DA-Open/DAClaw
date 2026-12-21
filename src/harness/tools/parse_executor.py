"""Daemon-side parser for the fixed operations used by the Worker."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import struct
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from ..agents import AgentRegistry
from ..app import _read_features, main_role_whitelist, load_policy_file, user_grants
from ..fixed_job_recipe import FixedJobPlan
from ..config import HarnessConfig
from ..contracts import Actor, ActionStatus, AgentRole, HarnessError, RunLane, TaskStatus, utcnow
from ..personal.analysis_types import BaselineBody
from ..capabilities.analysis import VERSIONED_ANALYSIS
from ..personal.dataset_versions import DatasetVersions
from ..personal.transform import TransformService
from ..personal.transform_types import FIXED_JOB_CAPABILITY, TransformArguments
from ..results.artifacts import FileArtifactStore
from ..results.checkers.analysis_evidence import CsvOutputSchema
from ..tasks.proactive_controller import ProactiveController, active, resources_allowed
from ..storage.postgres import PgRepositories
from .transform_transfer import send_output
from .local_process import LocalProcessTerminated
from .parse_client import MAX_REPLY_BYTES, MAX_REQUEST_BYTES, parser_image, parser_ready, parser_socket
from .policy import WhitelistPolicy
from .sql_container import PARSER_MEMORY_MIB, _control, _mount, recover_parser_job, run_prepared_container

ROOTS = {"/data": Path("/data"), "/state/versions": Path("/state/versions")}
INPUT_BYTES = 500 * 1024 * 1024
REQUEST_BYTES = 1024 * 1024 * 1024
UID = 10000
STAGING_ROOT = Path("/state/parse-staging")
_STAGE_DIRECTORY = re.compile(r"parse-([a-f0-9]{32})")
_STAGE_OWNER = ".daraos-parser-owner"
_SQL_TIMEOUT = 120
_RECOVERY_WINDOW = _SQL_TIMEOUT
_RECOVERY_INTERVAL = 2


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CatalogItem(_Input):
    path: str
    kind: str
    primary: str
    tables: dict[str, str] | None


class Connect(_Input):
    path: str
    kind: str
    name: str
    catalog: list[dict] = Field(max_length=128)
    registration: dict | None
    prepare: bool = Field(default=False, strict=True)
    isolate_network: bool


class Query(_Input):
    sources: list[CatalogItem] = Field(min_length=1, max_length=128)
    statements: list[str] = Field(min_length=1, max_length=128)
    preview: int | None
    rows: int | None
    digests: dict[str, str]
    series_columns: bool = False
    full_csv: bool = Field(default=False, strict=True)
    quality_review: bool = Field(default=False, strict=True)
    stack_schema: CsvOutputSchema | None = None
    science: dict | None = None
    isolate_network: bool


class Profile(_Input):
    path: str


class TransformSource(_Input):
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=1)


class Transform(_Input):
    pipeline: TransformArguments
    inputs: dict[str, TransformSource] = Field(min_length=1, max_length=12)
    fixed_job: FixedJobPlan | None = None


_PAYLOADS = {"connect": Connect, "query": Query, "profile": Profile, "transform": Transform}


class Request(_Input):
    operation: Literal["connect", "query", "profile", "transform"]
    scope_id: str = Field(min_length=1, max_length=256)
    task_id: str = Field(min_length=1, max_length=256)
    attempt_id: str = Field(min_length=1, max_length=256)
    action_id: str | None
    payload: dict


def _paths(operation, request):
    if operation == "profile":
        return [request["path"]]
    if operation == "connect":
        return [request["path"], *(item["path"] for item in request["catalog"])]
    if operation == "transform":
        return [item["path"] for item in request["inputs"].values()]
    return [item["path"] for item in request["sources"]]


def _relative(raw, roots):
    path = PurePosixPath(raw)
    if not path.is_absolute() or ".." in path.parts or str(path) != raw:
        raise ValueError("parser needs a canonical registered file path")
    for prefix, root in roots.items():
        if path.is_relative_to(prefix) and path != prefix:
            return root, path.relative_to(prefix)
    raise ValueError("parser only accepts files under deployment data roots")


def _open_directory(path, *, dir_fd=None):
    return os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=dir_fd)


@contextmanager
def staging_lock(path):
    from fcntl import LOCK_EX, LOCK_NB, flock

    directory = _open_directory(path)
    try:
        try:
            flock(directory, LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another parser executor already owns this staging root") from exc
        yield directory
    finally:
        os.close(directory)


def _owns_stage(directory, name, owner):
    expected = owner.encode("ascii")
    try:
        with ExitStack() as stack:
            folder = _open_directory(name, dir_fd=directory)
            stack.callback(os.close, folder)
            marker = os.open(_STAGE_OWNER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            stack.callback(os.close, marker)
            return stat.S_ISREG(os.fstat(marker).st_mode) and os.read(marker, len(expected) + 1) == expected
    except OSError:
        return False


async def recover_staging(directory, host_stage, pending=None, *, expired=False, strict=False):
    """Recover marked staging while the deployment's executor lock is held."""
    initial = pending is None
    waiting = set()
    for name in os.listdir(directory) if initial else pending:
        match = _STAGE_DIRECTORY.fullmatch(name)
        if not match or not _owns_stage(directory, name, match[1]):
            if strict:
                waiting.add(name)
            continue
        try:
            unused = await recover_parser_job(match[1], host_stage / name, expired=expired)
        except (OSError, ValueError):
            if not initial:
                waiting.add(name)
                continue
            unused = None
        if unused is True:
            try:
                shutil.rmtree(name, dir_fd=directory)
            except FileNotFoundError:
                continue
            detail = " after recovery deadline" if expired else ""
            print(f"parser-recovery removed {name}{detail}", flush=True)
        elif unused is False or strict:
            waiting.add(name)
            if initial:
                print(f"parser-recovery waiting for the old job for {name}", flush=True)
        elif initial:
            print(f"parser-recovery retained {name}; could not confirm the Docker job's ownership", flush=True)
    return waiting


async def _finish_recovery(directory, host_stage, pending, deadline, *, strict=False):
    loop = asyncio.get_running_loop()
    while pending:
        delay = max(0, deadline - loop.time())
        await asyncio.sleep(min(delay, _RECOVERY_INTERVAL))
        expired = loop.time() >= deadline
        pending = await recover_staging(directory, host_stage, pending, expired=expired, strict=strict)
        if expired and pending:
            raise LocalProcessTerminated("could not stop the old parser job after the recovery deadline")


def _copy_input(root, parts, target, remaining):
    # Each directory fd pins the validated component. No symlink is followed.
    with ExitStack() as stack:
        directory = _open_directory(root)
        stack.callback(os.close, directory)
        for part in parts[:-1]:
            directory = _open_directory(part, dir_fd=directory)
            stack.callback(os.close, directory)
        if parts[-1].lower().endswith((".ddb", ".duckdb")):
            try:
                os.stat(parts[-1] + ".wal", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("register a checkpointed DuckDB snapshot before parsing")
        source = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        opened = stack.enter_context(os.fdopen(source, "rb"))
        if not stat.S_ISREG(os.fstat(source).st_mode):
            raise ValueError("parser accepts only regular files")
        root_limit = min(INPUT_BYTES, remaining)
        size = 0
        digest = hashlib.sha256()
        with target.open("xb") as copied:
            for block in iter(lambda: opened.read(1024 * 1024), b""):
                size += len(block)
                if size > root_limit:
                    raise ValueError("parser input exceeds its size limit")
                digest.update(block)
                copied.write(block)
        target.chmod(0o444)
        return digest.hexdigest(), size


@dataclass
class _StagedRequest:
    owner: str
    prepared: dict
    bindings: list[tuple[str, str]]
    digests: dict[str, str]
    retained: bool = False
    output_directory: Path | None = None
    output_binding: str | None = None

    def release(self):
        self.retained = False


@contextmanager
def staged(operation, request, authorized, roots, scratch, daemon_scratch):
    paths = list(dict.fromkeys(_paths(operation, request)))
    if any(path not in authorized for path in paths):
        raise ValueError("parser input is not registered for this request")
    owner = uuid4().hex
    folder = scratch / f"parse-{owner}"
    folder.mkdir(mode=0o700)
    work = None
    try:
        # Record ownership before copying bytes or asking Docker to create a
        # container. The same id determines the job name and Docker label.
        (folder / _STAGE_OWNER).write_text(owner, encoding="ascii")
        remap, bindings, digests = {}, [], {}
        remaining = REQUEST_BYTES
        for index, raw in enumerate(paths):
            root, relative = _relative(raw, roots)
            # Use a numbered directory to keep basename-based profile table names unchanged.
            local = folder / str(index) / relative.name
            local.parent.mkdir()
            digest, size = _copy_input(root, relative.parts, local, remaining)
            remaining -= size
            if authorized[raw] and authorized[raw] != digest:
                raise ValueError("parser file bytes differ from the registered version")
            target = f"/inputs/{index}/{relative.name}"
            remap[raw], digests[raw] = target, digest
            bindings.append((str(daemon_scratch / local.relative_to(scratch)), target))
        output_directory = output_binding = None
        if operation == "transform":
            output_directory = folder / "output"
            output_directory.mkdir(mode=0o700)
            os.chown(output_directory, UID, UID)
            output_binding = str(daemon_scratch / output_directory.relative_to(scratch))
            prepared = request | {
                "isolate_network": True, "output_path": "/output/result.parquet",
                "inputs": {name: item | {"path": remap[item["path"]]} for name, item in request["inputs"].items()},
            }
        elif operation == "profile":
            prepared = request | {"path": remap[request["path"]]}
        elif operation == "connect":
            prepared = request | {"path": remap[request["path"]], "isolate_network": True,
                                  "catalog": [entry | {"path": remap[entry["path"]]} for entry in request["catalog"]]}
        else:
            prepared = request | {"isolate_network": True,
                                  "sources": [entry | {"path": remap[entry["path"]]} for entry in request["sources"]],
                                  "digests": {remap[raw]: digests[raw] for raw in paths}}
        work = _StagedRequest(owner, prepared, bindings, digests, output_directory=output_directory,
                              output_binding=output_binding)
        yield work
    finally:
        if work is None or not work.retained:
            shutil.rmtree(folder)


class Parser:
    def __init__(self, config, repos, image, image_id, scratch, daemon_scratch, *, recovery=None):
        self.config, self.repos, self.image, self.image_id = config, repos, image, image_id
        self.artifacts = FileArtifactStore(config.artifact_root, repos.artifacts)
        self.scratch, self.daemon_scratch = scratch, daemon_scratch
        total = int(os.environ.get("DARAOS_HARNESS_PARSER_MAX_CONCURRENT", "1"))
        background = int(os.environ.get("DARAOS_HARNESS_PARSER_MAX_BACKGROUND") or max(1, total - 1))
        memory = int(os.environ.get("DARAOS_HARNESS_PARSER_JOB_MEMORY_MIB", str(PARSER_MEMORY_MIB)))
        if total < 1 or not 1 <= background <= max(1, total - 1) or not 1 <= memory <= PARSER_MEMORY_MIB:
            raise ValueError("invalid parser capacity settings")
        self.slots, self.background_slots = asyncio.BoundedSemaphore(total), asyncio.BoundedSemaphore(background)
        self.job_memory_mib = memory
        self.recovery = recovery
        self.failed_slots = asyncio.Event()
        self.recovering = set()
        self.running = set()
        self.agents = AgentRegistry.builtin()

    async def _json(self, task, ref):
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        content = await self.artifacts.read(ref, actor)
        return json.loads(content.content)

    async def _catalog(self, task, actions):
        known = {}
        for action in actions:
            if action.tool == "data.connect" and action.read_only and action.status == ActionStatus.SUCCEEDED:
                args = await self._json(task, action.args_ref)
                result = await self._json(task, action.result_ref)
                known[str(Path(args["path"]).resolve())] = result["data"]["sha256"]
        return known

    async def _watch_sources(self, task, request, policy):
        if task.agent_role != AgentRole.PROACTIVE or task.capability_ref != "analysis_watch@1" or request.operation != "query":
            raise ValueError("parser requires a registered action")
        sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
        clock = self.config.pilot_clock
        now = clock.read() if clock and clock.matches(task.scope_id, task.actor_id) else utcnow()
        if not active(sub, now) or not resources_allowed(sub, policy):
            raise ValueError("parser Watch source is no longer allowed")
        decisions = await self.repos.subscriptions.decisions(task.scope_id, task.subscription_id)
        record = next((row for row in decisions if row.task_id == task.id), None)
        if record is None:
            raise ValueError("parser Watch task has no admitted source snapshot")
        snapshot = record.input_snapshot
        memory_id, version = snapshot["baseline_ref"].removeprefix("memory:").split("@")
        memory = await self.repos.memories.get(task.scope_id, memory_id)
        if str(memory.version) != version or memory.ended_at is not None:
            raise ValueError("parser baseline reference is unavailable")
        stored = await self.artifacts.read(memory.content_ref, Actor(scope_id=task.scope_id, actor_id=task.actor_id))
        baseline = BaselineBody.model_validate_json(stored.content)
        if any(sql not in {query.sql for query in baseline.queries} for sql in request.payload["statements"]):
            raise ValueError("parser statement is outside the verified baseline")
        versions = snapshot.get("source_versions", {})
        known = {}
        for source in baseline.sources:
            if str(source.path) in versions:
                row = versions[str(source.path)]
                known[row["path"]] = row["sha256"]
            else:
                known[str(source.path)] = None
        return known

    async def _live_task(self, request):
        task = await self.repos.tasks.get(request.scope_id, request.task_id)
        if task.status != TaskStatus.RUNNING or task.cancel_requested_at is not None:
            raise ValueError("parser task is not running")
        if task.current_attempt_id != request.attempt_id:
            raise ValueError("parser request belongs to an earlier attempt")
        self._time_remaining(task)
        attempt = await self.repos.tasks.get_attempt(task.scope_id, request.attempt_id)
        if (attempt.task_id != task.id or attempt.lease_epoch != task.lease_epoch
                or attempt.ended_at is not None or attempt.lease_expires_at <= utcnow()):
            raise ValueError("parser task has no live attempt lease")
        return task

    @staticmethod
    def _time_remaining(task):
        if task.deadline is None:
            return None
        remaining = (task.deadline - utcnow()).total_seconds()
        if remaining <= 0:
            raise TimeoutError("parser task deadline passed")
        return remaining

    async def authorize(self, request):
        task = await self._live_task(request)
        spec = load_policy_file(self.config.policy_file)
        features = _read_features(spec.get("features", {})) if task.capability_ref == FIXED_JOB_CAPABILITY else {}
        policy = WhitelistPolicy(roles=main_role_whitelist(), users=user_grants(spec),
                                 disabled_tools=spec.get("disabled_tools") or (), features=features)
        versions = DatasetVersions(Path("/state/versions"), self.repos.subscriptions, policy)
        controller = ProactiveController(self.repos, None, policy, versions=versions)
        versions.transform_status = controller.transform_status
        if request.operation == "transform":
            transform = TransformService(self.repos, self.artifacts, versions)
            canonical_task, args = await transform.authorized_action(
                request.scope_id, request.task_id, request.attempt_id, request.action_id,
            )
            expected, _, _ = await transform.plan(canonical_task, args)
            if expected != request.payload:
                raise ValueError("parser transformation differs from the registered pipeline or inputs")
            return {item["path"]: item["sha256"] for item in expected["inputs"].values()}
        actions = await self.repos.actions.list_for_task(task.id)
        if request.action_id:
            action = next((row for row in actions if row.id == request.action_id), None)
            if action is None:
                raise ValueError("parser action is not registered for this task")
            replay = request.operation == "profile" and action.status == ActionStatus.SUCCEEDED
            if not action.read_only or (not replay and action.status != ActionStatus.RUNNING):
                raise ValueError("parser action is not authorized")
            role = self.agents.resolve_ref(task.agent_profile_ref)
            if not policy.check_tool(action.tool, scope_id=task.scope_id, role=task.agent_role,
                                     tool_policy_ref=role.tool_policy_ref, capability_ref=task.capability_ref).allowed:
                raise ValueError("parser action is no longer allowed")
            args = await self._json(task, action.args_ref)
            direct = f"data.{request.operation}"
            known = await self._catalog(task, actions)
            if action.tool == direct and request.operation in ("connect", "profile"):
                target = str(Path(args["path"]).resolve())
                # During a restored connect, earlier registered sources are allowed
                # in the catalog. A profile has exactly one authorized target.
                if request.operation == "profile":
                    previous = await self._json(task, action.result_ref) if replay else {}
                    known = {target: previous.get("data", {}).get("source_sha256")}
                else:
                    if request.payload["registration"] is None:
                        if request.payload["path"] != target:
                            raise ValueError("parser source differs from the registered action")
                        grid = request.payload["kind"] == "xlsx_grid"
                        if grid != (args.get("xlsx_grid") is True) or (grid and Path(target).suffix.lower() != ".xlsx"):
                            raise ValueError("parser worksheet layout differs from the registered action")
                        kind = request.payload["kind"]
                        if args.get("delimited_text") is True or kind in ("csv_text", "tsv_text"):
                            expected = {".csv": "csv_text", ".tsv": "tsv_text"}.get(Path(target).suffix.lower())
                            if args.get("delimited_text") is not True or kind != expected:
                                raise ValueError("parser delimited mode differs from the registered action")
                    known.setdefault(target, None)
            elif action.tool == direct and request.operation == "query":
                if request.payload["statements"] != [args["sql"].strip()]:
                    raise ValueError("parser statement differs from the registered action")
                if request.payload.get("science") != args.get("science"):
                    raise ValueError("parser science differs from the registered action")
                if request.payload["full_csv"] != (args.get("full_csv") is True):
                    raise ValueError("parser complete CSV mode differs from the registered action")
            elif not (action.tool == "data.query" and request.operation == "connect"):
                raise ValueError("parser operation differs from the registered action")
        else:
            known = await self._watch_sources(task, request, policy)

        science = request.operation == "query" and request.payload.get("science") is not None
        if science and task.capability_ref not in VERSIONED_ANALYSIS:
            raise ValueError("science requires versioned analysis authority")
        requested = _paths(request.operation, request.payload)
        if request.operation == "query" and (science or request.payload["full_csv"] or request.payload["quality_review"]
                                             or request.payload["stack_schema"] is not None):
            if (not request.action_id or request.payload["preview"] is None
                    or set(request.payload["digests"]) != set(requested)
                    or any(not known.get(raw) or known[raw] != request.payload["digests"][raw] for raw in requested)):
                raise ValueError("parser analysis review requires a preview and registered locked input versions")
        authorized = {}
        for raw in requested:
            _relative(raw, ROOTS)
            if raw not in known or not policy.check_path(Path(raw), scope_id=task.scope_id, role=task.agent_role).allowed:
                raise ValueError("parser file is not registered or no longer allowed")
            supplied = known[raw]
            if request.operation == "query":
                pinned = request.payload["digests"].get(raw)
                if supplied and pinned and supplied != pinned:
                    raise ValueError("parser request conflicts with the connected version")
                supplied = pinned or supplied
            if Path(raw).is_relative_to("/state/versions"):
                version = await self.repos.subscriptions.version_registration(task.scope_id, raw)
                if version is None or not await versions.derived_allowed(task.scope_id, version, task.agent_role):
                    raise ValueError("parser dataset version is not authorized")
                expected = version.payload["sha256"]
                if supplied and supplied != expected:
                    raise ValueError("parser version does not match the registration")
                supplied = expected
            authorized[raw] = supplied
        return authorized

    async def _recover_slot(self, owner, permits):
        # A job whose removal was not confirmed still occupies its slots.
        # Retry only the owned staging directory of that job.
        async with permits:
            try:
                with ExitStack() as cleanup:
                    directory = _open_directory(self.scratch)
                    cleanup.callback(os.close, directory)
                    deadline = asyncio.get_running_loop().time() + _RECOVERY_WINDOW
                    await _finish_recovery(directory, self.daemon_scratch, {f"parse-{owner}"}, deadline, strict=True)
            except (OSError, ValueError, TimeoutError) as exc:
                print(f"parser-recovery failed for {owner}: {exc}", flush=True)
                self.failed_slots.set()

    def _check_slots(self):
        if self.failed_slots.is_set():
            raise LocalProcessTerminated("parser could not confirm job cleanup")

    async def close(self):
        running = set(self.running)
        for job in running:
            job.cancel()
        if running:
            await asyncio.wait(running, timeout=_RECOVERY_WINDOW)
        recovering = set(self.recovering)
        for job in recovering:
            job.cancel()
        await asyncio.gather(*recovering, return_exceptions=True)

    async def run(self, request):
        validated = _PAYLOADS[request.operation].model_validate(request.payload)
        payload = validated.model_dump(mode="json" if request.operation == "query" else "python")
        if request.operation == "transform" and payload["fixed_job"] is None:
            del payload["fixed_job"]
        request = request.model_copy(update={"payload": payload})
        loop = asyncio.get_running_loop()
        queued = loop.time()
        task = await self._live_task(request)
        self._check_slots()
        async with AsyncExitStack() as permits:
            async with asyncio.timeout(self._time_remaining(task)):
                if self.recovery:
                    await asyncio.shield(self.recovery)
                # A background waiter takes its lane permit first so it
                # cannot hold a total slot while waiting for the lane.
                if task.run_lane == RunLane.BACKGROUND:
                    await permits.enter_async_context(self.background_slots)
                await permits.enter_async_context(self.slots)
            queue_seconds = loop.time() - queued
            authorized = await self.authorize(request)
            with ExitStack() as cleanup:
                preparing = asyncio.create_task(asyncio.to_thread(
                    cleanup.enter_context, staged(request.operation, payload, authorized, ROOTS, self.scratch,
                                                  self.daemon_scratch),
                ))
                try:
                    work = await asyncio.shield(preparing)
                except asyncio.CancelledError:
                    await asyncio.shield(asyncio.gather(preparing, return_exceptions=True))
                    raise
                mounts = [arg for source, target in work.bindings for arg in ("--mount", _mount(source, target))]
                if work.output_binding:
                    mounts.extend(("--mount", _mount(work.output_binding, "/output", readonly=False)))
                current = await self.authorize(request)
                if current.keys() != work.digests.keys() or any(
                    digest and digest != work.digests[path] for path, digest in current.items()
                ):
                    raise ValueError("parser authorization changed while preparing its inputs")
                task = await self._live_task(request)
                timeout = 30 if request.operation == "profile" else _SQL_TIMEOUT
                remaining = self._time_remaining(task)
                if remaining is not None:
                    timeout = min(timeout, remaining)
                self._check_slots()
                # Docker runs independently of this process. Keep its files
                # until removal is confirmed, including on failed cleanup.
                work.retained = True
                result = None
                started = utcnow()
                try:
                    result = await run_prepared_container(
                        self.image_id, work.prepared, mounts, operation=request.operation,
                        owner=work.owner, on_removed=work.release, timeout=timeout,
                        memory_mib=self.job_memory_mib,
                    )
                    if request.operation == "transform" and "result" in result:
                        await self.authorize(request)
                        result["receipt"] = await send_output(request, result.pop("result"), work.output_directory)
                finally:
                    if work.retained:
                        recovery = asyncio.create_task(self._recover_slot(work.owner, permits.pop_all()))
                        self.recovering.add(recovery)
                        recovery.add_done_callback(self.recovering.discard)
                    print("parser-metrics " + json.dumps({
                        "operation": request.operation, "task_id": task.id, "attempt_id": request.attempt_id,
                        "lane": task.run_lane.value, "owner": work.owner, "queue_seconds": queue_seconds,
                        "started_at": started.isoformat(), "finished_at": utcnow().isoformat(),
                        "memory_peak_bytes": result.pop("_memory_peak_bytes", None) if result else None,
                        "cpu_usage_usec": result.pop("_cpu_usage_usec", None) if result else None,
                        "oom": bool(result and "container_oom" in result),
                    }), flush=True)
            if request.operation == "connect" and "result" in result:
                result["result"]["path"] = payload["path"]
            if request.operation == "profile" and "result" in result:
                result["source_sha256"] = work.digests[payload["path"]]
            return result

    async def handle(self, reader, writer):
        try:
            data = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if data == {"operation": "ready"}:
                self._check_slots()
                if self.recovery and self.recovery.done():
                    self.recovery.result()
                reply = {"image": self.image}
            else:
                peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                _, uid, _ = struct.unpack("3i", peer)
                if uid != UID:
                    raise ValueError("parser peer is not a deployment Worker")
                run = asyncio.create_task(self.run(Request.model_validate(data)))
                self.running.add(run)
                disconnect = asyncio.create_task(reader.read(1))
                try:
                    done, _ = await asyncio.wait((run, disconnect), return_when=asyncio.FIRST_COMPLETED)
                    if run not in done:
                        return
                    reply = run.result()
                finally:
                    for pending in (run, disconnect):
                        if not pending.done():
                            pending.cancel()
                    await asyncio.gather(run, disconnect, return_exceptions=True)
                    self.running.discard(run)
        except TimeoutError:
            reply = {"timeout": "isolated parser exceeded its time limit"}
        except LocalProcessTerminated as exc:
            reply = {"stopped": str(exc)}
        except (ValueError, OSError, HarnessError, KeyError) as exc:
            reply = {"invalid": f"parser request rejected: {exc}"}
        finally:
            # A Worker that cancels a task closes its socket; stop the parser
            # and reap its container through run_prepared_container().
            if "reply" in locals():
                raw = json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n"
                if len(raw) > MAX_REPLY_BYTES:
                    raw = b'{"invalid":"parser reply exceeds its size limit"}\n'
                writer.write(raw)
            writer.close()


async def serve(local_stage, stage_directory):
    config = HarnessConfig.from_env()
    image = parser_image()
    if not image or not config.database_dsn:
        raise ValueError("parser requires a fixed Docker image and PostgreSQL registry")
    rc, image_id, _ = await _control("image", "inspect", "--format", "{{.Id}}", image)
    if rc or not image_id.startswith("sha256:"):
        raise ValueError("configured local parser image is unavailable")
    host_stage = Path(os.environ["DARAOS_HARNESS_PARSER_HOST_STAGE"])
    if not host_stage.is_absolute() or ".." in host_stage.parts:
        raise ValueError("parser requires an absolute daemon-side staging root")
    endpoint = parser_socket()
    repos = PgRepositories.from_dsn(config.database_dsn, pool_size=2, max_overflow=0)
    recovery = None
    parser = None
    try:
        await repos.check_ready()
        deadline = asyncio.get_running_loop().time() + _RECOVERY_WINDOW
        pending = await recover_staging(stage_directory, host_stage)
        if pending:
            recovery = asyncio.create_task(_finish_recovery(stage_directory, host_stage, pending, deadline))
        endpoint.unlink(missing_ok=True)
        parser = Parser(config, repos, image, image_id, local_stage, host_stage, recovery=recovery)
        server = await asyncio.start_unix_server(parser.handle, path=endpoint, limit=MAX_REQUEST_BYTES)
        os.chown(endpoint, 0, UID)
        endpoint.chmod(0o660)
        async with server:
            await parser.failed_slots.wait()
        raise LocalProcessTerminated("parser exiting after its cleanup deadline")
    finally:
        if parser:
            await parser.close()
        if recovery:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
        await repos.close()


if __name__ == "__main__":
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--healthcheck", action="store_true")
    if options.parse_args().healthcheck:
        asyncio.run(parser_ready())
    else:
        # Keep the lock until the event loop has finished cancelling handlers.
        with staging_lock(STAGING_ROOT) as directory:
            asyncio.run(serve(STAGING_ROOT, directory))
