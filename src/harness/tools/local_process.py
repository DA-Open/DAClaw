"""Run a trusted local module with an isolated environment and a reaped child."""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from ..contracts import StaleLease, TaskStatus


class LocalTaskCancelled(Exception):
    pass


class LocalProcessTerminated(OSError):
    """An isolated executor disappeared before returning a tool result."""


async def run_while_active(operation, repos, task, clock):
    """Interrupt local work when its running attempt loses authority to continue."""
    work = asyncio.create_task(operation)
    try:
        timeout = (task.deadline - clock()).total_seconds() if task.deadline else None
        async with asyncio.timeout(timeout):
            while True:
                done, _ = await asyncio.wait((work,), timeout=0.5)
                if done:
                    return work.result()
                latest = await repos.tasks.get(task.scope_id, task.id)
                if latest.current_attempt_id != task.current_attempt_id:
                    raise StaleLease("lease lost during local data execution")
                if latest.cancel_requested_at is not None or latest.status == TaskStatus.CANCELLING:
                    raise LocalTaskCancelled("task cancelled during local data execution")
    finally:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)


def _environment() -> dict[str, str]:
    allowed = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    package_root = Path(__file__).resolve().parents[2]
    roots = [package_root]
    if (package_root.parent / "agent" / "data_agent" / "engine.py").is_file():
        roots.append(package_root.parent)
    env["PYTHONPATH"] = os.pathsep.join(map(str, roots))
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["MALLOC_ARENA_MAX"] = "2"
    if sys.platform == "linux":
        # Avoid large Arrow arena reservations under the worker's RLIMIT_AS.
        env["ARROW_DEFAULT_MEMORY_POOL"] = "system"
    return env


async def run_local_module(module: str, request: dict, *, timeout: float, prefix: str):
    with TemporaryDirectory(prefix=prefix) as scratch:
        start = asyncio.create_task(asyncio.create_subprocess_exec(
            # Reap private parser scratch (including transcoded CSVs) even on a child timeout.
            sys.executable, "-B", "-s", "-m", module, cwd=scratch, env=_environment() | {"TMPDIR": scratch},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
        completion = None
        try:
            child = await asyncio.shield(start)
            completion = asyncio.create_task(_exchange(child, request))
            stdout, stderr = await asyncio.wait_for(asyncio.shield(completion), timeout)
        except (TimeoutError, asyncio.CancelledError):
            child = await asyncio.shield(start)
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
            if completion is None:
                await child.communicate()
            else:
                await asyncio.shield(completion)
            raise
    if child.returncode < 0:
        raise LocalProcessTerminated(f"local data process was terminated by signal {-child.returncode}")
    if child.returncode:
        detail = stderr.decode("utf-8", errors="replace").strip()[-1800:]
        raise ValueError(f"local data process exited ({child.returncode}): {detail}")
    return json.loads(stdout)


async def _exchange(child, request):
    # Keep stdin open as the child's parent-liveness signal. Even a hard kill
    # of the worker closes the pipe and stops the orphaned computation.
    try:
        child.stdin.write(json.dumps({**request, "parent_pid": os.getpid()}).encode("utf-8") + b"\n")
        await child.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    try:
        stdout, stderr, _ = await asyncio.gather(child.stdout.read(), child.stderr.read(), child.wait())
        return stdout, stderr
    finally:
        child.stdin.close()


def read_local_request():
    request = json.loads(sys.stdin.buffer.readline())

    def wait_for_parent():
        if os.name == "nt":
            _wait_for_windows_process(request["parent_pid"])
        else:
            os.read(sys.stdin.fileno(), 1)
        os._exit(1)

    Thread(target=wait_for_parent, daemon=True).start()
    return request


def load_seccomp():
    try:
        return ctypes.CDLL("libseccomp.so.2")
    except OSError as exc:
        raise OSError("SQL network sandbox requires libseccomp.so.2; install libseccomp2") from exc


def _wait_for_windows_process(pid):
    # A blocking CRT stdin read can prevent Python on Windows from exiting.
    # Wait on the parent's kernel object without holding the stdin descriptor.
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    process = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if process:
        try:
            kernel.WaitForSingleObject(process, 0xFFFFFFFF)
        finally:
            kernel.CloseHandle(process)
