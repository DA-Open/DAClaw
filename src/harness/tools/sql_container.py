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


def _container_name(owner):
    return f"daraos-sql-{owner}"


def _mount(source, destination, *, readonly=True):
    text = io.StringIO()
    fields = ["type=bind", f"source={source}", f"target={destination}"]
    if readonly:
        fields.append("readonly")
    csv.writer(text, lineterminator="").writerow(fields)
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


async def recover_parser_job(owner, stage, *, expired=False) -> bool | None:
    """True if unused, False if an owned job remains, None if the mount is unconfirmed."""
    container = await _inspect(_container_name(owner), owner)
    if not container:
        return True
    rc, output, _ = await _control("container", "inspect", "--format",
                                   "{{.State.Status}}\n{{json .Mounts}}", container)
    if rc:
        return None if await _inspect(container, owner) else True
    state, _, mounts = output.partition("\n")
    binds = [Path(mount["Source"]) for mount in (json.loads(mounts) or []) if mount["Type"] == "bind"]
    if not binds or any(stage not in source.parents for source in binds):
        return None
    if expired:
        # Only a job whose actual bind sources and owner were just confirmed
        # can be stopped. _remove checks the immutable container ID again.
        await _remove(container, owner)
        return True
    if state in {"running", "paused", "restarting"}:
        return False
    rc, _, _ = await _control("container", "rm", container)
    return rc == 0 or not await _inspect(container, owner)


PARSER_MEMORY_MIB = 1792


async def run_prepared_container(image, request, mounts, *, timeout, user="10000:10000", operation="",
                                 owner=None, on_removed=None, memory_mib=PARSER_MEMORY_MIB):
    """Run a parser prepared by the trusted daemon-side service."""
    if sys.platform != "linux":
        raise ValueError("the Docker parser backend requires a Linux host")
    owner = owner or uuid4().hex
    name = _container_name(owner)
    child = None
    command = ["harness.tools.parse_worker", operation] if operation else ["harness.tools.connectors.data_sql"]
    try:
        rc, container, error = await _control(
            "create", "-i", "--pull=never", "--name", name, "--label", f"{OWNER_LABEL}={owner}",
            "--network", "none", "--read-only", "--pids-limit", "64", "--cpus", "1",
            "--memory", f"{memory_mib}m", "--memory-swap", f"{memory_mib}m", "--user", user,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=640m,mode=1777", "--workdir", "/tmp",
            "-e", "OPENBLAS_NUM_THREADS=1", "-e", "OMP_NUM_THREADS=1", "-e", "MKL_NUM_THREADS=1",
            "-e", "MALLOC_ARENA_MAX=2", "-e", "ARROW_DEFAULT_MEMORY_POOL=system",
            *mounts, "--", image, *command,
        )
        if rc:
            raise LocalProcessTerminated(f"could not create the isolated parser: {error[-500:]}")
        child = await asyncio.create_subprocess_exec(
            "docker", "start", "-a", "-i", container, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(_exchange(child, request), timeout)
        if child.returncode:
            _, state, _ = await _control("container", "inspect", "--format", "{{json .State}}", container)
            if not state:
                raise LocalProcessTerminated(f"isolated parser disappeared (attach exit {child.returncode})")
            detail = json.loads(state)
            if detail["OOMKilled"]:
                return {"container_oom": "isolated parser container was OOM-killed"}
            exit_code = detail["ExitCode"] or child.returncode
            reason = (detail["Error"] or stderr.decode(errors="replace"))[-500:].strip()
            raise LocalProcessTerminated(f"isolated parser exited ({exit_code}): {reason}".rstrip(": "))
        reply = json.loads(stdout)
        if operation:
            for label, key in (("parser-memory-peak-bytes", "_memory_peak_bytes"),
                               ("parser-cpu-usage-usec", "_cpu_usage_usec")):
                prefix = f"{label}="
                value = next((line[len(prefix):] for line in stderr.decode(errors="replace").splitlines()
                              if line.startswith(prefix)), "")
                reply[key] = int(value) if value.isdecimal() else None
        return reply
    finally:
        try:
            await _remove(name, owner)
            if on_removed is not None:
                on_removed()
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()


async def run_sql_container(image, request, *, timeout):
    """Run the existing local-daemon smoke path outside the Worker."""
    staged, mounts = _staged_request(request)
    reply = await run_prepared_container(image, staged, mounts,
                                         timeout=timeout,
                                         user=f"{os.getuid() or 65534}:{os.getgid() or 65534}")
    if "statements" not in request and "result" in reply:
        reply["result"]["path"] = request["path"]
    return reply
