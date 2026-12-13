"""A bounded single-file export from a real, terminal project Worker result."""

import asyncio
import csv
from hashlib import sha256
from io import StringIO

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus, VerificationStatus
from harness.results.checkers.analysis_evidence import AnalysisEvidence
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, page, send
from .test_h3b1_workspace import _paired_conversation
from .test_h3b_devices import SECOND_DIRECTORY, _bearer, _exchange, _issue, _register
from .test_w5_da1_analysis import annotated, outlet
from .test_w6_s4b_memory import result, write


pytestmark = pytest.mark.asyncio
EXPORTS = "/device/v1/exports"
ANSWER = "已核验的交接结果\n本批次共 42 箱。"
DESTINATION = sha256("approved-outbox/班组交接.txt".encode()).hexdigest()
OTHER_DESTINATION = sha256(b"another destination").hexdigest()


def _system(path, repos, clock, *, enabled=True, model=None):
    if model is None:
        model = ScriptedModelAdapter([result_step(ANSWER), result_step("另一个项目结果")])
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions"),
        model,
        repos=repos,
        clock=clock,
        policy_spec={
            "features": {ACTOR.scope_id: {"local_devices": True, "device_export": enabled}},
            "users": {ACTOR.scope_id: {role: {"paths": [str(path)]} for role in ("main", "proactive")}},
        },
    )


def _auth(device, actor="first"):
    return _bearer(device) | {"X-Dara-User-Authorization": "Bearer " + actor}


async def _original_result(system, api, cid):
    submitted = await send(api, cid, "将合成盘点核验结果整理为交接文本。", "original-question")
    assert submitted.status_code == 202, submitted.text
    receipt = submitted.json()
    outcome = await system.worker().run_once()
    assert outcome.status is TaskStatus.SUCCEEDED, outcome.error
    assert outcome.task_id == receipt["task_id"] and outcome.result_ref
    verdicts = await system.repos.verifications.list_for_task(outcome.task_id)
    assert any(
        item.status is VerificationStatus.PASSED and item.result_ref == outcome.result_ref
        for item in verdicts
    )
    rows = (await page(api, cid))["items"]
    assert rows[-1]["id"] == receipt["reply_id"] and rows[-1]["result_ref"] == outcome.result_ref
    return receipt, outcome.result_ref


def _target(cid, receipt, artifact, binding):
    return {
        "conversation_id": cid,
        "message_id": receipt["reply_id"],
        "artifact_id": artifact,
        "binding_id": binding["id"],
        "destination_digest": DESTINATION,
    }


async def _prepare(api, device, body, *, key="single-export"):
    response = await api.post(EXPORTS + "/prepare", json=body, headers=_auth(device) | {"Idempotency-Key": key})
    assert response.status_code == 201, response.text
    return response.json()


def _operation(prepared):
    return {name: prepared[name] for name in ("export_id", "request_hash")}


async def _post(api, device, method, prepared, **extra):
    return await api.post(EXPORTS + "/" + method, headers=_auth(device), json=_operation(prepared) | extra)


async def _approved(api, device, prepared):
    response = await _post(api, device, "decision", prepared, decision="approve")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    return response.json()


@pytest.mark.integration
async def test_export_approval_does_not_lock_device_ahead_of_workspace_conversation(pg_dsn, tmp_path, monkeypatch):
    from harness.storage.postgres import PgRepositories

    repositories = PgRepositories.from_dsn(pg_dsn)
    system = _system(tmp_path, repositories, Clock())
    try:
        async with system.lifespan(), clients(system) as (api, _, _):
            _, cid, device, binding = await _paired_conversation(api)
            original, artifact = await _original_result(system, api, cid)
            prepared = await _prepare(api, device, _target(cid, original, artifact, binding))
            entered = asyncio.Event()
            grant = system.dialogue.device_exports._grant

            async def observed_grant(*args):
                entered.set()
                return await grant(*args)

            monkeypatch.setattr(system.dialogue.device_exports, "_grant", observed_grant)
            decision = None
            try:
                async with system.dialogue.store.transaction() as tx:
                    await tx.owned("conversations", cid, ACTOR, lock=True)
                    decision = asyncio.create_task(_approved(api, device, prepared))
                    await asyncio.wait_for(entered.wait(), timeout=6)
                    # A workspace page or evidence claim follows this order.
                    # Approving the export must not already hold the device
                    # while waiting for the original conversation.
                    await asyncio.wait_for(tx.get("local_devices", binding["device_id"], lock=True), timeout=3)
            finally:
                if decision is not None:
                    await asyncio.wait_for(decision, timeout=6)
    finally:
        await repositories.close()


