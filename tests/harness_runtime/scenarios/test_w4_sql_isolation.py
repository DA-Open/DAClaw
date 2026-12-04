"""Bounded executor checks with an ordinary query and controlled failure signals."""
import asyncio
import sys
from unittest.mock import patch

import pytest

from harness.runtime.models import result_step, tool_step
from harness.tools.connectors import data
from harness.tools.connectors.data_sql import SQL_ADDRESS_SPACE_BYTES
from harness.tools.local_process import LocalProcessTerminated
from scripts.harness.sim_pilot import LoopbackFeishu

from .test_w4_http_ops import ApiPilot, SQL, backend, response_json  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_w4_sql_executor_has_a_bounded_linux_address_space():
    if sys.platform != "linux":
        return
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import resource; from harness.tools.connectors.data_sql import limit_address_space; "
        "limit_address_space(); print(*resource.getrlimit(resource.RLIMIT_AS))",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(child.communicate(), 10)
    assert child.returncode == 0, stderr.decode()
    assert list(map(int, stdout.split())) == [SQL_ADDRESS_SPACE_BYTES] * 2


@pytest.mark.parametrize(("failure", "code", "detail"), [
    ("memory", "limits_exceeded", "exhausted its memory"),
    ("signal", "tool_error", "terminated by signal"),
    ("timeout", "deadline_exceeded", "exceeded its time limit"),
])
async def test_w4_sql_failure_is_recorded_and_worker_handles_next_task(backend, tmp_path, failure, code, detail):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running() as api:
            execute = data.run_local_module

            async def one_failure(module, request, **options):
                if "statements" not in request:
                    return await execute(module, request, **options)
                if failure == "memory":
                    return {"memory_limit": "SQL engine exhausted its memory allowance"}
                if failure == "signal":
                    raise LocalProcessTerminated("local data process was terminated by signal 9")
                raise TimeoutError("controlled time limit")

            pilot.script.steps.extend((
                tool_step(("data.connect", {"path": str(pilot.path)})),
                tool_step(("data.query", {"sql": SQL})),
                result_step("没有查询证据。", {}),
            ))
            with patch.object(data, "run_local_module", side_effect=one_failure):
                task = await pilot.task(api, f"sql-{failure}")
                assert task["status"] == "failed"
                assert task["error"]["code"] == "verification_failed"
                trace = await response_json(api.get(f"/tasks/{task['task_id']}/trace"))
                [step] = [step for step in trace["steps"]
                          if step.get("tool") == "data.query" and step.get("status") == "failed"]
                tool = await response_json(api.get(f"/artifacts/{step['result_ref']}"))
                assert tool["error"]["code"] == code and detail in tool["error"]["message"]

            pilot.script.analysis([pilot.path], [SQL])
            next_task = await pilot.task(api, "following-query")
            assert next_task["status"] == "succeeded", next_task["error"]
            assert not peer.requests
