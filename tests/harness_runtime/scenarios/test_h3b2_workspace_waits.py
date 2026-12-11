"""The original project message waits durably before a device can attach one task."""

import asyncio
from datetime import datetime
from secrets import token_hex

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_h3b_devices import OTHER_SCOPE, _bearer, _exchange, _issue, _project, _reopen
from .test_h3b1_workspace import QUESTION, SOURCE, _content_from, _conversation, _paired_conversation, _upload_body


pytestmark = pytest.mark.asyncio
DETAIL = "/device/v1/workspace-waits/detail"
SUBMIT = "/device/v1/workspace-waits/submit"


def _system(path, repos, clock, model=None, *, enabled=True):
    scopes = (ACTOR.scope_id, OTHER_SCOPE)
    features = {"local_devices": True, "workspace_evidence": True, "workspace_wait": enabled}
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions"),
        model or ScriptedModelAdapter(), repos=repos, clock=clock,
        policy_spec={"features": dict.fromkeys(scopes, features),
                     "users": {scope: {"main": {"paths": [str(path)]}} for scope in scopes}},
    )


def _device(token, actor="first"):
    return _bearer(token) | {"X-Dara-User-Authorization": "Bearer " + actor}


def _wait_route(cid, receipt):
    return f"/conversations/{cid}/workspace-waits/{receipt['workspace_wait']['id']}"


async def _leave(api, cid, binding, key, question=QUESTION):
    response = await send(api, cid, question, key, workspace_binding_id=binding["id"])
    assert response.status_code == 202, response.text
    return response.json()


def _submission(receipt, cid, binding, marker):
    return {"wait_id": receipt["workspace_wait"]["id"],
            "fragments": _upload_body(cid, binding, QUESTION, marker)["fragments"]}