async def test_verified_project_export_is_bound_to_destination_and_single_receipt(repos, tmp_path):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, same, other):
        project, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        target = _target(cid, receipt, artifact, binding)
        original_task = await system.tasks.get(ACTOR.scope_id, receipt["task_id"])
        original_bytes = (await api.get("/artifacts/" + artifact)).content
        assert original_bytes == ANSWER.encode()
        digest = sha256(original_bytes).hexdigest()

        catalogue = await api.get("/dialogue/skills")
        assert catalogue.json()["device_export"] == 1
        prepared = await _prepare(api, device, target)
        assert prepared["format"] == "txt"
        assert prepared["row_count"] == 2
        assert prepared["size_bytes"] == len(original_bytes) and prepared["sha256"] == digest
        assert prepared.get("deadline")
        assert ANSWER not in str(prepared) and device not in str(prepared)
        assert _operation(await _prepare(api, device, target)) == _operation(prepared)
        mismatched = await api.post(
            EXPORTS + "/prepare",
            headers=_auth(device) | {"Idempotency-Key": "single-export"},
            json=target | {"destination_digest": OTHER_DESTINATION},
        )
        assert mismatched.status_code == 409, mismatched.text

        resource = f"/conversations/{cid}/device-exports/{prepared['export_id']}"
        assert (await api.get(resource)).status_code == 200
        assert (await same.get(resource)).status_code == 404
        assert (await other.get(resource)).status_code == 404
        assert (await _post(api, device, "content", prepared)).status_code == 409
        assert (await _post(api, device, "begin-write", prepared)).status_code == 409
        stale = prepared | {"request_hash": OTHER_DESTINATION}
        assert (await _post(api, device, "decision", stale, decision="approve")).status_code == 409

        decision = await _approved(api, device, prepared)
        assert _operation(await _approved(api, device, prepared)) == _operation(decision)
        for actor in ("same-scope", "other-scope"):
            cross_user = await api.post(EXPORTS + "/content", headers=_auth(device, actor), json=_operation(prepared))
            assert cross_user.status_code == 404
        _, different_device = await _exchange(api, await _issue(api, project))
        assert (await _post(api, different_device, "content", prepared)).status_code == 404

        downloaded = await _post(api, device, "content", prepared)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == original_bytes
        assert "no-store" in downloaded.headers["Cache-Control"]
        assert downloaded.headers["X-Content-Hash"] == "sha256:" + digest
        first, duplicate = await asyncio.gather(*(_post(api, device, "begin-write", prepared) for _ in range(2)))
        assert first.status_code == duplicate.status_code == 200, (first.text, duplicate.text)
        issued = first.json()
        assert issued["status"] == "writing" and issued["write_expires_at"] and issued["permit"]
        assert duplicate.json() == issued
        assert issued["permit"] not in (await api.get(resource)).text
        permit = issued["permit"]
        invalid_permit = permit[:-1] + ("0" if permit[-1] != "0" else "1")
        assert (await _post(api, device, "receipt", prepared, permit=invalid_permit, outcome="written",
                            sha256=digest)).status_code == 404
        assert (await _post(api, device, "receipt", prepared, permit=issued["permit"], outcome="written",
                            sha256=OTHER_DESTINATION)).status_code == 400

        # Concurrent delivery of an identical device receipt can only finalize
        # the existing export. Neither request may restart the original Task.
        async def report():
            return await _post(api, device, "receipt", prepared, permit=issued["permit"], outcome="written", sha256=digest)

        first_report, repeated_report = await asyncio.gather(report(), report())
        assert first_report.status_code == repeated_report.status_code == 200, first_report.text
        assert first_report.json() == repeated_report.json()
        assert first_report.json()["status"] == "written"
        different = await _post(api, device, "receipt", prepared, permit=issued["permit"], outcome="conflict")
        assert different.status_code == 409, different.text
        assert (await api.get(resource)).json()["status"] == "written"
        assert await system.tasks.get(ACTOR.scope_id, receipt["task_id"]) == original_task
        assert await system.worker().run_once() is None


