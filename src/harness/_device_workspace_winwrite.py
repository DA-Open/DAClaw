"""Checked Windows handles for guarded workspace mutations."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from hashlib import sha256
from pathlib import Path
import struct

from .device_export_workspace import _read_bounded, _set_file_information
from .device_workspace import (
    WorkspaceReadError, _close_handle, _file_information, _FileInformation, _final_path,
    _WindowsTree, _win_bind, _win_checked, _win_read,
)

_READ = 0x80000000
_WRITE = 0x40000000
_DELETE = 0x10000
_READ_CONTROL = 0x20000
_WRITE_DAC = 0x40000
_READ_ATTRIBUTES = 0x80
_SHARE_READ = 0x1
_SYNCHRONIZE = 0x100000
_NT_OPEN = 1
_NT_CREATE = 2
_NT_DIRECTORY = 0x1
_NT_WRITE_THROUGH = 0x2
_NT_SYNCHRONOUS = 0x20
_NT_FILE = 0x40
_NT_OPEN_REPARSE_POINT = 0x00200000
_OWNER_GROUP_DACL = 7
_DACL = 4
_DACL_PROTECTED = 0x1000
_SET_PROTECTED_DACL = 0x80000000
_SET_UNPROTECTED_DACL = 0x20000000

_volume_info = _win_bind(
    "GetVolumeInformationByHandleW",
    [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
     wintypes.LPWSTR, wintypes.DWORD],
    wintypes.BOOL,
)
_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_get_security = _advapi.GetKernelObjectSecurity
_get_security.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
]
_get_security.restype = wintypes.BOOL
_set_security = _advapi.SetKernelObjectSecurity
_set_security.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID]
_set_security.restype = wintypes.BOOL
_seek = _win_bind(
    "SetFilePointerEx", [wintypes.HANDLE, ctypes.c_longlong, wintypes.LPVOID, wintypes.DWORD], wintypes.BOOL,
)
_extended_info = _win_bind(
    "GetFileInformationByHandleEx",
    [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD],
    wintypes.BOOL,
)
_flush = _win_bind("FlushFileBuffers", [wintypes.HANDLE], wintypes.BOOL)
_write = _win_bind(
    "WriteFile",
    [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID],
    wintypes.BOOL,
)


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("maximum", ctypes.c_ushort), ("text", wintypes.LPWSTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.ULONG), ("root", wintypes.HANDLE), ("name", ctypes.POINTER(_UnicodeString)),
        ("flags", wintypes.ULONG), ("security", wintypes.LPVOID), ("quality", wintypes.LPVOID),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


_ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
_nt_create = _ntdll.NtCreateFile
_nt_create.argtypes = [
    ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(_ObjectAttributes),
    ctypes.POINTER(_IoStatusBlock), wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG,
    wintypes.ULONG, wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG,
]
_nt_create.restype = ctypes.c_long
_nt_error = _ntdll.RtlNtStatusToDosError
_nt_error.argtypes = [ctypes.c_long]
_nt_error.restype = wintypes.ULONG
_nt_set = _ntdll.NtSetInformationFile
_nt_set.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(_IoStatusBlock), wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG,
]
_nt_set.restype = ctypes.c_long


private_tree = _WindowsTree.open


def require_ntfs(handle):
    filesystem = ctypes.create_unicode_buffer(32)
    if not _volume_info(handle, None, 0, None, None, None, filesystem, len(filesystem)):
        raise ctypes.WinError(ctypes.get_last_error())
    if filesystem.value != "NTFS":
        raise WorkspaceReadError("Original-file writes require a local NTFS workspace.")


@contextmanager
def hold(parent, path, *, mutable=False, inspect_only=False, pin=False):
    # Denying write and delete sharing excludes editors and other renames
    # before taking the source version and throughout the mutation.
    access = _READ_ATTRIBUTES if inspect_only or pin else _READ
    if mutable:
        access |= _DELETE
    # Directory pins also exclude share-delete but never bar normal child I/O.
    share = 0x3 if pin else _SHARE_READ
    options = _NT_DIRECTORY if pin else 0
    handle = _open_relative(parent, path.name, access, _NT_OPEN, options, share=share)
    try:
        yield handle
    finally:
        _close_handle(handle)


def _open_relative(parent, filename, access, disposition, options, *, share=_SHARE_READ, security=None):
    length = len(filename.encode("utf-16-le"))
    name = _UnicodeString(length, length + 2, filename)
    attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(name), 0x40, security, None)
    handle = wintypes.HANDLE()
    status = _nt_create(ctypes.byref(handle), access | _SYNCHRONIZE,
                        ctypes.byref(attributes), ctypes.byref(_IoStatusBlock()), None, 0, share,
                        disposition, options | _NT_SYNCHRONOUS | _NT_OPEN_REPARSE_POINT, None, 0)
    if status < 0:
        raise ctypes.WinError(_nt_error(status))
    return handle.value


def is_directory(handle):
    info = _FileInformation()
    if not _file_information(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(info.attributes & 0x10)


def check_directory(handle, path, volume):
    if _win_checked(handle, path, directory=True, hide=True).volume != volume:
        raise WorkspaceReadError("The directory is outside the authorized volume.")


@contextmanager
def stage(parent, path, *, directory=False):
    # Obtain the new staging object's handle atomically with creation. Do not
    # reopen a mutable name, even if it has a random suffix.
    if directory:
        access = _DELETE | _READ_ATTRIBUTES | _READ_CONTROL
        options = _NT_DIRECTORY
    else:
        access = _READ | _WRITE | _DELETE | _WRITE_DAC
        options = _NT_FILE | _NT_WRITE_THROUGH
    handle = _open_relative(parent, path.name, access, _NT_CREATE, options)
    try:
        _win_checked(handle, path, directory=directory, hide=True)
        yield handle
    finally:
        # The handle belongs to this exclusive create. Clean only its staging
        # name, and preserve any object that has already been published.
        try:
            _win_checked(handle, path, directory=directory, hide=True)
            delete_held(handle)
        except OSError:
            pass
        finally:
            _close_handle(handle)


def write_stage(handle, data):
    if data:
        out = wintypes.DWORD()
        if not _write(handle, ctypes.c_char_p(data), len(data), ctypes.byref(out), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if out.value != len(data):
            raise OSError("Short workspace stage write")
    if not _flush(handle):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def create_directory(parent, path):
    handle = _open_relative(parent, path.name, _READ_ATTRIBUTES, _NT_CREATE, _NT_DIRECTORY)
    try:
        _win_checked(handle, path, directory=True, hide=True)
        yield handle
    finally:
        _close_handle(handle)


def exact_name(handle):
    needed = _final_path(handle, None, 0, 0)
    if not 0 < needed <= 32768:
        raise WorkspaceReadError("The workspace object's spelling could not be checked.")
    buffer = ctypes.create_unicode_buffer(needed)
    if not 0 < _final_path(handle, buffer, needed, 0) < needed:
        raise WorkspaceReadError("The workspace object's spelling could not be checked.")
    return Path(buffer.value).name


def stable_file_id(handle):
    # NTFS may tunnel a replaced name's creation timestamp onto the renamed
    # staging file. FileIdInfo attests the held object across name changes.
    identity = ctypes.create_string_buffer(24)  # ULONGLONG volume + FILE_ID_128.
    if not _extended_info(handle, 18, identity, ctypes.sizeof(identity)):
        raise ctypes.WinError(ctypes.get_last_error())
    return identity.raw.hex()


def snapshot(handle, path, *, volume, directory=False, limit=0):
    before = _win_checked(handle, path, directory=directory, hide=True)
    if before.volume != volume or (not directory and before.links != 1):
        raise WorkspaceReadError("The object is linked or outside the authorized volume.")
    identity = stable_file_id(handle)
    if directory:
        return {
            "identity": identity, "version": sha256(repr(before.version).encode()).hexdigest(),
            "kind": "directory", "digest": None, "size": 0,
        }, None
    if before.size > limit:
        raise WorkspaceReadError("The workspace file exceeds the write verification limit.")
    if not _seek(handle, 0, None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    content = _read_bounded(lambda size: _win_read(handle, size), before.size + 1)
    if len(content) != before.size:
        raise WorkspaceReadError("The workspace file changed during verification.")
    digest = sha256(content).hexdigest()
    after = _win_checked(handle, path, directory=False, hide=True)
    if before.version != after.version:
        raise WorkspaceReadError("The workspace file changed or exceeds the text write limit.")
    version = sha256(repr(after.version).encode()).hexdigest()
    version = sha256(f"{version}:{digest}".encode()).hexdigest()
    return {"identity": identity, "version": version, "kind": "file", "digest": digest, "size": before.size}, content


def rename(handle, parent, target):
    """Rename the held object without replacing its target or following a source pathname."""
    name = target.name

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("replace", ctypes.c_ubyte), ("root", wintypes.HANDLE), ("length", wintypes.DWORD),
            ("name", wintypes.WCHAR * (len(name.encode("utf-16-le")) // 2 + 1)),
        ]

    data = RenameInfo()
    data.name = name
    data.length = len(name.encode("utf-16-le"))
    data.root = parent
    status = _nt_set(handle, ctypes.byref(_IoStatusBlock()), ctypes.byref(data), RenameInfo.name.offset + data.length, 10)
    if status < 0:
        raise ctypes.WinError(_nt_error(status))


def delete_held(handle):
    # Win32 checks directory emptiness as part of the native delete request.
    delete = ctypes.c_ubyte(1)
    if not _set_file_information(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
        raise ctypes.WinError(ctypes.get_last_error())


def _security(handle):
    size = wintypes.DWORD()
    _get_security(handle, _OWNER_GROUP_DACL, None, 0, ctypes.byref(size))
    if not 0 < size.value <= 65536:
        raise WorkspaceReadError("The workspace file permissions could not be verified.")
    original = ctypes.create_string_buffer(size.value)
    if not _get_security(handle, _OWNER_GROUP_DACL, original, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return original


def _security_parts(descriptor):
    _, _, control, owner, group, _, dacl = struct.unpack_from("<BBHIIII", descriptor)
    raw = descriptor.raw

    def sid(offset):
        return raw[offset:offset + 8 + raw[offset + 1] * 4] if offset else None

    acl_size = struct.unpack_from("<H", raw, dacl + 2)[0] if dacl else 0
    return (sid(owner), sid(group), raw[dacl:dacl + acl_size] if dacl else None,
            bool(control & _DACL_PROTECTED))


class UnsupportedFileMetadata(WorkspaceReadError):
    """A requested mutation cannot safely preserve the original metadata."""


def preserve_permissions(original, staged):
    descriptor = _security(original)
    expected = _security_parts(descriptor)
    current = _security_parts(_security(staged))
    if expected == current:
        return
    if expected[:2] != current[:2]:
        raise UnsupportedFileMetadata("Replacement cannot preserve the workspace file owner and group.")
    protection = _SET_PROTECTED_DACL if expected[3] else _SET_UNPROTECTED_DACL
    if (not _set_security(staged, _DACL | protection, descriptor)
            or _security_parts(_security(staged)) != expected):
        raise UnsupportedFileMetadata("Replacement cannot preserve the workspace file permissions.")


def require_plain_text_file(handle, path):
    info = _win_checked(handle, path, directory=False, hide=True)
    if info.attributes & (0x1 | 0x200 | 0x800 | 0x4000):  # Read-only, sparse, compressed, encrypted.
        raise UnsupportedFileMetadata("Replacement cannot preserve this workspace file's attributes.")


def require_single_stream(handle):
    streams = ctypes.create_string_buffer(4096)
    if not _extended_info(handle, 7, streams, ctypes.sizeof(streams)):
        raise ctypes.WinError(ctypes.get_last_error())
    next_entry, size = struct.unpack_from("<II", streams)
    if next_entry or streams.raw[24:24 + size] != "::$DATA".encode("utf-16-le"):
        raise UnsupportedFileMetadata("Replacement cannot preserve this workspace file's additional streams.")
