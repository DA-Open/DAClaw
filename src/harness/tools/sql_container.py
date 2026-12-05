"""Optional Docker backend for the same disposable, read-only SQL executor."""
import asyncio
import csv
import io
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

from .local_process import LocalProcessTerminated, _exchange

OWNER_LABEL = "org.da-open.daraos.sql-run"


def _mount(source, destination):
    text = io.StringIO()
    csv.writer(text, lineterminator="").writerow(
        ("type=bind", f"source={source}", f"target={destination}", "readonly"))
    return text.getvalue()


def _staged_request(request):
    mounts = {}
    options = []

    def register(raw):
        path = Path(raw).resolve(strict=True)
        if not path.is_file():
            raise ValueError("SQL container accepts only registered files")
        if path not in mounts:
            target = f"/inputs/{len(mounts)}{path.suffix}"
            mounts[path] = target
            options.extend(("--mount", _mount(path, target)))
            wal = path.with_name(path.name + ".wal")
            if path.suffix.lower() in {".ddb", ".duckdb"} and wal.is_file():
                options.extend(("--mount", _mount(wal, target + ".wal")))
        return mounts[path]

    def sources(rows):
        return [row | {"path": register(row["path"])} for row in rows]

    if "statements" in request:
        staged = request | {"sources": sources(request["sources"]),
                            "digests": {register(path): digest for path, digest in request["digests"].items()}}
    else:
        staged = request | {"path": register(request["path"]), "catalog": sources(request["catalog"])}
    return staged, options


async def _control(*args):
    child = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(child.communicate(), timeout=20)
    except (TimeoutError, asyncio.CancelledError):
        if child.returncode is None:
            child.kill()
        await child.communicate()
        raise
    return child.returncode, stdout.decode().strip(), stderr.decode(errors="replace")


async def _inspect(name, owner):
    rc, output, error = await _control("container", "inspect", "--format",
        '{{.Id}} {{index .Config.Labels "' + OWNER_LABEL + '"}}', name)
    if rc == 0:
        container, _, label = output.partition(" ")
        if label != owner:
            raise LocalProcessTerminated("could not establish ownership of the SQL container")
        return container
    if "No such container" not in error and "No such object" not in error:
        raise LocalProcessTerminated("could not establish whether the SQL container stopped")
    return ""


async def _remove(name, owner):
    container = await _inspect(name, owner)
    if container:
        await _control("rm", "-f", container)
        if await _inspect(container, owner):
            raise LocalProcessTerminated("SQL container did not stop")


async def run_sql_container(image, request, *, timeout):
    if sys.platform != "linux":
        raise ValueError("the Docker SQL backend requires a Linux host")
    staged, mounts = _staged_request(request)
    owner = uuid4().hex
    name = f"daraos-sql-{owner}"
    uid = os.getuid() or 65534
    gid = os.getgid() or 65534
    child = None
    try:
        rc, container, _ = await _control(
            "create", "--rm", "-i", "--pull=never", "--name", name, "--label", f"{OWNER_LABEL}={owner}",
            "--network", "none", "--read-only", "--pids-limit", "64",
            "--memory", "1792m", "--memory-swap", "1792m", "--user", f"{uid}:{gid}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=640m,mode=1777", "--workdir", "/tmp",
            "-e", "OPENBLAS_NUM_THREADS=1", "-e", "OMP_NUM_THREADS=1", "-e", "MKL_NUM_THREADS=1",
            "-e", "MALLOC_ARENA_MAX=2",
            *mounts, "--", image, "harness.tools.connectors.data_sql",
        )
        if rc:
            raise LocalProcessTerminated("could not create the isolated SQL container from the configured local image")
        child = await asyncio.create_subprocess_exec(
            "docker", "start", "-a", "-i", container, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(_exchange(child, staged), timeout)
        if child.returncode:
            raise LocalProcessTerminated(f"isolated SQL container exited ({child.returncode})")
        reply = json.loads(stdout)
        if "statements" not in request and "result" in reply:
            reply["result"]["path"] = request["path"]
        return reply
    finally:
        try:
            await _remove(name, owner)
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()