async def test_prepared_export_from_before_row_counts_remains_replayable(repos, tmp_path, monkeypatch):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, _, _other):
        _, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        target = _target(cid, receipt, artifact, binding)
        exports = system.dialogue.device_exports
        source = exports._source

        async def legacy_source(*args):
            conv, metadata, data = await source(*args)
            metadata.pop("row_count")
            return conv, metadata, data

        with monkeypatch.context() as patch:
            patch.setattr(exports, "_source", legacy_source)
            old = await _prepare(api, device, target)
        assert "row_count" not in old
        assert _operation(await _prepare(api, device, target)) == _operation(old)
        await _approved(api, device, old)
        assert (await _post(api, device, "content", old)).content == ANSWER.encode()


async def test_export_rechecks_download_bytes_against_approved_digest(repos, tmp_path, monkeypatch):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, _, _other):
        _, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        target = _target(cid, receipt, artifact, binding)
        prepared = await _prepare(api, device, target)
        await _approved(api, device, prepared)
        exports = system.dialogue.device_exports
        original = exports._original

        async def altered(actor, row):
            data = await original(actor, row)
            return data.replace(b"42", b"43")

        monkeypatch.setattr(exports, "_original", altered)
        refused = await _post(api, device, "content", prepared)
        assert refused.status_code == 409
        assert refused.headers["content-type"].startswith("application/json")
        monkeypatch.setattr(exports, "_original", original)
        assert (await _post(api, device, "content", prepared)).content == ANSWER.encode()


async def test_export_prepare_requires_real_owner_device_and_verified_reply_link(repos, tmp_path):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        _, another_cid, another_device, another_binding = await _paired_conversation(api)
        _, another_artifact = await _original_result(system, api, another_cid)
        target = _target(cid, receipt, artifact, binding)
        key = {"Idempotency-Key": "owner-project"}
        response = await api.post(EXPORTS + "/prepare", json=target, headers=_bearer(device) | key)
        assert response.status_code == 401, response.text
        for actor in ("same-scope", "other-scope"):
            response = await api.post(EXPORTS + "/prepare", json=target, headers=_auth(device, actor) | key)
            assert response.status_code == 404, response.text
        response = await api.post(EXPORTS + "/prepare", json=target, headers=_auth(another_device) | key)
        assert response.status_code == 404, response.text
        pending = await _register(api, device, directory=SECOND_DIRECTORY)
        assert pending["status"] == "pending"
        for changes in (
            {"artifact_id": another_artifact},
            {"binding_id": another_binding["id"]},
            {"binding_id": pending["id"]},
            {"conversation_id": another_cid},
        ):
            response = await api.post(EXPORTS + "/prepare", json=target | changes, headers=_auth(device) | key)
            assert response.status_code == 404, (changes, response.text)
        user_message = await api.post(EXPORTS + "/prepare", json=target | {"message_id": receipt["message_id"]},
                                      headers=_auth(device) | key)
        assert user_message.status_code == 400
        assert (await _prepare(api, device, target, key="owner-project"))["sha256"] == sha256(ANSWER.encode()).hexdigest()


async def test_export_cancel_or_revocation_before_permission_prevents_any_download_or_write(repos, tmp_path):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        target = _target(cid, receipt, artifact, binding)
        cancelled = await _prepare(api, device, target, key="cancelled")
        denied = await _post(api, device, "decision", cancelled, decision="cancel")
        assert denied.status_code == 200
        assert denied.json()["status"] in {"canceled", "cancelled"}
        assert (await _post(api, device, "decision", cancelled, decision="approve")).status_code == 409
        assert (await _post(api, device, "begin-write", cancelled)).status_code == 409
        assert (await _post(api, device, "content", cancelled)).status_code == 409

        revoked = await _prepare(api, device, target, key="revoked")
        await _approved(api, device, revoked)
        removed = await api.delete(f"/projects/{project}/workspaces/{binding['id']}")
        assert removed.status_code == 200
        assert (await _post(api, device, "content", revoked)).status_code == 404
        assert (await _post(api, device, "begin-write", revoked)).status_code == 404
        assert (await api.get("/artifacts/" + artifact)).content == ANSWER.encode()


