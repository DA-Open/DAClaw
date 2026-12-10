"""Exercise byte pages through the production Gateway, Runner and artifact store."""

import base64
from hashlib import sha256
import json

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    Acceptance, ActionStatus, ArtifactInput, ErrorCode, Limits, StaleLease, TaskStatus, ToolStatus, canonical_json,
)
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import MAX_TOOL_TEXT

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos  # noqa: F401
from .test_b1c_read_authorization import NEIGHBOR, _call, _claim, _revoke_main, read_system  # noqa: F401
from .test_worker import submit

pytestmark = pytest.mark.asyncio


def _cursor(ref, digest, offset):
    payload = canonical_json({"ref": ref, "sha256": digest, "offset": offset}).encode()
    return "b1:" + base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


def _receipt(tool_message):
    status, header, text_and_action = tool_message.split("\n", 2)
    text, delimiter, action = text_and_action.rpartition("\naction: ")
    assert status == "status: succeeded" and delimiter and action.startswith("act_")
    assert len(tool_message) <= MAX_TOOL_TEXT
    return json.loads(header), text


def _latest_tool(ctx, name):
    return next(m["content"] for m in reversed(ctx.messages) if m["role"] == "tool" and m.get("name") == name)


@pytest.mark.parametrize("finish", [True, False], ids=["complete", "budget-limited"])
async def test_runner_reads_single_line_without_losing_bytes_or_the_cursor(tmp_path, repos, finish):
    root = tmp_path / "source"
    root.mkdir()
    source = root / "one_line.json"
    original = canonical_json({"payload": "abc中文🧪" * 8600 + "END-OF-ARTIFACT"}).encode()
    assert len(original) > 100 * 1024 and b"\n" not in original
    source.write_bytes(original)
    digest = sha256(original).hexdigest()
    assembled = bytearray()
    pages = []
    ref = None

    def first_byte_page(ctx):
        nonlocal ref
        receipt = _latest_tool(ctx, "files.read")
        ref = next(line.removeprefix("artifacts: ") for line in receipt.splitlines() if line.startswith("artifacts: "))
        return tool_step(("artifacts.read", {"artifact_id": ref, "byte_cursor": "start"}))

    def continue_or_finish(ctx):
        header, text = _receipt(_latest_tool(ctx, "artifacts.read"))
        part = text.encode()
        assert header["start_byte"] == len(assembled)
        assert header["end_byte"] - header["start_byte"] == len(part)
        assert 0 < len(part) <= 4096
        assert header["total_bytes"] == len(original) and header["content_sha256"] == digest
        assembled.extend(part)
        pages.append(header)
        if header["eof"]:
            assert header["next_cursor"] is None and bytes(assembled) == original
            return result_step("Complete", {"draft": ref})
        assert header["next_cursor"] and len(assembled) < len(original)
        if "artifacts.read" not in {tool.name for tool in ctx.tool_specs}:
            return result_step("Incomplete: more pages remain", {"draft": ref})
        return tool_step(("artifacts.read", {"artifact_id": ref, "byte_cursor": header["next_cursor"]}))

    model = ScriptedModelAdapter([
        tool_step(("files.read", {"path": str(source)})), first_byte_page, continue_or_finish,
    ], repeat_last=True, max_output_tokens=128)
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts"), model, repos=repos, clock=Clock(),
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(root)]}}}},
    )
    async with system.lifespan():
        task = await submit(
            system, acceptance=Acceptance(required_artifacts=["draft"], checks=[{"id": "artifact_readable"}]),
            limits=Limits(max_model_calls=60, max_tool_calls=50 if finish else 2, max_total_tokens=2_000_000),
        )
        report = await system.worker().run_once()
        assert report.status == TaskStatus.SUCCEEDED, report
        assert pages and pages[-1]["eof"] is finish
        assert (b"END-OF-ARTIFACT" in assembled) is finish
        assert bytes(assembled) == original[:len(assembled)]
        assert len({page["next_cursor"] for page in pages}) == len(pages)
        if not finish:
            previous = pages[-1]
            assert previous["next_cursor"] and previous["end_byte"] < previous["total_bytes"]
        stored = await repos.tasks.get(task.scope_id, task.id)
        assert stored.usage.tool_calls == len(pages) + 1


async def _put(system, task, payload):
    return await system.artifacts.put(ArtifactInput(
        scope_id=task.scope_id, task_id=task.id, name="synthetic.txt", media_type="text/plain", content=payload,
    ))


