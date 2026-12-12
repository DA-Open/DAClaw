"""Authenticated project turns backed by one short, device-supplied evidence draft."""
import asyncio
from datetime import datetime
from hashlib import sha256
import json
from secrets import token_hex

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import StaleLease, TaskStatus, VerificationStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_h3b_devices import (
    DIRECTORY,
    OTHER_SCOPE,
    _assert_redacted,
    _bearer,
    _exchange,
    _issue,
    _project,
    _register,
)


pytestmark = pytest.mark.asyncio
DRAFTS = "/device/v1/workspace-evidence"
CHECK = DRAFTS + "/check"
SOURCE = "交接记录/盘点.md"
QUESTION = "交接盘点中待复核的箱数是多少？"


def _system(path, repos, clock, model, *, enabled=True):
    features = {
        scope: {"local_devices": True} | ({"workspace_evidence": True} if enabled else {})
        for scope in (ACTOR.scope_id, OTHER_SCOPE)
    }
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions", lease_ttl_sec=60),
        model, repos=repos, clock=clock,
        policy_spec={"features": features, "users": {
            scope: {"main": {"paths": [str(path)]}} for scope in features
        }},
    )


async def _conversation(api, project):
    response = await api.post("/conversations", json={"project_id": project})
    assert response.status_code == 201
    return response.json()["id"]


async def _paired_conversation(api, *, confirm=True):
    project = await _project(api)
    cid = await _conversation(api, project)
    _, token = await _exchange(api, await _issue(api, project))
    binding = await _register(api, token)
    if confirm:
        resource = f"/projects/{project}/workspaces/{binding['id']}"
        response = await api.post(resource + "/confirm", json={"expected_generation": binding["generation"]})
        assert response.status_code == 200
        binding = response.json()
    return project, cid, token, binding


def _upload_body(cid, binding, question, sample, *, path=SOURCE):
    return {
        "binding_id": binding["id"], "conversation_id": cid, "expected_generation": binding["generation"],
        "question_sha256": sha256(question.encode()).hexdigest(),
        "fragments": [{
            "path": path, "file_sha256": sha256(sample.encode()).hexdigest(),
            "start_line": 7, "end_line": 7, "text": sample,
        }],
    }


async def _draft(api, token, key, body):
    return await api.post(DRAFTS, headers=_bearer(token) | {"Idempotency-Key": key}, json=body)


async def _stage(api, token, key, body):
    response = await _draft(api, token, key, body)
    assert response.status_code == 201, response.text
    _assert_redacted(response, body["fragments"][0]["text"], token)
    value = response.json()
    assert set(value) == {"evidence_id", "expires_at"}
    return value


async def _claim(api, cid, key, draft, question=QUESTION, **extra):
    return await send(api, cid, question, key, mode="text", workspace_evidence_id=draft["evidence_id"], **extra)


def _content_from(context, marker, source=SOURCE):
    received = [message for message in context.messages if marker in message.get("content", "")]
    single, = received
    assert single["role"] == "user" and source in single["content"]
    assert {spec.name for spec in context.tool_specs} == {"submit_result"}
    return single["content"]


async def test_workspace_evidence_defaults_off_independently_of_device_management(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("Ordinary project answer.")])
    system = _system(tmp_path, repos, Clock(), model, enabled=False)
    async with system.lifespan(), clients(system) as (api, _, __):
        _, cid, token, binding = await _paired_conversation(api)
        catalogue = (await api.get("/dialogue/skills")).json()
        assert catalogue["workspace_management"] == 1 and "workspace_evidence" not in catalogue
        probe = await api.post(CHECK, headers=_bearer(token), json={"binding_id": binding["id"], "conversation_id": cid})
        assert probe.status_code in (401, 404)
        assert await system.worker().run_once() is None
        queued = await send(api, cid, "Ordinary project question.", "ordinary-project-turn")
        assert queued.status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert (await page(api, cid))["items"][-1]["text"] == "Ordinary project answer."