async def test_workspace_revoke_after_issue_blocks_new_permission_but_accepts_its_existing_receipt(repos, tmp_path):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        prepared = await _prepare(api, device, _target(cid, receipt, artifact, binding))
        await _approved(api, device, prepared)
        first = await _post(api, device, "begin-write", prepared)
        assert first.status_code == 200, first.text
        issued = first.json()
        assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        assert (await _post(api, device, "begin-write", prepared)).status_code == 404
        assert (await _post(api, device, "content", prepared)).status_code == 404
        resource = f"/conversations/{cid}/device-exports/{prepared['export_id']}"
        status = await api.get(resource)
        assert status.status_code == 200 and status.json()["status"] == "unknown"
        reconciled = await _post(api, device, "receipt", prepared, permit=issued["permit"], outcome="written",
                                 sha256=prepared["sha256"])
        assert reconciled.status_code == 200 and reconciled.json()["status"] == "written", reconciled.text
        assert (await api.get(resource)).json()["status"] == "written"
        assert (await _post(api, device, "content", prepared)).status_code == 404


async def test_device_revocation_between_authentication_and_receipt_keeps_unknown(repos, tmp_path, monkeypatch):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        prepared = await _prepare(api, device, _target(cid, receipt, artifact, binding))
        await _approved(api, device, prepared)
        issued = await _post(api, device, "begin-write", prepared)
        assert issued.status_code == 200, issued.text
        permit = issued.json()["permit"]

        authenticated, release = asyncio.Event(), asyncio.Event()
        authenticate = system.local_devices.authenticate

        async def pause_after_authentication(token):
            granted = await authenticate(token)
            authenticated.set()
            await release.wait()
            return granted

        monkeypatch.setattr(system.local_devices, "authenticate", pause_after_authentication)
        posting = asyncio.create_task(_post(api, device, "receipt", prepared, permit=permit,
                                            outcome="written", sha256=prepared["sha256"]))
        try:
            await asyncio.wait_for(authenticated.wait(), 5)
            revoked = await api.delete(f"/me/devices/{binding['device_id']}")
            assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
        finally:
            release.set()
            settlement = await asyncio.wait_for(posting, 5)
        assert settlement.status_code in {401, 404}, settlement.text
        status = await api.get(f"/conversations/{cid}/device-exports/{prepared['export_id']}")
        assert status.status_code == 200
        assert status.json()["status"] == "unknown" and status.json().get("receipt") is None


