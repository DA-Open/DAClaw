"""Read-only website and explicit local workbench capability."""
import pytest

from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_research_evaluations import BASE, build

pytestmark = pytest.mark.asyncio
BOARD = BASE + "/workbench"


async def test_browser_only_reads_its_scores_and_cannot_run_legacy_tasks(tmp_path, repos):
    system, runner = build(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, peer, _):
        assert (await api.get(BOARD, headers={"Authorization": ""})).status_code == 401
        web = {"Origin": "http://127.0.0.1", "Idempotency-Key": "no",
               "X-Dara-Desktop-Eval": "true", "Sec-Fetch-Site": "same-origin"}
        for route, payload in (
            ("/workbench", {"action": "cancel", "id": "batch_" + "1" * 32}),
            ("/runs", {"cases": ["memory"]}),
            ("/formal/runs", {"suite": "sheet", "confirm_paid": True}),
            ("/runs/eval_ff/cancel", {}), ("/formal/runs/eval_ff/cancel", {}),
        ):
            assert (await api.post(BASE + route, json=payload, headers=web)).status_code == 403
        assert runner.calls == []
        response = await api.get(BOARD)
        assert "no-store" in response.headers["cache-control"]
        assert response.json() == {"mode": "viewer", "results": []}
        assert (await peer.get(BOARD)).json() == response.json()


async def test_remote_clients_cannot_invoke_the_internal_fixed_case_runner(tmp_path, repos):
    import httpx
    from harness.api.app import create_app
    from harness.api.auth import TokenAuth, token_digest

    system, runner = build(tmp_path, repos)
    auth = TokenAuth([{"sha256": token_digest("private"), "scope_id": "test", "actor_id": "remote"}])
    transport = httpx.ASGITransport(app=create_app(system, auth), client=("192.0.2.10", 5300))
    async with system.lifespan(), httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": "Bearer private", "Idempotency-Key": "internal"}
        result = await client.post(BASE + "/runs", json={"cases": ["memory"]}, headers=headers)
        assert result.status_code == 403
        assert runner.calls == []


async def test_legacy_whole_task_failure_is_a_grade_and_history_is_actor_only(tmp_path, repos):
    from .test_research_formal_evaluations import request, wired

    system, _, _ = wired(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, peer, _):
        record = await request(api, "owned", "sheet")
        assert record.status_code == 202
        await system.scheduler.tick()
        board = (await api.get(BOARD)).json()
        row, = board["results"]
        assert row["graded"] == row["submitted"] == 1 and row["kind"] == "task"
        assert row["passed"] == 0
        assert row["source"] == "formal" and not row.get("can_reveal")
        assert "submission_sha256" not in row and "task" not in row
        assert (await peer.get(BOARD)).json()["results"] == []


async def test_browser_pairing_does_not_grant_job_control_or_folder_registration(tmp_path, repos):
    import httpx
    from fastapi import FastAPI

    from harness.api.app import create_app
    from harness.api.auth import TokenAuth, token_digest
    from scripts.harness.desktop_evaluations import DesktopEvaluations
    from scripts.harness.desktop_local_runtime import _managed_browser

    from ..fakes import ACTOR
    from .test_local_personal_session import MUTATION, ORIGIN, OWNER, PREFIX

    system, _ = build(tmp_path, repos)
    lab = DesktopEvaluations(ACTOR, tmp_path / "eval", None, features=None)
    system.research_evaluations.local = lab
    auth = TokenAuth([{"sha256": token_digest("owner-fixture"), "scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id}])
    api = create_app(system, auth)
    shell = FastAPI()
    shell.mount(PREFIX, api)
    gateway = _managed_browser(shell, api, "owner-fixture", ORIGIN, tmp_path / "browser.sqlite", lab)
    transport = httpx.ASGITransport(app=gateway)
    url = ORIGIN.replace("http:", "https:")
    pick = "/_dara/evaluation-folder"
    payload = {"path": str(tmp_path), "purpose": "dataset"}
    async with (
        system.lifespan(),
        httpx.AsyncClient(transport=transport, base_url=url, headers=OWNER | {"origin": ORIGIN}) as native,
        httpx.AsyncClient(transport=transport, base_url=url, headers=OWNER | MUTATION) as app,
        httpx.AsyncClient(transport=transport, base_url=url, headers=MUTATION) as web,
    ):
        code = (await app.post(PREFIX + "/me/browser-pairing/code")).json()["code"]
        assert (await web.post(PREFIX + "/me/browser-pairing", json={"code": code})).status_code == 200
        for client in web, app:
            assert (await client.post(pick, json=payload)).status_code == 403
        assert (await native.post(pick, json=payload, headers={"origin": "https://other.invalid"})).status_code == 403
        assert (await native.post(pick, json=payload | {"extra": 42})).status_code == 400
        assert (await native.post(pick, json=payload | {"path": "a" * 8192})).status_code == 400
        result = await native.post(pick, json=payload)
        assert result.status_code == 200 and result.json()["label"] == tmp_path.name
        desktop = (await app.get(PREFIX + BOARD)).json()
        assert desktop["mode"] == "desktop" and len(desktop["benchmarks"]) == 24
        assert desktop["model_source"] is None and desktop["model"] == "gpt-6.2-sol"
        assert (await web.get(PREFIX + BOARD)).json() == {"mode": "viewer", "results": []}
        data = {"action": "inspect", "dataset_ref": result.json()["ref"], "suite": "gaia"}
        assert (await app.post(PREFIX + BOARD, json=data)).json()["available"] == 0
        assert (await app.post(PREFIX + BOARD, json=data | {"path": str(tmp_path)})).status_code == 400
        assert (await web.post(PREFIX + BOARD, json=data)).status_code == 403
        assert (await web.post(PREFIX + BASE + "/runs", json={"cases": ["memory"]})).status_code == 403
        assert (await app.post(PREFIX + BOARD, json={"action": "start", "plan_id": "plan_" + "1" * 32,
                                                    "confirm_paid": True})).status_code == 400
