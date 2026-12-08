"""Exercise parser admission with real task and lease records in both stores."""
import asyncio
from collections import defaultdict
from contextlib import contextmanager
from datetime import timedelta
import json
from threading import Event

import pytest
import pytest_asyncio

from harness.config import HarnessConfig
from harness.contracts import (
    Action, ActionStatus, AgentRole, ArtifactInput, Limits, RunLane, Task,
    TaskOrigin, TaskRequest, TriggerType,
)
from harness.tools import parse_executor
from harness.tools.local_process import LocalProcessTerminated

from .test_repositories import ACTOR, T0, repos


pytestmark = pytest.mark.asyncio


class ParserJobs:
    def __init__(self, path, repos, monkeypatch):
        self.repos = repos
        self.now = T0
        self.root = path / "data"
        self.root.mkdir()
        self.data = self.root / "sales.csv"
        self.data.write_text("amount\n3\n", encoding="utf-8")
        self.stage = path / "staging"
        self.stage.mkdir()
        self.policy = path / "policy.json"
        self.grant()
        self.config = HarnessConfig(artifact_root=path / "artifacts", policy_file=self.policy)
        self.tasks = []
        self.stages = {}
        self.started = defaultdict(asyncio.Event)
        self.finish = defaultdict(asyncio.Event)
        self.verified = defaultdict(asyncio.Event)
        monkeypatch.setattr(parse_executor, "ROOTS", {str(self.root): self.root})
        monkeypatch.setattr(parse_executor, "utcnow", lambda: self.now)
        monkeypatch.setattr(parse_executor, "run_prepared_container", self.launch)
        get_attempt = repos.tasks.get_attempt

        async def observe_attempt(scope_id, attempt_id):
            attempt = await get_attempt(scope_id, attempt_id)
            self.verified[attempt_id].set()
            return attempt

        monkeypatch.setattr(repos.tasks, "get_attempt", observe_attempt)

    def grant(self, allowed=True):
        users = {ACTOR.scope_id: {"main": {"paths": [str(self.root)]}}} if allowed else {}
        self.policy.write_text(json.dumps({"users": users}), encoding="utf-8")

    def parser(self, recovery=None):
        return parse_executor.Parser(
            self.config, self.repos, "fixture", "sha256:fixture", self.stage, self.stage,
            recovery=recovery,
        )

    async def request(self, parser, name, lane, ttl=120, deadline=600):
        task = Task.new(
            TaskRequest(request_key=name, goal="Check input", capability_ref="data_analysis@4",
                        limits=Limits(timeout_sec=deadline)),
            ACTOR, TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref="main@1", run_lane=lane,
                              trigger_type=TriggerType.USER),
            now=self.now,
        )
        await self.repos.tasks.create(task)
        lease = await self.repos.tasks.claim(name, [lane], ttl, self.now)
        assert lease is not None and lease.task_id == task.id
        args = await parser.artifacts.put(ArtifactInput(
            scope_id=task.scope_id, task_id=task.id, media_type="application/json",
            content=json.dumps({"path": str(self.data)}).encode(),
        ))
        action = Action(task_id=task.id, attempt_id=lease.attempt_id, logical_key=name, tool="data.connect",
                        request_hash=name, args_ref=args.id, read_only=True, status=ActionStatus.RUNNING)
        await self.repos.actions.register(action)
        return parse_executor.Request(
            operation="connect", scope_id=task.scope_id, task_id=task.id, attempt_id=lease.attempt_id,
            action_id=action.id, payload={"path": str(self.data), "kind": "csv", "name": name, "catalog": [],
                                          "registration": None, "isolate_network": True},
        )

    def start(self, parser, request):
        task = asyncio.create_task(parser.run(request))
        self.tasks.append(task)
        return task

    async def launch(self, image, request, mounts, *, owner, on_removed, **settings):
        name = request["name"]
        stage = self.stage / f"parse-{owner}"
        assert (stage / "0" / self.data.name).is_file()
        self.stages[name] = stage
        self.started[name].set()
        try:
            await self.finish[name].wait()
        finally:
            on_removed()
        return {"result": {}}


