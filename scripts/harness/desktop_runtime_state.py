"""Private state and process ownership for the installed desktop."""
from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager, suppress
import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import stat
from tempfile import NamedTemporaryFile

from harness.contracts import Actor
from harness.device_workspace import WorkspaceReadError


def private_directory(path: Path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("invalid private state directory")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("desktop state directory must be owned and private")


@contextmanager
def state_lock(folder: Path):
    """One runtime may own the same persisted database at a time."""
    private_directory(folder)
    path = folder / "runtime.lock"
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "rb+") as lock:
        if os.name == "nt":
            from msvcrt import LK_NBLCK, locking

            locking(lock.fileno(), LK_NBLCK, 1)
        else:
            from fcntl import LOCK_EX, LOCK_NB, flock

            flock(lock, LOCK_EX | LOCK_NB)
        yield


class NativePathUnavailable(RuntimeError):
    """The native PostgreSQL bundle needs an ASCII path on legacy Windows code pages."""


def _native_short_path(path: Path) -> Path:
    if str(path).isascii():
        return path
    from ctypes import wintypes

    get_short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    get_short.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    get_short.restype = wintypes.DWORD
    size = get_short(str(path), None, 0)
    if not size:
        return path
    result = ctypes.create_unicode_buffer(size)
    used = get_short(str(path), result, size)
    return Path(result.value) if 0 < used < size else path


def _windows_system_temp() -> Path | None:
    from ctypes import wintypes

    location = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemWindowsDirectoryW
    location.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    location.restype = wintypes.UINT
    path = ctypes.create_unicode_buffer(32768)
    length = location(path, len(path))
    return Path(path.value) / "Temp" if 0 < length < len(path) else None


def _scratch_candidates():
    local = os.environ.get("LOCALAPPDATA")
    temp = os.environ.get("TEMP")
    for candidate in dict.fromkeys((Path(local) / "Temp" if local else None,
                                    Path(temp) if temp else None, _windows_system_temp())):
        if candidate is not None and candidate.is_absolute():
            yield candidate


@contextmanager
def _private_windows_scratch(parent, short_parent):
    from harness import _device_workspace_winwrite as win
    from harness._device_workspace_winvolume import _current_sid, _private_security
    from harness.device_workspace import _WindowsTree, _close_handle, _drive_type, _win_checked

    if _drive_type(parent.anchor) != 3:  # DRIVE_FIXED
        raise NativePathUnavailable
    with _WindowsTree.open(parent) as folder, _private_security(_current_sid()) as (security, expected):
        win.require_ntfs(folder.handle)
        if not os.path.samefile(parent, short_parent):
            raise NativePathUnavailable
        name = "dara-pg-" + secrets.token_hex(16)
        holder = parent / name
        access = win._DELETE | win._READ_ATTRIBUTES | win._READ_CONTROL
        handle = win._open_relative(folder.handle, name, access, win._NT_CREATE, win._NT_DIRECTORY,
                                    share=0x3, security=security)
        try:
            info = _win_checked(handle, holder, directory=True)
            observed = win._security_parts(win._security(handle))
            if info.volume != folder.volume or observed[0] != expected[0] or observed[2:] != expected[2:]:
                raise NativePathUnavailable
            yield holder, short_parent / name
        finally:
            # The held create handle belongs to us. Only its empty directory may be removed.
            with suppress(OSError):
                win.delete_held(handle)
            _close_handle(handle)


def _junction_identity(alias):
    info = alias.lstat()
    if info.st_reparse_tag != stat.IO_REPARSE_TAG_MOUNT_POINT:
        raise NativePathUnavailable
    return info.st_dev, info.st_ino


@contextmanager
def _aliased_paths(parent, short_parent, home, state):
    from _winapi import CreateJunction

    originals = (("pg", home), ("state", state))
    if any(not re.fullmatch(r"[A-Za-z]:", target.drive) for _, target in originals):
        raise NativePathUnavailable
    resolved_parent = parent.resolve(strict=True)
    if any(resolved_parent.is_relative_to(target.resolve(strict=True)) for _, target in originals):
        raise NativePathUnavailable
    with _private_windows_scratch(parent, short_parent) as (holder, short_holder):
        links = []
        try:
            paths = []
            for name, target in originals:
                if str(target).isascii():
                    paths.append(target)
                    continue
                alias = holder / name
                CreateJunction(str(target), str(alias))
                links.append((alias, _junction_identity(alias)))
                short_alias = short_holder / name
                if not os.path.samefile(short_alias, target):
                    raise NativePathUnavailable
                paths.append(short_alias)
            yield tuple(paths)
        finally:
            for alias, identity in links:
                # Remove only the verified link, never its target or unknown contents.
                with suppress(OSError, NativePathUnavailable):
                    if _junction_identity(alias) == identity:
                        alias.rmdir()


@contextmanager
def native_postgres_paths(home: Path, state: Path):
    if os.name != "nt":
        yield home, state
        return
    home, state = _native_short_path(home), _native_short_path(state)
    if str(home).isascii() and str(state).isascii():
        yield home, state
        return

    for scratch in _scratch_candidates():
        short = _native_short_path(scratch)
        if not str(short).isascii():
            continue
        with ExitStack() as aliases:
            try:
                paths = aliases.enter_context(_aliased_paths(scratch, short, home, state))
            except (NativePathUnavailable, OSError, WorkspaceReadError):
                continue
            yield paths
            return
    raise NativePathUnavailable


def _data_protection(payload: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        return payload  # Unix test/development clusters have mode 0700 plus mode 0600.
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    operation.argtypes = (ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob))
    operation.restype = wintypes.BOOL
    data = ctypes.create_string_buffer(payload)
    source = DataBlob(len(payload), ctypes.addressof(data))
    output = DataBlob()
    if not operation(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel32.LocalFree(output.data)


@dataclass(frozen=True, repr=False)
class LocalIdentity:
    owner: Actor
    database_password: str
    model_key: str

    @classmethod
    def load(cls, folder: Path):
        path = folder / "identity"
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
                raise ValueError("invalid desktop identity")
            payload = json.loads(_data_protection(path.read_bytes(), protect=False))
            account = payload["account"]
            password = payload["password"]
            key = payload["model_key"]
            if (payload["version"] != 1 or not re.fullmatch(r"[0-9a-f]{32}", account)
                    or not re.fullmatch(r"[0-9a-f]{64}", password)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{43}=", key)):
                raise ValueError("invalid desktop identity")
        else:
            # A missing credential file for an existing cluster must never create
            # a new identity or silently replace the user's encryption key.
            if (folder / "postgres").exists():
                raise ValueError("desktop database identity missing")
            account = secrets.token_hex(16)
            password = secrets.token_hex(32)
            key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
            payload = {"version": 1, "account": account, "password": password, "model_key": key}
            encrypted = _data_protection(json.dumps(payload).encode("utf-8"), protect=True)
            staged = None
            try:
                with NamedTemporaryFile(dir=folder, prefix=".identity-", delete=False) as output:
                    staged = Path(output.name)
                    output.write(encrypted)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(staged, path)
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
        return cls(Actor(scope_id="desktop_" + account, actor_id="local_" + account), password, key)


def own_windows_process_tree():
    """Win32 closes this non-inheritable job handle when the supervisor dies."""
    if os.name != "nt":
        return
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
            ("minimum_working_set", ctypes.c_size_t), ("maximum_working_set", ctypes.c_size_t),
            ("active_limit", wintypes.DWORD), ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ctypes.c_uint64 * 6),
                    ("memory", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(error)
    # Keep the handle open for the process lifetime, including interpreter exit.