async def test_cursor_and_byte_limit_validation_preserve_legacy_lines(read_system):
    system, _ = read_system
    task, execution = await _claim(system, "byte-validation")
    payload = "A🧪中\r\nlast".encode()
    artifact = await _put(system, task, payload)
    other = await _put(system, task, payload)
    digest = sha256(payload).hexdigest()

    async def read(key, **args):
        return await system.gateway.invoke(execution, _call("artifacts.read", key, **{"artifact_id": artifact.id, **args}))

    # Port the longest whole-code-point prefix cases from MiniMax takeUtf8Start.
    first = await read("first", byte_cursor="start", byte_limit=4)
    first_header, _, first_text = first.summary.partition("\n")
    assert json.loads(first_header) == {
        "content_sha256": digest, "start_byte": 0, "end_byte": 1, "total_bytes": len(payload),
        "eof": False, "next_cursor": _cursor(artifact.id, digest, 1),
    }
    assert first_text == "A"
    again = await read("second", byte_cursor=_cursor(artifact.id, digest, 1), byte_limit=4)
    assert again.status is ToolStatus.SUCCEEDED and again.summary.endswith("\n🧪")
    latest = await read("line", offset=2, limit=1)
    assert latest.status is ToolStatus.SUCCEEDED and latest.summary == "synthetic.txt: lines 2-2 of 2\nlast"

    for index, bad in enumerate([
        {"byte_limit": 4},
        {"byte_cursor": "start", "offset": 1},
        {"byte_cursor": "start", "limit": 1},
        {"byte_cursor": "start", "byte_limit": 3},
        {"byte_cursor": "start", "byte_limit": 4097},
        {"byte_cursor": "start", "byte_limit": 4.0},
        {"byte_cursor": "start", "byte_limit": True},
        {"byte_cursor": "start", "byte_limit": "4"},
        {"byte_cursor": "b2:AAAA"},
        {"byte_cursor": "b1:!!!!"},
        {"byte_cursor": "b1:" + "A" * 2732},
        {"byte_cursor": _cursor(other.id, digest, 1)},
        {"byte_cursor": _cursor(artifact.id, "0" * 64, 1)},
        {"byte_cursor": _cursor(artifact.id, digest, 2)},
        {"byte_cursor": _cursor(artifact.id, digest, -1)},
        {"byte_cursor": _cursor(artifact.id, digest, True)},
        {"byte_cursor": _cursor(artifact.id, digest, len(payload) + 1)},
        {"byte_cursor": _cursor(artifact.id, digest, 1) + "="},
    ]):
        failed = await read(f"bad-{index}", **bad)
        assert failed.status is ToolStatus.FAILED and failed.error.code is ErrorCode.INVALID_REQUEST
        assert not failed.summary and not failed.artifact_refs


async def test_empty_invalid_utf8_and_corrupt_store_have_distinct_results(read_system):
    system, _ = read_system
    task, execution = await _claim(system, "byte-integrity")
    empty = await _put(system, task, b"")
    invalid = await _put(system, task, b"a" * 4100 + b"\xff")
    corrupt = await _put(system, task, b"valid text")

    async def read(key, ref, **args):
        return await system.gateway.invoke(execution, _call("artifacts.read", key, artifact_id=ref, **args))

    page = await read("empty", empty.id, byte_cursor="start")
    assert page.status is ToolStatus.SUCCEEDED
    assert json.loads(page.summary.partition("\n")[0]) == {
        "start_byte": 0, "end_byte": 0, "total_bytes": 0, "content_sha256": sha256(b"").hexdigest(),
        "next_cursor": None, "eof": True,
    }
    failed = await read("invalid", invalid.id, byte_cursor="start")
    assert failed.status is ToolStatus.FAILED and failed.error.code is ErrorCode.INVALID_REQUEST
    legacy = await read("invalid-line", invalid.id)
    assert legacy.status is ToolStatus.SUCCEEDED and legacy.summary.endswith("\ufffd")
    original = await read("corrupt", corrupt.id, byte_cursor="start")
    assert original.status is ToolStatus.SUCCEEDED
    row = await system.repos.actions.get(task.id, "corrupt")
    metadata = await system.repos.artifacts.get(task.scope_id, corrupt.id)
    system.artifacts._file_of(metadata).write_bytes(b"different content")
    for key in ["corrupt", "corrupt-new"]:
        failed = await read(key, corrupt.id, byte_cursor="start")
        assert failed.status is ToolStatus.FAILED and failed.error.code is ErrorCode.TOOL_ERROR
        assert not failed.summary
    assert await system.repos.actions.get(task.id, "corrupt") == row