@pytest_asyncio.fixture
async def jobs(tmp_path, repos, monkeypatch):
    for key in ("MAX_CONCURRENT", "MAX_BACKGROUND", "JOB_MEMORY_MIB"):
        monkeypatch.delenv(f"DARAOS_HARNESS_PARSER_{key}", raising=False)
    runtime = ParserJobs(tmp_path, repos, monkeypatch)
    try:
        yield runtime
    finally:
        for task in runtime.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*runtime.tasks, return_exceptions=True)


async def test_parser_reserves_foreground_while_background_waiters_cancel(jobs, monkeypatch):
    monkeypatch.setenv("DARAOS_HARNESS_PARSER_MAX_CONCURRENT", "3")
    monkeypatch.setenv("DARAOS_HARNESS_PARSER_MAX_BACKGROUND", "2")
    parser = jobs.parser()
    async with asyncio.timeout(5):
        first, second, queued = [
            await jobs.request(parser, name, RunLane.BACKGROUND) for name in ("first", "second", "queued")
        ]
        front = await jobs.request(parser, "front", RunLane.FOREGROUND)
        running = jobs.start(parser, first)
        await jobs.started["first"].wait()
        jobs.start(parser, second)
        await jobs.started["second"].wait()
        waiting = jobs.start(parser, queued)
        await jobs.verified[queued.attempt_id].wait()
        jobs.start(parser, front)
        await jobs.started["front"].wait()
    assert not jobs.started["queued"].is_set()

    for task in (waiting, running):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not jobs.stages["first"].exists()
    assert jobs.stages["second"].exists() and jobs.stages["front"].exists()
    next_job = await jobs.request(parser, "next", RunLane.BACKGROUND)
    next_task = jobs.start(parser, next_job)
    await asyncio.wait_for(jobs.started["next"].wait(), 5)
    for name in ("second", "front", "next"):
        jobs.finish[name].set()
    assert (await next_task)["result"]["path"] == str(jobs.data)
    await asyncio.gather(*(task for task in jobs.tasks if not task.cancelled()))
    assert list(jobs.stage.iterdir()) == []


async def test_default_slot_accepts_background_after_recovery(jobs):
    recovery = asyncio.get_running_loop().create_future()
    parser = jobs.parser(recovery)
    request = await jobs.request(parser, "background", RunLane.BACKGROUND)
    interrupted = jobs.start(parser, request)
    await asyncio.wait_for(jobs.verified[request.attempt_id].wait(), 5)
    interrupted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await interrupted
    assert not recovery.done()
    continuing = jobs.start(parser, request)
    assert not jobs.started["background"].is_set()
    recovery.set_result(None)
    jobs.finish["background"].set()
    assert (await asyncio.wait_for(continuing, 5))["result"]["path"] == str(jobs.data)


@pytest.mark.parametrize(("change", "error", "message"), [
    ("cancel", ValueError, "not running"),
    ("expiry", ValueError, "lease"),
    ("takeover", ValueError, "earlier attempt"),
    ("deadline", TimeoutError, "deadline"),
    ("grant", ValueError, "no longer allowed"),
])
async def test_queued_parser_request_rechecks_liveness_and_grant(jobs, change, error, message):
    parser = jobs.parser()
    first = await jobs.request(parser, "current", RunLane.FOREGROUND, ttl=600)
    queued = await jobs.request(parser, "queued", RunLane.BACKGROUND, ttl=20,
                                deadline=15 if change == "deadline" else 600)
    active = jobs.start(parser, first)
    await asyncio.wait_for(jobs.started["current"].wait(), 5)
    waiting = jobs.start(parser, queued)
    await asyncio.wait_for(jobs.verified[queued.attempt_id].wait(), 5)

    if change == "cancel":
        await jobs.repos.tasks.request_cancel(queued.scope_id, queued.task_id, "requested", jobs.now)
    elif change == "grant":
        jobs.grant(allowed=False)
    else:
        jobs.now += timedelta(seconds=16 if change == "deadline" else 21)
        if change == "takeover":
            assert await jobs.repos.tasks.reclaim_expired(jobs.now, 3) == 1
            lease = await jobs.repos.tasks.claim("replacement", [RunLane.BACKGROUND], 20, jobs.now)
            assert lease.task_id == queued.task_id and lease.attempt_id != queued.attempt_id

    jobs.finish["queued"].set()
    jobs.finish["current"].set()
    with pytest.raises(error, match=message):
        await asyncio.wait_for(waiting, 5)
    await active
    assert not jobs.started["queued"].is_set()
    assert list(jobs.stage.iterdir()) == []


