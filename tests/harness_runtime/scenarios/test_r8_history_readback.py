"""Exercise long historical reads through the normal dialogue API and Worker."""

import json

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup


@pytest.mark.asyncio
async def test_escaped_history_keeps_a_usable_cursor_and_exact_answer(repos, tmp_path):
    original = '首段 ' + ('\\"雨夜☂' * 1380) + ' 尾部-版本202'
    request = "故障码原始记录 " + "\\" * 2600
    model = ScriptedModelAdapter([result_step(original)])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        first = await response_json(send(api, cid, request, "long-r8-original"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        ref = f"turn:{first['message_id'].split(':')[0]}@{first['task_id']}"
        received = []

        def resume(context):
            latest = [message["content"] for message in context.messages if message["role"] == "tool"][-1]
            assert "[truncated]" not in latest
            payload = json.loads(latest.splitlines()[1])
            assert payload["ref"] == ref and payload["user_truncated"]
            assert not payload["read_limit_reached"]
            offset = sum(map(len, received))
            excerpt = payload["answer"]
            assert excerpt and original[offset:].startswith(excerpt)
            received.append(excerpt)
            if payload["next_offset"] is None:
                assert "".join(received) == original
                return result_step("已核对全部原始记录。")
            assert payload["next_offset"] == offset + len(excerpt)
            return tool_step(("dialogue.read_history", {"ref": ref, "offset": payload["next_offset"]}))

        model._script.extend([tool_step(("dialogue.read_history", {"ref": ref})), *([resume] * 6)])
        await response_json(send(api, cid, "重读上次故障码原始记录。", "long-r8-followup", reply_to=first["reply_id"]))
        report = await system.worker().run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error
        assert len(received) >= 3 and "".join(received) == original