async def test_shared_byte_snapshot_still_obeys_revocation_on_next_page_and_replay(read_system, monkeypatch):
    system, root = read_system
    source = root / "shared.txt"
    source.write_text("数据🧪" * 2400, encoding="utf-8")
    _, produce = await _claim(system, "producer-bytes")
    result = await system.gateway.invoke(produce, _call("files.read", "produce", path=str(source)))
    assert result.status is ToolStatus.SUCCEEDED
    ref, = result.artifact_refs
    task, peer = await _claim(system, "reader-bytes", NEIGHBOR)
    call = _call("artifacts.read", "first-page", artifact_id=ref, byte_cursor="start")
    first = await system.gateway.invoke(peer, call)
    assert first.status is ToolStatus.SUCCEEDED
    continuation = json.loads(first.summary.partition("\n")[0])["next_cursor"]
    assert continuation is not None
    source.unlink()
    assert await system.gateway.invoke(peer, call) == first

    async def unexpected_execute(call):
        pytest.fail("authorization replay executed the connector")

    row = await system.repos.actions.get(task.id, call.logical_key)
    before = (await system.tasks.get(task.scope_id, task.id)).usage
    _revoke_main(system)
    monkeypatch.setattr(system.gateway._connectors["artifacts.read"], "execute", unexpected_execute)
    cached = await system.gateway.invoke(peer, call)
    assert cached.status is ToolStatus.FAILED and cached.error.code is ErrorCode.NOT_FOUND and not cached.summary
    next_page = await system.gateway.invoke(peer, _call(
        "artifacts.read", "next-page", artifact_id=ref, byte_cursor=continuation,
    ))
    assert next_page.status is ToolStatus.FAILED and next_page.error.code is ErrorCode.NOT_FOUND and not next_page.summary
    assert await system.repos.actions.get(task.id, call.logical_key) == row
    assert (await system.tasks.get(task.scope_id, task.id)).usage.tool_calls == before.tool_calls + 1


@pytest.mark.parametrize("revoked", [False, True], ids=["granted", "revoked"])
async def test_worker_resumes_pending_byte_cursor_only_with_current_source_access(tmp_path, repos, monkeypatch, revoked):
    root = tmp_path / "source"
    root.mkdir()
    source = root / "long.txt"
    original = ("A" * 6100 + "🧪中文-tail").encode()
    source.write_bytes(original)
    clock = Clock()
    artifact_id = None
    first_page = None

    def read_first(ctx):
        nonlocal artifact_id
        receipt = _latest_tool(ctx, "files.read")
        artifact_id = next(line.removeprefix("artifacts: ") for line in receipt.splitlines()
                           if line.startswith("artifacts: "))
        return tool_step(("artifacts.read", {"artifact_id": artifact_id, "byte_cursor": "start"}))

    def read_second(ctx):
        nonlocal first_page
        first_page, _ = _receipt(_latest_tool(ctx, "artifacts.read"))
        assert not first_page["eof"]
        return tool_step(("artifacts.read", {"artifact_id": artifact_id, "byte_cursor": first_page["next_cursor"]}))

    def finish(ctx):
        pages = [_receipt(m["content"]) for m in ctx.messages if m["role"] == "tool" and m.get("name") == "artifacts.read"]
        assert len(pages) == 2 and pages[-1][0]["eof"] and pages[-1][0]["next_cursor"] is None
        assert pages[0][0]["end_byte"] == pages[1][0]["start_byte"]
        assert b"".join(text.encode() for _, text in pages) == original
        return result_step("Complete", {"draft": artifact_id})

    model = ScriptedModelAdapter([tool_step(("files.read", {"path": str(source)})), read_first, read_second, finish])
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "artifacts", lease_ttl_sec=60), model, repos=repos, clock=clock,
        policy_spec={"users": {ACTOR.scope_id: {"main": {"paths": [str(root)]}}}},
    )
    save = repos.tasks.checkpoint

    async def stop_after_saving_next_cursor(lease, ref, at):
        stored = await save(lease, ref, at)
        artifact = await system.artifacts.read(ref, ACTOR)
        pending = json.loads(artifact.content)["checkpoint"]["pending_calls"]
        if pending and first_page and pending[0]["args"].get("byte_cursor") == first_page["next_cursor"]:
            raise StaleLease("leave the continued page pending")
        return stored

    async with system.lifespan():
        task = await submit(system, acceptance=Acceptance(required_artifacts=["draft"], checks=[{"id": "artifact_readable"}]))
        with monkeypatch.context() as interruption:
            interruption.setattr(repos.tasks, "checkpoint", stop_after_saving_next_cursor)
            assert (await system.worker(worker_id="first").run_once()).lease_lost
        actions = await repos.actions.list_for_task(task.id)
        assert len(actions) == 2 and all(action.status is ActionStatus.SUCCEEDED for action in actions)
        spent = (await repos.tasks.get(task.scope_id, task.id)).usage
        assert len(model.calls) == 3
        if revoked:
            _revoke_main(system)
        clock.advance(61)
        assert await repos.tasks.reclaim_expired(clock(), 3) == 1
        report = await system.worker(worker_id="resumed").run_once()
        if revoked:
            assert report.status is TaskStatus.FAILED and "checkpoint read source is no longer accessible" in report.error
            assert len(model.calls) == 3 and await repos.actions.list_for_task(task.id) == actions
            assert (await repos.tasks.get(task.scope_id, task.id)).usage == spent
        else:
            assert report.status is TaskStatus.SUCCEEDED and len(model.calls) == 4
            all_actions = await repos.actions.list_for_task(task.id)
            assert len(all_actions) == 3 and all(action in all_actions for action in actions)