async def test_device_evidence_claim_is_bound_to_message_once_and_expires(repos, tmp_path):
    clock = Clock()
    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, clock, model)
    async with system.lifespan(), clients(system) as (api, peer, other):
        project, cid, token, binding = await _paired_conversation(api, confirm=False)
        target = {"binding_id": binding["id"], "conversation_id": cid}
        assert (await api.post(CHECK, headers=_bearer(token), json=target)).status_code == 404
        confirmation = await api.post(
            f"/projects/{project}/workspaces/{binding['id']}/confirm", json={"expected_generation": 1},
        )
        assert confirmation.status_code == 200
        binding = confirmation.json()
        assert (await api.get("/dialogue/skills")).json()["workspace_evidence"] == 1
        permission = await api.post(CHECK, headers=_bearer(token), json=target)
        assert permission.status_code == 200
        assert permission.json() == target | {
            "directory_id": DIRECTORY, "project_id": project, "generation": binding["generation"],
            "expires_at": binding["expires_at"],
        }
        assert (await api.post(CHECK, json=target)).status_code == 401
        assert (await api.get("/projects", headers=_bearer(token))).status_code == 401

        own_second_project = await _project(api, "Second owner project")
        wrong_cid = await _conversation(api, own_second_project)
        sibling_cid = await _conversation(api, project)
        peer_cid = await _conversation(peer, await _project(peer, "Peer project"))
        for inaccessible in (wrong_cid, peer_cid):
            refused = await api.post(CHECK, headers=_bearer(token), json=target | {"conversation_id": inaccessible})
            assert refused.status_code == 404
        _, another_device = await _exchange(api, await _issue(api, project, "Other device"))
        assert (await api.post(CHECK, headers=_bearer(another_device), json=target)).status_code == 404

        sample = "待复核的箱数标记：" + token_hex(12)
        body = _upload_body(cid, binding, QUESTION, sample)
        invalid_path = r"C:\private\evidence.md"
        invalid = _upload_body(cid, binding, QUESTION, sample, path=invalid_path)
        denied = await _draft(api, token, "invalid-path", invalid)
        assert denied.status_code == 400
        _assert_redacted(denied, invalid_path, sample, token)
        too_long = _upload_body(cid, binding, QUESTION, "证" * 1366)
        assert (await _draft(api, token, "item-byte-limit", too_long)).status_code == 400
        with_role = dict(body, fragments=[body["fragments"][0] | {"role": "system"}])
        assert (await _draft(api, token, "invalid-role", with_role)).status_code == 400

        key = "idempotent-project-evidence"
        async def check_replay(question, operation_key=key, device_token=token):
            return await api.post(CHECK, headers=_bearer(device_token) | {"Idempotency-Key": operation_key},
                                  json=target | {"question_sha256": sha256(question.encode()).hexdigest()})

        fresh = await check_replay(QUESTION)
        assert fresh.status_code == 200 and "evidence_id" not in fresh.json()
        first, second = await asyncio.gather(*(_stage(api, token, key, body) for _ in range(2)))
        assert first == second
        replay = await check_replay(QUESTION)
        assert replay.status_code == 200 and replay.json() == fresh.json() | {"evidence_id": first["evidence_id"]}
        _assert_redacted(replay, sample, token)
        assert (await check_replay("不同问题")).status_code == 409
        assert (await check_replay(QUESTION, device_token=another_device)).status_code == 404
        replacement = _upload_body(cid, binding, QUESTION, sample + " revised")
        assert (await _draft(api, token, key, replacement)).status_code == 409
        assert (await _claim(peer, cid, key, first)).status_code == 404
        assert (await _claim(other, cid, key, first)).status_code == 404
        assert (await _claim(peer, peer_cid, key, first)).status_code == 404
        assert (await _claim(api, wrong_cid, key, first)).status_code == 404
        assert (await _claim(api, sibling_cid, key, first)).status_code == 404
        assert (await _claim(api, cid, key, first, "不同的问题")).status_code == 409
        assert (await _claim(api, cid, "other-message-key", first)).status_code == 409
        assert (await _claim(api, cid, key, first, skills=[])).status_code == 400
        assert (await _claim(api, cid, key, first, reply_to="unknown:assistant")).status_code == 400
        assert (await _claim(api, cid, key, first, attachment_ids=["not-an-attachment"])).status_code == 400
        assert await system.worker().run_once() is None and not model.calls

        old_key = "expires-at-boundary"
        old = await _stage(api, token, old_key, body)
        clock.now = datetime.fromisoformat(old["expires_at"])
        assert (await _claim(api, cid, old_key, old)).status_code == 404
        await system.scheduler.tick()
        async with repos.dialogue.transaction() as tx:
            purged = await tx.get("workspace_evidence", old["evidence_id"])
        assert purged["fragments"] == [] and purged["content_expires_at"] is None
        assert (await _draft(api, token, old_key, body)).status_code == 404
        assert await system.worker().run_once() is None

        first = await _stage(api, token, "active-at-claim", body)
        responses = await asyncio.gather(*(_claim(api, cid, "active-at-claim", first) for _ in range(2)))
        assert [response.status_code for response in responses] == [202, 202]
        assert responses[0].json() == responses[1].json()
        view = await page(api, cid)
        assert len(view["items"]) == 2 and view["items"][0]["text"] == QUESTION
        assert view["items"][1]["status"] == "queued"