async def test_workspace_wait_continues_one_original_turn_after_restart(repos, request, tmp_path):
    marker = token_hex(16)
    clock = Clock()

    def answer(context):
        assert QUESTION in str(context.messages)
        _content_from(context, marker)
        return result_step("Found " + marker)

    model = ScriptedModelAdapter([result_step("Another conversation succeeded."), answer, result_step("Normal follow-up.")])
    system = _system(tmp_path, repos, clock, model)
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        first, repeated = await asyncio.gather(*(_leave(api, cid, binding, "left-offline") for _ in range(2)))
        assert first == repeated
        assert first["task_id"] is first["events_url"] is None
        assert first["workspace_wait"]["status"] == "waiting_local"
        assert await system.worker().run_once() is None and not model.calls
        assert (await send(api, cid, "Blocked same-conversation turn", "later")).status_code == 409
        assert (await send(api, cid, "Different question", "left-offline", workspace_binding_id=binding["id"])).status_code == 409
        other = await _conversation(api, project)
        assert (await send(api, other, "Another conversation", "other")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert len(model.calls) == 1
        _, waiting = (await page(api, cid))["items"]
        assert waiting["id"] == first["reply_id"] and waiting["status"] == "waiting_local"
        assert (await api.get(f"/conversations/{cid}/messages", params={"around": first["reply_id"]})).status_code == 200
        assert (await api.put(f"/conversations/{cid}/project", json={"project_id": await _project(api)})).status_code == 409
        assert (await api.post(f"/conversations/{cid}/messages/{first['message_id']}/supplement",
                               headers={"Idempotency-Key": "more"}, json={"text": "do not change the question"})).status_code == 409

    async with _reopen(repos, request) as reopened:
        restarted = _system(tmp_path, reopened, clock, model)
        async with restarted.lifespan(), clients(restarted) as (api, peer, other):
            awaited = await api.get(_wait_route(cid, first))
            assert awaited.json() == first
            wait_id = first["workspace_wait"]["id"]
            assert (await api.post(DETAIL, headers=_bearer(device), json={"wait_id": wait_id})).status_code == 401
            for client, username in ((peer, "same-scope"), (other, "other-scope")):
                assert (await client.get(_wait_route(cid, first))).status_code == 404
                assert (await api.post(DETAIL, headers=_device(device, username), json={"wait_id": wait_id})).status_code == 404
            _, other_device = await _exchange(api, await _issue(api, project, "Second device"))
            assert (await api.post(DETAIL, headers=_device(other_device), json={"wait_id": wait_id})).status_code == 404
            detail = (await api.post(DETAIL, headers=_device(device), json={"wait_id": wait_id})).json()
            assert detail["receipt"] == first and detail["question"] == QUESTION
            assert detail["directory_id"] == binding["directory_id"]
            assert await restarted.worker().run_once() is None and len(model.calls) == 1
            payload = _submission(first, cid, binding, marker)
            responses = await asyncio.gather(*(api.post(SUBMIT, headers=_device(device), json=payload) for _ in range(2)))
            assert all(response.status_code == 200 for response in responses)
            accepted, duplicate = (response.json() for response in responses)
            assert accepted == duplicate
            assert accepted["message_id"] == first["message_id"] and accepted["reply_id"] == first["reply_id"]
            assert accepted["workspace_wait"]["status"] == "submitted" and accepted["task_id"]
            assert (await _leave(api, cid, binding, "left-offline")) == accepted
            changed = _submission(first, cid, binding, "changed")
            assert (await api.post(SUBMIT, headers=_device(device), json=changed)).status_code == 409
            assert (await api.delete(_wait_route(cid, first))).status_code == 409
            second = await restarted.worker().run_once()
            assert second.task_id == accepted["task_id"] and second.status is TaskStatus.SUCCEEDED
            rows = (await page(api, cid))["items"]
            assert [row["id"] for row in rows] == [first["message_id"], first["reply_id"]]
            assert rows[1]["text"] == "Found " + marker and rows[1]["workspace_evidence"][0]["path"] == SOURCE
            assert (await send(api, cid, "Normal follow-up", "after")).status_code == 202
            assert (await restarted.worker().run_once()).status is TaskStatus.SUCCEEDED
            assert marker not in str(model.calls[-1].messages) and QUESTION not in str(model.calls[-1].messages)
            assert await restarted.worker().run_once() is None


@pytest.mark.parametrize("stop", ["cancel", "expired", "revoked", "archive"])
async def test_finished_wait_does_not_restart_or_block_other_dialogue(repos, tmp_path, stop):
    clock = Clock()
    model = ScriptedModelAdapter([result_step("Normal reply.")])
    system = _system(tmp_path, repos, clock, model)
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        receipt = await _leave(api, cid, binding, "original")
        route = _wait_route(cid, receipt)
        if stop == "cancel":
            first, duplicate = await asyncio.gather(*(api.delete(route) for _ in range(2)))
            assert first.status_code == duplicate.status_code == 200 and first.json() == duplicate.json()
            status = "cancelled"
        elif stop == "expired":
            clock.now = datetime.fromisoformat(receipt["workspace_wait"]["expires_at"])
            status = "expired"
        elif stop == "revoked":
            assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
            status = "revoked"
        else:
            assert (await api.patch(f"/conversations/{cid}", json={"archived": True})).status_code == 200
            assert (await api.patch(f"/conversations/{cid}", json={"archived": False})).status_code == 200
            status = "revoked"
        response = await api.get(route)
        assert response.json()["workspace_wait"]["status"] == status and response.json()["task_id"] is None
        declined = await api.post(SUBMIT, headers=_device(device), json=_submission(receipt, cid, binding, token_hex(8)))
        assert declined.status_code in {404, 409}
        assert await system.worker().run_once() is None and not model.calls
        assert (await send(api, cid, "Ordinary message after the wait", "new")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert QUESTION not in str(model.calls[0].messages)
        assert [row["status"] for row in (await page(api, cid))["items"] if row["kind"] == "assistant"] == [
            status, "succeeded",
        ]


async def test_default_off_rejects_wait_without_changing_normal_messages(repos, tmp_path, monkeypatch):
    system = _system(tmp_path, repos, Clock(), ScriptedModelAdapter([result_step("Old behavior.")]), enabled=False)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        catalogue = (await api.get("/dialogue/skills")).json()
        assert catalogue["workspace_evidence"] == 1 and "workspace_wait" not in catalogue
        failed = await send(api, cid, QUESTION, "normal-or-wait", workspace_binding_id=binding["id"])
        assert failed.status_code == 404
        assert await system.worker().run_once() is None
        assert (await api.post(DETAIL, headers=_device(device), json={"wait_id": "msg_" + "0" * 32})).status_code in {401, 404}
        async with system.dialogue.store.transaction() as tx:
            tx_type = type(tx)

        async def unexpected_wait_lookup(*_):
            pytest.fail("a regular message in a disabled scope must not query pending waits")

        with monkeypatch.context() as patch:
            patch.setattr(tx_type, "pending_workspace_wait", unexpected_wait_lookup)
            response = await send(api, cid, "An existing client", "normal-or-wait")
        assert response.status_code == 202
        assert set(response.json()) == {"message_id", "reply_id", "task_id", "events_url"}
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED


async def test_off_to_on_refuses_wait_crossed_by_a_normal_turn(repos, tmp_path):
    clock = Clock()
    model = ScriptedModelAdapter([result_step("The newer message completed.")])
    system = _system(tmp_path, repos, clock, model)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        wait = await _leave(api, cid, binding, "before-off")

    disabled = _system(tmp_path, repos, clock, model, enabled=False)
    async with disabled.lifespan(), clients(disabled) as (api, _, _):
        ordinary = await send(api, cid, "Question while the flag is off", "after-off")
        assert ordinary.status_code == 202
        assert (await disabled.worker().run_once()).task_id == ordinary.json()["task_id"]
        assert QUESTION not in str(model.calls[-1].messages)

    enabled = _system(tmp_path, repos, clock, model)
    async with enabled.lifespan(), clients(enabled) as (api, _, _):
        # Attempt submission before reading the list or status, while the
        # stored wait still has its original phase.
        submitted = await api.post(SUBMIT, headers=_device(device),
                                   json=_submission(wait, cid, binding, token_hex(8)))
        assert submitted.status_code == 409
        retired = (await api.get(_wait_route(cid, wait))).json()
        assert retired["workspace_wait"]["status"] == "revoked" and retired["task_id"] is None
        assert await enabled.worker().run_once() is None and len(model.calls) == 1


@pytest.mark.parametrize("winner", ["cancel", "submit"])
async def test_cancel_and_submit_share_one_transaction_boundary(repos, tmp_path, monkeypatch, winner):
    system = _system(tmp_path, repos, Clock(), ScriptedModelAdapter([result_step("Local answer.")]))
    waits = system.dialogue.workspace_waits
    entered, release = asyncio.Event(), asyncio.Event()
    if winner == "cancel":
        original = waits._set_status

        async def pause(*args, **kwargs):
            row = await original(*args, **kwargs)
            entered.set()
            await release.wait()
            return row

        monkeypatch.setattr(waits, "_set_status", pause)
    else:
        original = waits.evidence.stage

        async def pause(*args, **kwargs):
            row = await original(*args, **kwargs)
            entered.set()
            await release.wait()
            return row

        monkeypatch.setattr(waits.evidence, "stage", pause)

    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        receipt = await _leave(api, cid, binding, "race")
        route = _wait_route(cid, receipt)
        payload = _submission(receipt, cid, binding, token_hex(10))
        requests = {
            "cancel": lambda: api.delete(route),
            "submit": lambda: api.post(SUBMIT, headers=_device(device), json=payload),
        }
        challenger = "submit" if winner == "cancel" else "cancel"
        first = asyncio.create_task(requests[winner]())
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(requests[challenger]())
            await asyncio.sleep(0)
            assert not second.done()
        finally:
            release.set()
        won, lost = await asyncio.wait_for(asyncio.gather(first, second), 10)
        assert won.status_code == 200 and lost.status_code == 409
        final = (await api.get(route)).json()
        assert final == won.json()
        if winner == "cancel":
            assert final["workspace_wait"]["status"] == "cancelled" and not final["task_id"]
            assert await system.worker().run_once() is None
        else:
            assert final["workspace_wait"]["status"] == "submitted" and final["task_id"]
            assert (await system.worker().run_once()).task_id == final["task_id"]
            assert await system.worker().run_once() is None


async def test_wait_survives_rollback_of_evidence_and_task_creation(repos, tmp_path, monkeypatch):
    system = _system(tmp_path, repos, Clock(), ScriptedModelAdapter([result_step("Recovered.")]))
    store = system.dialogue.store
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, token, binding = await _paired_conversation(api)
        receipt = await _leave(api, cid, binding, "persist-or-rollback")
        payload = _submission(receipt, cid, binding, token_hex(9))

        async def interrupt(*args, **kwargs):
            # The evidence and task already exist within this transaction.
            raise RuntimeError("interrupted before saving the original turn")

        with monkeypatch.context() as patch:
            patch.setattr(store, "advance", interrupt)
            interrupted = await api.post(SUBMIT, headers=_device(token), json=payload)
            assert interrupted.status_code == 500 and interrupted.json()["error_code"] == "internal"
        assert (await api.get(_wait_route(cid, receipt))).json() == receipt
        async with store.transaction() as tx:
            row = await tx.get("entries", receipt["workspace_wait"]["id"])
            assert (row["kind"], row["projection"], row["task_id"]) == ("workspace_wait", "unavailable", None)
        assert await system.worker().run_once() is None
        result = await api.post(SUBMIT, headers=_device(token), json=payload)
        assert result.status_code == 200
        async with store.transaction() as tx:
            row = await tx.get("entries", receipt["workspace_wait"]["id"])
            assert (row["kind"], row["projection"], row["task_id"]) == ("turn", "queued", result.json()["task_id"])
        assert (await system.worker().run_once()).task_id == result.json()["task_id"]
        assert await system.worker().run_once() is None