async def test_parser_rechecks_authorization_between_copy_and_launch(jobs, monkeypatch):
    parser = jobs.parser()
    request = await jobs.request(parser, "prepared", RunLane.FOREGROUND)
    copied = asyncio.Event()
    resume = Event()
    loop = asyncio.get_running_loop()
    stage = parse_executor.staged

    @contextmanager
    def pause_after_copy(*args):
        with stage(*args) as work:
            loop.call_soon_threadsafe(copied.set)
            assert resume.wait(timeout=5)
            yield work

    monkeypatch.setattr(parse_executor, "staged", pause_after_copy)
    waiting = jobs.start(parser, request)
    await asyncio.wait_for(copied.wait(), 5)
    try:
        jobs.grant(allowed=False)
        jobs.finish["prepared"].set()
    finally:
        resume.set()
    with pytest.raises(ValueError, match="no longer allowed"):
        await asyncio.wait_for(waiting, 5)
    assert not jobs.started["prepared"].is_set()
    assert list(jobs.stage.iterdir()) == []


async def test_cleanup_retry_keeps_its_slot_and_preserves_other_inputs(jobs, monkeypatch):
    monkeypatch.setenv("DARAOS_HARNESS_PARSER_MAX_CONCURRENT", "2")
    monkeypatch.setattr(parse_executor, "_RECOVERY_INTERVAL", 0)
    parser = jobs.parser()
    first = await jobs.request(parser, "cleanup-failure", RunLane.BACKGROUND)
    sibling = await jobs.request(parser, "unaffected", RunLane.FOREGROUND)
    following = await jobs.request(parser, "following", RunLane.BACKGROUND)
    unrelated = jobs.stage / f"parse-{'a' * 32}"
    unrelated.mkdir()
    sentinel = unrelated / "unrelated"
    sentinel.touch()
    cleanup_started, resume_cleanup = asyncio.Event(), asyncio.Event()
    calls = []

    async def launch(image, request, mounts, *, owner, on_removed, **settings):
        if request["name"] == "cleanup-failure":
            jobs.stages["cleanup-failure"] = jobs.stage / f"parse-{owner}"
            raise LocalProcessTerminated("temporary daemon failure")
        return await jobs.launch(image, request, mounts, owner=owner, on_removed=on_removed, **settings)

    async def recover(owner, stage, *, expired=False):
        calls.append(stage)
        assert stage == jobs.stages["cleanup-failure"]
        assert stage.name == f"parse-{owner}"
        if len(calls) == 1:
            raise OSError("daemon is not answering")
        cleanup_started.set()
        await resume_cleanup.wait()
        return True

    monkeypatch.setattr(parse_executor, "run_prepared_container", launch)
    monkeypatch.setattr(parse_executor, "recover_parser_job", recover)
    sibling_task = jobs.start(parser, sibling)
    try:
        await asyncio.wait_for(jobs.started["unaffected"].wait(), 5)
        with pytest.raises(LocalProcessTerminated, match="temporary"):
            await jobs.start(parser, first)
        await asyncio.wait_for(cleanup_started.wait(), 5)
        next_task = jobs.start(parser, following)
        await asyncio.wait_for(jobs.verified[following.attempt_id].wait(), 5)
        assert not jobs.started["following"].is_set()
        assert jobs.stages["cleanup-failure"].exists()
        resume_cleanup.set()
        await asyncio.wait_for(jobs.started["following"].wait(), 5)
        assert not jobs.stages["cleanup-failure"].exists()
        assert jobs.stages["unaffected"].exists() and sentinel.is_file()
        jobs.finish["following"].set()
        jobs.finish["unaffected"].set()
        await asyncio.gather(next_task, sibling_task)
        assert list(jobs.stage.iterdir()) == [unrelated]
    finally:
        resume_cleanup.set()
        await parser.close()
