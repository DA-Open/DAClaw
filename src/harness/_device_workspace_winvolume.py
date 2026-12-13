"""Same-volume storage for a Windows project outside the application's data drive."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from hashlib import sha256
import os
from pathlib import Path

from . import _device_workspace_winwrite as _win
from .device_workspace import WorkspaceReadError, _WindowsTree, _close_handle, _drive_type, _win_bind, _win_checked

_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_current_process = _win_bind("GetCurrentProcess", [], wintypes.HANDLE)
_local_free = _win_bind("LocalFree", [wintypes.LPVOID], wintypes.LPVOID)
_open_token = _advapi.OpenProcessToken
_open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_open_token.restype = wintypes.BOOL
_token_information = _advapi.GetTokenInformation
_token_information.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD)]
_token_information.restype = wintypes.BOOL
_sid_string = _advapi.ConvertSidToStringSidW
_sid_string.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
_sid_string.restype = wintypes.BOOL
_descriptor = _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
_descriptor.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
                        ctypes.POINTER(wintypes.DWORD)]
_descriptor.restype = wintypes.BOOL


def _check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _current_sid():
    token = wintypes.HANDLE()
    _check(_open_token(_current_process(), 0x8, ctypes.byref(token)))  # TOKEN_QUERY
    try:
        size = wintypes.DWORD()
        _token_information(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not 0 < size.value <= 65536:
            raise WorkspaceReadError("The current Windows identity could not be verified.")
        info = ctypes.create_string_buffer(size.value)
        _check(_token_information(token, 1, info, size, ctypes.byref(size)))
        sid = ctypes.cast(info, ctypes.POINTER(wintypes.LPVOID))[0]  # TOKEN_USER starts with a SID pointer.
        value = wintypes.LPWSTR()
        _check(_sid_string(sid, ctypes.byref(value)))
        try:
            return value.value
        finally:
            _local_free(value)
    finally:
        _close_handle(token)


@contextmanager
def _private_security(sid):
    descriptor = wintypes.LPVOID()
    size = wintypes.DWORD()
    # Set both the owner and the protected, inheritable DACL at creation.
    # No inherited ACE from the volume root can grant access to this state.
    sddl = f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})"
    _check(_descriptor(sddl, 1, ctypes.byref(descriptor), ctypes.byref(size)))
    try:
        expected = ctypes.create_string_buffer(ctypes.string_at(descriptor, size.value))
        yield descriptor, _win._security_parts(expected)
    finally:
        _local_free(descriptor)


@contextmanager
def open_private_volume(workspace, legacy_state, *, create):
    """Hold the mount root and private directory open against replacement."""
    anchor = Path(workspace.root.anchor)
    if _drive_type(str(anchor)) != 3:  # DRIVE_FIXED. No mapped or removable volumes for cross-drive state.
        raise WorkspaceReadError("Cross-drive writes require a local fixed NTFS volume.")
    sid = _current_sid()
    namespace = sha256((sid + "\0" + os.path.normcase(str(legacy_state))).encode()).hexdigest()[:32]
    target = anchor / (".DaraOS-Private-" + namespace)
    if target.is_relative_to(workspace.root) or workspace.root.is_relative_to(target):
        raise WorkspaceReadError("The local write state would overlap the selected project.")

    with _WindowsTree.open(anchor) as volume, _private_security(sid) as (security, expected):
        _win.require_ntfs(volume.handle)
        if volume.volume != workspace.volume:
            raise WorkspaceReadError("The selected directory is outside its drive's physical volume.")
        access = _win._READ_ATTRIBUTES | _win._READ_CONTROL
        try:
            handle = _win._open_relative(volume.handle, target.name, access, _win._NT_OPEN,
                                         _win._NT_DIRECTORY, share=0x3)
        except FileNotFoundError:
            if not create:
                raise
            try:
                handle = _win._open_relative(volume.handle, target.name, access, _win._NT_CREATE,
                                             _win._NT_DIRECTORY, share=0x3, security=security)
            except FileExistsError:
                handle = _win._open_relative(volume.handle, target.name, access, _win._NT_OPEN,
                                             _win._NT_DIRECTORY, share=0x3)
        try:
            info = _win_checked(handle, target, directory=True)
            observed = _win._security_parts(_win._security(handle))
            if info.volume != workspace.volume or observed[0] != expected[0] or observed[2:] != expected[2:]:
                raise WorkspaceReadError("The cross-drive write state is not owned privately by this Windows account.")
            yield _WindowsTree(target, handle, info)
        finally:
            _close_handle(handle)