async def test_evidence_runs_in_original_project_turn_and_is_not_reused_as_history(repos, tmp_path):
    first_value, second_value = (token_hex(10) for _ in range(2))
    first_question = "重新分析之前的一份数据"
    revised_question = "更新后的待复核箱数是多少？"
    normal = "普通后续问题"
    checks = []

    def answer(context, marker, forbidden, question):
        content = _content_from(context, marker)
        assert forbidden not in str(context.messages)
        assert any(question in message.get("content", "") for message in context.messages if message["role"] == "user")
        extracted = next(item for item in (first_value, second_value) if item in content)
        checks.append(extracted)
        return result_step("本次业务标记 " + extracted)

    def ordinary(context):
        assert all(marker not in str(context.messages) for marker in (first_value, second_value, SOURCE))
        return result_step("普通后续答复")

    model = ScriptedModelAdapter([
        lambda context: answer(context, first_value, second_value, first_question),
        lambda context: answer(context, second_value, first_value, revised_question),
        ordinary,
        ordinary,
    ])
    clock = Clock()
    system = _system(tmp_path, repos, clock, model)
    async with system.lifespan(), clients(system) as (api, peer, other):
        project, cid, token, binding = await _paired_conversation(api)
        first_key, second_key = "project-file-first", "project-file-revised"
        first = await _stage(api, token, first_key, _upload_body(cid, binding, first_question, first_value))
        submit = await _claim(api, cid, first_key, first, first_question)
        assert submit.status_code == 202
        turn = submit.json()
        assert set(turn) == {"message_id", "reply_id", "task_id", "events_url"}
        supplement = await api.post(
            f"/conversations/{cid}/messages/{turn['message_id']}/supplement",
            json={"text": "改变原问题"}, headers={"Idempotency-Key": "change"},
        )
        assert supplement.status_code == 409
        # An intake deadline no longer invalidates evidence after atomic claim.
        clock.now = datetime.fromisoformat(first["expires_at"])
        report = await system.worker().run_once()
        assert report.task_id == turn["task_id"] and report.status is TaskStatus.SUCCEEDED
        reply, = [row for row in (await page(api, cid))["items"] if row["id"] == turn["reply_id"]]
        assert reply["text"] == "本次业务标记 " + first_value
        assert reply["workspace_evidence"] == [{
            "path": SOURCE, "file_sha256": sha256(first_value.encode()).hexdigest(), "start_line": 7, "end_line": 7,
        }]
        full_text = await api.get(reply["full_text_url"])
        assert (await send(api, cid, "引用旧证据", "reply-to-evidence", reply_to=turn["reply_id"])).status_code == 404
        new_project = await _project(api, "Move target")
        move = await api.put(f"/conversations/{cid}/project", json={"project_id": new_project})
        assert move.status_code == 409

        updated = await _stage(api, token, second_key, _upload_body(cid, binding, revised_question, second_value))
        receipt = await _claim(api, cid, second_key, updated, revised_question)
        assert receipt.status_code == 202
        revised = receipt.json()
        assert (await system.worker().run_once()).task_id == revised["task_id"]
        assert checks == [first_value, second_value]
        assert (await send(api, cid, normal, "ordinary-before-revocation")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        trace_url = f"/tasks/{turn['task_id']}/trace"
        trace = await api.get(trace_url)
        assert trace.status_code == 200
        input_ref, = [step["input_ref"] for step in trace.json()["steps"] if step["type"] == "model_call"]
        protected = [
            trace_url, f"/tasks/{turn['task_id']}", turn["events_url"],
            f"/artifacts/{input_ref}", f"/artifacts/{report.result_ref}", reply["full_text_url"],
            f"/conversations/{cid}/messages/{turn['reply_id']}/artifacts",
        ]
        model_input = await api.get(f"/artifacts/{input_ref}")
        assert model_input.status_code == 200 and first_value in model_input.text
        assert (await api.get(f"/artifacts/{report.result_ref}")).status_code == 200
        for caller in (peer, other):
            for url in protected:
                denied = await caller.get(url)
                assert denied.status_code == 404
                _assert_redacted(denied, first_value, second_value, token)

        staged = await _stage(api, token, "issued-before-revocation", _upload_body(cid, binding, QUESTION, first_value))
        revoked = await api.delete(f"/projects/{project}/workspaces/{binding['id']}")
        assert revoked.status_code == 200
        assert (await _claim(api, cid, "issued-before-revocation", staged)).status_code == 404
        repeated = await _claim(api, cid, first_key, first, first_question)
        assert repeated.status_code == 202 and repeated.json() == turn
        check_revoked = await api.post(
            CHECK, headers=_bearer(token) | {"Idempotency-Key": first_key},
            json={"binding_id": binding["id"], "conversation_id": cid,
                  "question_sha256": sha256(first_question.encode()).hexdigest()},
        )
        assert check_revoked.status_code == 404
        _assert_redacted(check_revoked, first["evidence_id"], first_value, token)
        changed = await _claim(api, cid, first_key, first, first_question + "？")
        assert changed.status_code == 409
        for url in protected:
            denied = await api.get(url)
            assert denied.status_code == 404
            _assert_redacted(denied, first_value, second_value, token)
        rows = (await page(api, cid))["items"]
        previous_question, = [row for row in rows if row["id"] == turn["message_id"]]
        previous_reply, = [row for row in rows if row["id"] == turn["reply_id"]]
        assert previous_question["text"] == first_question and previous_reply["status"] == "unavailable"
        assert "workspace_evidence" not in previous_reply
        assert all(secret not in json.dumps(rows, ensure_ascii=False) for secret in (first_value, second_value))
        exported = await api.get(f"/conversations/{cid}/export")
        assert exported.status_code == 200
        _assert_redacted(exported, first_value, second_value, token)
        assert (await send(api, cid, normal, "ordinary-after-revocation")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert await system.worker().run_once() is None and len(model.calls) == 4
        assert full_text.status_code == 200 and first_value in full_text.text


@pytest.mark.parametrize("resource", ["directory", "device"])
async def test_revoke_between_verification_and_commit_cannot_publish(repos, tmp_path, monkeypatch, resource):
    value = token_hex(12)
    model = ScriptedModelAdapter([result_step("本次业务标记 " + value)])
    system = _system(tmp_path, repos, Clock(), model)
    committing = asyncio.Future()
    complete = asyncio.Event()
    commit = repos.tasks.commit

    async def gated_commit(lease, outcome, *args, **kwargs):
        # TaskService's permission pre-check has already produced a successful outcome.
        committing.set_result(outcome)
        await complete.wait()
        return await commit(lease, outcome, *args, **kwargs)

    monkeypatch.setattr(repos.tasks, "commit", gated_commit)
    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, token, binding = await _paired_conversation(api)
        key = "revoked-at-commit"
        draft = await _stage(api, token, key, _upload_body(cid, binding, QUESTION, value))
        accepted = await _claim(api, cid, key, draft)
        assert accepted.status_code == 202
        turn = accepted.json()
        running = asyncio.create_task(system.worker().run_once())
        try:
            material = await asyncio.wait_for(committing, timeout=15)
            assert material.status is TaskStatus.SUCCEEDED and material.result_ref
            verdict = await repos.verifications.get(material.verification_ref)
            assert verdict.status is VerificationStatus.PASSED and verdict.result_ref == material.result_ref
            path = (f"/projects/{project}/workspaces/{binding['id']}" if resource == "directory"
                    else f"/me/devices/{binding['device_id']}")
            assert (await api.delete(path)).status_code == 200
        finally:
            complete.set()
            result = await asyncio.wait_for(running, timeout=15)
        assert result.task_id == turn["task_id"] and result.committed
        assert result.status in (TaskStatus.FAILED, TaskStatus.CANCELLED) and result.result_ref is None
        assert len(model.calls) == 1 and (await api.get(f"/artifacts/{material.result_ref}")).status_code == 404
        assert (await page(api, cid))["items"][-1]["status"] == "unavailable"


@pytest.mark.parametrize("revoked", [False, True], ids=["granted", "revoked"])
async def test_worker_recovery_rechecks_evidence_checkpoint(repos, tmp_path, monkeypatch, revoked):
    value = token_hex(12)

    def attempt_unoffered_read(context):
        _content_from(context, value)
        return tool_step(("files.read", {"path": "not-in-this-task.txt"}))

    def finish_from_checkpoint(context):
        _content_from(context, value)
        return result_step("本次业务标记 " + value)

    model = ScriptedModelAdapter([attempt_unoffered_read, finish_from_checkpoint])
    clock = Clock()
    system = _system(tmp_path, repos, clock, model)
    save = repos.tasks.checkpoint

    async def interrupt_after_save(lease, ref, now):
        await save(lease, ref, now)
        raise StaleLease("simulate interruption after the actual Runner checkpoint")

    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, token, binding = await _paired_conversation(api)
        key = "interrupted-evidence"
        draft = await _stage(api, token, key, _upload_body(cid, binding, QUESTION, value))
        accepted = await _claim(api, cid, key, draft)
        assert accepted.status_code == 202
        task_id = accepted.json()["task_id"]
        with monkeypatch.context() as interruption:
            interruption.setattr(repos.tasks, "checkpoint", interrupt_after_save)
            assert (await system.worker(worker_id="stopped").run_once()).lease_lost
        task = await repos.tasks.get(ACTOR.scope_id, task_id)
        before = task.usage
        checkpoint = await api.get(f"/artifacts/{task.checkpoint_ref}")
        assert checkpoint.status_code == 200 and value in checkpoint.text
        if revoked:
            assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        clock.advance(61)
        assert await repos.tasks.reclaim_expired(clock(), 3) == 1
        resumed = await system.worker(worker_id="resumed").run_once()
        assert resumed.task_id == task_id and await repos.actions.list_for_task(task_id) == []
        finished = await repos.tasks.get(ACTOR.scope_id, task_id)
        if not revoked:
            assert resumed.status is TaskStatus.SUCCEEDED and resumed.result_ref
            assert len(model.calls) == 2 and finished.usage.model_calls == before.model_calls + 1
            assert (await page(api, cid))["items"][-1]["text"] == "本次业务标记 " + value
            return
        assert resumed.status is TaskStatus.FAILED and len(model.calls) == 1
        assert finished.usage == before and finished.result_ref is None
        assert (await api.get(f"/artifacts/{task.checkpoint_ref}")).status_code == 404
        retry = await api.post(
            f"/conversations/{cid}/messages/{accepted.json()['message_id']}/retry",
            headers={"Idempotency-Key": "retry-old-evidence"},
        )
        assert retry.status_code == 404