async def test_verified_analysis_offers_only_the_safe_csv_cited_by_report_numbers(repos, tmp_path):
    def answer(context):
        refs = query_refs(context)
        assert len(refs) == 3, tool_texts(context)
        accepted, formula, _ = refs
        april = annotated("9", outlet("april", accepted, "seats", 0, "2030-04"))
        may = annotated("9", outlet("may", formula, "seats", 0, "2030-05"))
        return write(f"2030-04 座位数 {april}。\n\n2030-05 座位数 {may}。")

    model = ScriptedModelAdapter()
    system = _system(tmp_path, repos, Clock(), model=model)
    async with system.lifespan(), clients(system) as (api, same, _):
        project, cid, device, binding = await _paired_conversation(api)
        uploaded = await api.post(f"/foreground/projects/{project}/uploads", params={"filename": "seats.csv"},
                                  content=b"seats\n2\n7\n", headers={"Idempotency-Key": "seats-v1"})
        assert uploaded.status_code == 201, uploaded.text
        source, = (await api.get(f"/projects/{project}/sources")).json()["items"]
        assert source["id"] == uploaded.json()["source_id"]
        model._script.extend([
            tool_step(("data.connect", {"path": source["path"], "name": "capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, SUM(seats) AS seats FROM capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-05' AS period, SUM(seats) AS seats, '=2+2' AS note FROM capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, SUM(seats) + 100 AS seats FROM capacity"})),
            answer,
            lambda context: result(context, "recompute"),
        ])
        submitted = await send(api, cid, "按当前数据统计 2030-04 和 2030-05 的座位数。", "analyse", mode="analysis",
                               source_ids=[source["id"]])
        assert submitted.status_code == 202, submitted.text
        receipt = submitted.json()
        finished = await system.worker().run_once()
        assert finished.status is TaskStatus.SUCCEEDED, finished.error
        task = await system.tasks.get(ACTOR.scope_id, receipt["task_id"])
        reader = AnalysisEvidence(task, system.artifacts, repos.artifacts,
                                  await repos.actions.list_for_task(task.id))
        refs = query_refs(model.calls[-1])
        csv_ref, formula_ref, uncited_ref = [(await reader.table(ref)).record.csv_ref for ref in refs]
        verdicts = await repos.verifications.list_for_task(task.id)
        checked = {ref for verdict in verdicts if verdict.status is VerificationStatus.PASSED
                   for check in verdict.checks if check.id == "report_numbers" for ref in check.evidence_refs}
        assert set(refs[:2]).issubset(checked) and refs[2] not in checked

        choices = f"/conversations/{cid}/messages/{receipt['reply_id']}/device-export-sources"
        offered = await api.get(choices)
        assert offered.status_code == 200, offered.text
        available = {item["artifact_id"]: item for item in offered.json()["items"]}
        assert available[csv_ref]["format"] == "csv"
        assert finished.result_ref in available
        assert not {formula_ref, uncited_ref}.intersection(available)
        assert (await same.get(choices)).status_code == 404

        for unsafe in (formula_ref, uncited_ref):
            refused = await api.post(EXPORTS + "/prepare", headers=_auth(device) | {"Idempotency-Key": "unsafe"},
                                     json=_target(cid, receipt, unsafe, binding))
            assert refused.status_code == 404, refused.text
        prepared = await _prepare(api, device, _target(cid, receipt, csv_ref, binding))
        assert prepared["row_count"] == 1
        await _approved(api, device, prepared)
        downloaded = await _post(api, device, "content", prepared)
        assert downloaded.status_code == 200, downloaded.text
        original = (await system.artifacts.read(csv_ref, ACTOR)).content
        assert downloaded.content == original
        assert list(csv.reader(StringIO(downloaded.text))) == [["period", "seats"], ["2030-04", "9"]]
        assert downloaded.headers["X-Content-Hash"] == "sha256:" + sha256(original).hexdigest()


async def test_expired_write_permission_becomes_unknown_and_does_not_issue_a_new_one(repos, tmp_path):
    clock = Clock()
    system = _system(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        prepared = await _prepare(api, device, _target(cid, receipt, artifact, binding))
        await _approved(api, device, prepared)
        first = await _post(api, device, "begin-write", prepared)
        assert first.status_code == 200, first.text
        issued = first.json()
        assert issued["status"] == "writing" and issued["permit"]
        clock.advance(60)

        resource = f"/conversations/{cid}/device-exports/{prepared['export_id']}"
        status = await api.get(resource)
        assert status.status_code == 200 and status.json()["status"] == "unknown"
        renewed = await _post(api, device, "begin-write", prepared)
        assert renewed.status_code == 409
        assert (await api.get(resource)).json()["status"] == "unknown"
        assert await system.worker().run_once() is None


async def test_export_flag_defaults_off_without_changing_existing_project_view(repos, tmp_path):
    system = _system(tmp_path, repos, Clock(), enabled=False)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        assert "device_export" not in (await api.get("/dialogue/skills")).json()
        requested = await api.post(
            EXPORTS + "/prepare", headers=_auth(device) | {"Idempotency-Key": "flag-off"},
            json=_target(cid, receipt, artifact, binding),
        )
        assert requested.status_code in {401, 404}, requested.text
        assert (await api.get("/artifacts/" + artifact)).content == ANSWER.encode()
