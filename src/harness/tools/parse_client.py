"""Worker-side protocol for the deployment's dedicated parser socket."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from ..contracts import AuthorizedCall, Task
from .local_process import LocalProcessTerminated

IMAGE_VARIABLE = "DARAOS_HARNESS_SQL_CONTAINER_IMAGE"
SOCKET_VARIABLE = "DARAOS_HARNESS_PARSER_SOCKET"
MAX_REQUEST_BYTES = 1024 * 1024
MAX_REPLY_BYTES = 32 * 1024 * 1024
DEFAULT_SOCKET = Path("/run/harness-parser/parse.sock")


def parser_image():
    return os.environ.get(IMAGE_VARIABLE)


def parser_socket():
    return Path(os.environ.get(SOCKET_VARIABLE) or DEFAULT_SOCKET)


class ParserContainerOOM(LocalProcessTerminated):
    """The container engine reported an OOM kill."""


async def _exchange(request, timeout):
    data = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("parser request exceeds its size limit")
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(parser_socket(), limit=MAX_REPLY_BYTES)
            try:
                writer.write(data)
                await writer.drain()
                response = await reader.readline()
                if not response:
                    raise LocalProcessTerminated("parser disconnected before returning a result")
                return json.loads(response)
            finally:
                writer.close()
    except TimeoutError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise LocalProcessTerminated(f"parser transport failed: {exc}") from exc


async def parser_ready():
    image = parser_image()
    if not image:
        return
    reply = await _exchange({"operation": "ready"}, 5)
    if reply != {"image": image}:
        raise LocalProcessTerminated("parser service did not validate the configured image")


async def run_parser(operation, payload, authority: AuthorizedCall | Task | None, *, timeout):
    if authority is None:
        raise ValueError("configured parser requires a task or registered action")
    if isinstance(authority, AuthorizedCall):
        scope, task, attempt, action = authority.scope_id, authority.task_id, authority.attempt_id, authority.action_id
    else:
        scope, task, attempt, action = authority.scope_id, authority.id, authority.current_attempt_id, None
    reply = await _exchange({"operation": operation, "scope_id": scope, "task_id": task,
                             "attempt_id": attempt, "action_id": action, "payload": payload}, timeout + 10)
    if "container_oom" in reply:
        raise ParserContainerOOM(reply["container_oom"])
    if "timeout" in reply:
        raise TimeoutError(reply["timeout"])
    if "stopped" in reply:
        raise LocalProcessTerminated(reply["stopped"])
    return reply
