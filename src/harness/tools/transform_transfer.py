"""A byte-bounded private parser-to-API transport for derived Parquet."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import socket
import stat
import struct
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import HarnessError
from .connectors.data import MAX_SOURCE_BYTES
from .parse_client import MAX_REQUEST_BYTES

SOCKET_ENV = "DARAOS_HARNESS_TRANSFORM_SOCKET"
CHUNK_BYTES = 1024 * 1024
TRANSFER_SECONDS = 120
log = logging.getLogger(__name__)


class SampleColumn(BaseModel):
    name: str = Field(max_length=128)
    type: str = Field(max_length=96)


class NodeSample(BaseModel):
    column_count: int = Field(ge=1)
    row_count: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    columns: list[SampleColumn] = Field(min_length=1, max_length=8)
    rows: list[Annotated[list[Annotated[str, Field(max_length=64)] | None], Field(max_length=8)]] = Field(max_length=3)


class StageModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=48)
    status: str = Field(pattern=r"^ok$")
    row_count: int = Field(ge=0)
    warnings: list[str] = Field(max_length=128)
    sample: NodeSample | None = None
    upstream: list[Annotated[str, Field(max_length=56)]] | None = Field(default=None, max_length=28)


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size_bytes: int = Field(gt=0, le=MAX_SOURCE_BYTES)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    pipeline_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    models: list[StageModel] = Field(min_length=1, max_length=16)
    source_samples: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")], NodeSample] = Field(default_factory=dict, max_length=12)


class Header(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_id: str = Field(min_length=1, max_length=256)
    task_id: str = Field(min_length=1, max_length=256)
    attempt_id: str = Field(min_length=1, max_length=256)
    action_id: str = Field(min_length=1, max_length=256)
    result: StageResult


def _checked_file(directory, result):
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("result.parquet", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=root)
    finally:
        os.close(root)
    file = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != result.size_bytes:
            raise ValueError("transform sandbox returned an invalid output file or size")
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        if digest != result.sha256:
            raise ValueError("transform sandbox output digest differs from its receipt")
        file.seek(0)
        return file
    except BaseException:
        file.close()
        raise


async def send_output(request, result, directory):
    path = os.environ.get(SOCKET_ENV)
    if not path:
        raise ValueError("private transform API transfer socket is not configured")
    header = Header(scope_id=request.scope_id, task_id=request.task_id, attempt_id=request.attempt_id,
                    action_id=request.action_id, result=result)
    file = await asyncio.to_thread(_checked_file, directory, header.result)
    with file:
        async with asyncio.timeout(TRANSFER_SECONDS):
            reader, writer = await asyncio.open_unix_connection(path, limit=MAX_REQUEST_BYTES)
            try:
                writer.write(header.model_dump_json().encode() + b"\n")
                await writer.drain()
                ready = json.loads(await reader.readline())
                if ready != {"ready": True}:
                    raise ValueError(ready.get("invalid", "private transform API did not accept the receipt"))
                remaining = header.result.size_bytes
                while remaining:
                    chunk = await asyncio.to_thread(file.read, min(CHUNK_BYTES, remaining))
                    if not chunk:
                        raise ValueError("sandbox output ended before the admitted size")
                    writer.write(chunk)
                    await writer.drain()
                    remaining -= len(chunk)
                reply = json.loads(await reader.readline())
                if "receipt" not in reply:
                    raise ValueError(reply.get("invalid", "private transform API did not return a receipt"))
                return reply["receipt"]
            finally:
                writer.close()
                await writer.wait_closed()


@asynccontextmanager
async def serve_private(service):
    """Only the API mounts the receiving end; the Worker never sees this volume."""
    setting = os.environ.get(SOCKET_ENV)
    if not setting:
        yield
        return
    import fcntl

    path = Path(setting)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    server = gc = None
    handlers = set()

    async def collect():
        while True:
            try:
                await service.collect_prepared()
            except (HarnessError, OSError) as exc:
                log.warning("derived preparation cleanup failed: %s", exc)
            await asyncio.sleep(60)

    async def receive(reader, writer):
        handler = asyncio.current_task()
        handlers.add(handler)
        try:
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("3i", peer)
            if uid != 0:
                raise PermissionError("private transfer requires the parser control service")
            async with asyncio.timeout(TRANSFER_SECONDS):
                header = Header.model_validate_json(await reader.readline())
                coordinates = (header.scope_id, header.task_id, header.attempt_id, header.action_id)
                task, args = await service.authorized_action(*coordinates)
                await service.plan(task, args)
                writer.write(b'{"ready":true}\n')
                await writer.drain()

                async def chunks():
                    remaining = header.result.size_bytes
                    while remaining:
                        chunk = await reader.readexactly(min(remaining, CHUNK_BYTES))
                        remaining -= len(chunk)
                        yield chunk

                receipt = await service.accept_output(*coordinates, header.result.model_dump(), chunks())
                writer.write(json.dumps({"receipt": receipt}).encode() + b"\n")
                await writer.drain()
        except (HarnessError, OSError, ValueError, KeyError, asyncio.IncompleteReadError) as exc:
            writer.write(json.dumps({"invalid": str(exc)[:1000]}).encode() + b"\n")
        finally:
            writer.close()
            handlers.discard(handler)

    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise ValueError("private transfer path is not a socket")
            path.unlink()
        server = await asyncio.start_unix_server(receive, path=path, limit=MAX_REQUEST_BYTES)
        path.chmod(0o600)
        async with server:
            gc = asyncio.create_task(collect())
            yield
    finally:
        pending = list(handlers)
        if gc:
            pending.append(gc)
        for handler in pending:
            handler.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if server is not None:
            path.unlink(missing_ok=True)
        os.close(handle)
