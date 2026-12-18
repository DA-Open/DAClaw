"""Only the current run of a visible turn may expose its result."""
import pytest

from harness.contracts import NotFound, TaskStatus, new_id
from harness.runtime.models import ScriptedModelAdapter, result_step

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


async def test_task_binding_requires_current_run_and_live_owner(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter([result_step(" ")]))
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        first = await response_json(send(api, cid, "try again", "first"))
        assert (await system.worker().run_once()).status is TaskStatus.FAILED
        task = await repos.tasks.get(ACTOR.scope_id, first["task_id"])
        check = system.dialogue.check_task
        await check(ACTOR, task)
        for field in ("actor_id", "scope_id"):
            with pytest.raises(NotFound):
                await check(ACTOR.model_copy(update={field: "other"}), task)
        with pytest.raises(NotFound):
            await check(ACTOR, task.model_copy(update={"id": new_id("task")}))

        retry_url = f"/conversations/{cid}/messages/{first['message_id']}/retry"
        retry = await response_json(api.post(retry_url, headers={"Idempotency-Key": "second"}))
        current = await repos.tasks.get(ACTOR.scope_id, retry["task_id"])
        await check(ACTOR, current)
        with pytest.raises(NotFound):
            await check(ACTOR, task)
        await response_json(api.delete(f"/conversations/{cid}"))
        with pytest.raises(NotFound):
            await check(ACTOR, current)


async def test_clearing_during_answer_read_hides_result_and_blocks_stale_page(repos, tmp_path, monkeypatch):
    system = setup(tmp_path, repos, ScriptedModelAdapter([result_step("private answer")]))
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        await response_json(send(api, cid, "question", "first"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        dialogue = system.dialogue
        conversation, (row,) = await dialogue.store.page(ACTOR, cid)
        read = dialogue.display_answer
        answers = []

        async def clear_after_read(*args):
            result = await read(*args)
            answers.append(result[0])
            await response_json(api.post(f"/conversations/{cid}/clear"))
            return result

        monkeypatch.setattr(dialogue, "display_answer", clear_after_read)
        for _ in range(2):
            _, answer = await dialogue.render(ACTOR, conversation, row)
            assert answer["status"] == "unavailable"
            assert "text" not in answer and "result_ref" not in answer
        assert answers == ["private answer"]
