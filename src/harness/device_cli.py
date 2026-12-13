"""Pair a local device, register a directory, and ask a project question."""

from __future__ import annotations

import argparse
from base64 import b64encode
from contextlib import contextmanager
from datetime import datetime, timezone
import getpass
from hashlib import sha256
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4
import warnings

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from daclaw_constants import get_daclaw_home

from .device_labels import DEVICE_CREDENTIAL, device_label

_PAIRING_CODE = re.compile(r"dara-pair-[A-Za-z0-9_-]{43}")
_DEVICE_TOKEN = re.compile(r"dara-device-[A-Za-z0-9_-]{43}")
_DIRECTORY_ID = re.compile(r"dir_[a-f0-9]{32}")
_ROOT_IDENTITY = re.compile(r"[A-Za-z0-9:_-]{1,128}")
_ROUTE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REQUEST_KEY = re.compile(r"[A-Za-z0-9_.-]{1,200}")
_MAX_STATE_BYTES = 1024 * 1024
_MAX_QUESTION_CHARS = 8000
_DEVICE_FIELDS = ("id", "name", "project_id", "generation", "status", "expires_at")
_WORKSPACE_FIELDS = ("id", "directory_id", "alias", "device_id", "project_id", "generation", "status", "expires_at")
_ACTIVE_WORKSPACE_FIELDS = ("binding_id", "directory_id", "project_id", "conversation_id", "generation", "expires_at")
_MESSAGE_FIELDS = ("message_id", "reply_id", "task_id", "events_url")


class DeviceError(Exception):
    """An error whose message is suitable for the device's terminal."""


class _DeviceRequestError(DeviceError):
    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class _TableReadPending(DeviceError):
    """The file may still be changing at its authorized name."""


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str
    alias: str
    directory_id: str
    # Read snapshots from the initial H3b-1 candidate, but keep the state
    # file writable by the H3b-0 CLI after migration.
    root_identity: str | None = Field(default=None, exclude=True)


class _State(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: str
    device_token: SecretStr
    selections: list[_Selection]


def _server_url(raw: str) -> str:
    error = "Use a verified HTTPS server URL, or a literal loopback address for local HTTP."
    if "\\" in raw or not all(character.isprintable() and not character.isspace() for character in raw):
        raise DeviceError(error)
    try:
        url = urlsplit(raw)
        # Accessing port also validates its syntax and range.
        port = url.port
        loopback = url.scheme == "http" and url.hostname is not None and ip_address(url.hostname).is_loopback
    except ValueError:
        raise DeviceError(error) from None
    if (
        not url.hostname or url.username is not None or url.password is not None
        or url.query or url.fragment or port == 0 or (url.scheme != "https" and not loopback)
    ):
        raise DeviceError(error)
    return url.geturl().rstrip("/")


def _secret_input(label: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(label.capitalize() + ": ").strip()
        except getpass.GetPassWarning:
            raise DeviceError(f"Cannot read the {label} without echo on this terminal.") from None


def _interactive_stdin() -> bool:
    if not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    # Windows CRT isatty also accepts NUL, which cannot answer a getpass prompt.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    try:
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    except (OSError, ValueError):
        return False
    mode = wintypes.DWORD()
    return bool(ctypes.windll.kernel32.GetConsoleMode(wintypes.HANDLE(handle), ctypes.byref(mode)))


def _pairing_code() -> str:
    code = _secret_input("pairing code") if _interactive_stdin() else sys.stdin.readline(128).strip()
    if not _PAIRING_CODE.fullmatch(code):
        raise DeviceError("A valid one-time pairing code is required.")
    return code


def _read_private_state(path: Path) -> bytes:
    if path.is_symlink():
        raise DeviceError("The device state must be a regular private file.")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name == "posix" and stat.S_IMODE(mode) & 0o077):
            raise DeviceError("The device state must be a regular private file.")
        raw = stream.read(_MAX_STATE_BYTES + 1)
    if len(raw) > _MAX_STATE_BYTES:
        raise DeviceError("The device state exceeds its size limit.")
    return raw


def _load_state(path: Path) -> _State:
    try:
        state = _State.model_validate_json(_read_private_state(path))
    except FileNotFoundError:
        raise DeviceError("Pair this device first.") from None
    except (OSError, ValidationError):
        raise DeviceError("Cannot read the local device state.") from None
    state.server = _server_url(state.server)
    if not _DEVICE_TOKEN.fullmatch(state.device_token.get_secret_value()):
        raise DeviceError("The saved device credential is invalid. Pair using a new --state file.")
    inline_pins = [selection for selection in state.selections if selection.root_identity is not None]
    if inline_pins:
        for selection in inline_pins:
            _remember_root(path, selection.directory_id, selection.root_identity)
            if _load_root(path, selection.directory_id) != selection.root_identity:
                raise DeviceError("The saved directory identity conflicts with the local directory record.")
        _save_state(path, state)
    return state


def _save_state(path: Path, state: _State) -> None:
    values = state.model_dump(mode="json", exclude={"device_token"}, exclude_none=True)
    # Persist the credential on the device so separate CLI invocations can
    # authenticate. NamedTemporaryFile is private on POSIX before it is renamed.
    values["device_token"] = state.device_token.get_secret_value()
    _write_private_state(path, values)


def _write_private_state(path: Path, values: dict, *, retry_locked=False) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    payload = json.dumps(values, ensure_ascii=False).encode("utf-8")
    if len(payload) > _MAX_STATE_BYTES:
        raise DeviceError("The device state exceeds its size limit.")
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if retry_locked and os.name == "nt":
            # A concurrent fixed job can briefly read the prior complete P2
            # state. Windows refuses to rename over an open destination.
            for delay in (0.005, 0.02, 0.05, 0.2):
                try:
                    os.replace(temporary, path)
                    return
                except PermissionError as error:
                    if getattr(error, "winerror", None) not in {5, 32}:
                        raise
                    sleep(delay)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _root_path(state: Path, directory_id: str) -> Path:
    if not _DIRECTORY_ID.fullmatch(directory_id):
        raise DeviceError("The saved directory ID is invalid.")
    folder = state.with_name(state.name + ".roots")
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return folder / directory_id
    if (not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (os.name == "posix" and info.st_mode & 0o022)):
        raise DeviceError("The directory identity store must be local and private.")
    return folder / directory_id


def _load_root(state: Path, directory_id: str) -> str | None:
    path = _root_path(state, directory_id)
    try:
        if path.is_symlink():
            raise DeviceError("The saved directory identity is invalid.")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or (os.name == "posix" and info.st_mode & 0o077)):
                raise DeviceError("The saved directory identity is invalid.")
            identity = stream.read(129).decode("ascii")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise DeviceError("Cannot read the saved directory identity.") from None
    if not _ROOT_IDENTITY.fullmatch(identity):
        raise DeviceError("The saved directory identity is invalid.")
    return identity


def _remember_root(state: Path, directory_id: str, identity: str) -> None:
    if not _ROOT_IDENTITY.fullmatch(identity):
        raise DeviceError("The saved directory identity is invalid.")
    path = _root_path(state, directory_id)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(identity.encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _try_remember_root(state: Path, selection: _Selection, root: Path) -> None:
    from .device_workspace import WorkspaceReadError, root_identity

    try:
        if _load_root(state, selection.directory_id) is None:
            _remember_root(state, selection.directory_id, root_identity(root))
    except (DeviceError, OSError, WorkspaceReadError):
        # Registration also supports directories the reader cannot safely open.
        # Only an ask requires a valid pin, and an existing pin is immutable.
        return


def _request(
    server: str,
    method: str,
    suffix: str,
    token: str,
    *,
    body: dict | None = None,
    idempotency_key: str | None = None,
    project_user_token: str | None = None,
    content: bytes | None = None,
    sync_id: str | None = None,
    expected_revision: int | None = None,
) -> dict:
    headers = {"Authorization": "Bearer " + token}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if project_user_token is not None:
        headers["X-Dara-User-Authorization"] = "Bearer " + project_user_token
    if sync_id is not None:
        headers["X-Dara-Sync-ID"] = sync_id
    if expected_revision is not None:
        headers["Expected-Revision"] = str(expected_revision)
    try:
        with httpx.Client(timeout=10, verify=True, follow_redirects=False, trust_env=False) as client:
            extra = {"content": content} if content is not None else {"json": body}
            response = client.request(method, server + suffix, headers=headers, **extra)
    except httpx.HTTPError:
        raise _DeviceRequestError("Could not contact the device management server.", retryable=True) from None
    except (httpx.InvalidURL, ValueError):
        raise DeviceError("Could not contact the device management server.") from None
    if not response.is_success:
        # The server may have echoed request details. Report only the status.
        raise _DeviceRequestError(
            f"The device management server rejected the request (HTTP {response.status_code}).",
            retryable=response.status_code >= 500,
            status_code=response.status_code,
        )
    try:
        value = response.json()
    except ValueError:
        raise DeviceError("The device management server returned an invalid reply.") from None
    if not isinstance(value, dict):
        raise DeviceError("The device management server returned an invalid reply.")
    return value


def _public_view(value: object, fields: tuple[str, ...]) -> dict:
    if not isinstance(value, dict) or any(
        key not in value or type(value[key]) is not (int if key == "generation" else str) for key in fields
    ):
        raise DeviceError("The device management server returned an invalid reply.")
    result = {key: value[key] for key in fields}
    if any(
        isinstance(item, str) and DEVICE_CREDENTIAL.search(item)
        for item in result.values()
    ):
        raise DeviceError("The device management server included a credential in its public reply.")
    return result


def _pair(path: Path, raw_server: str) -> dict:
    server = _server_url(raw_server)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        # Reserve a new state before reading the code. Concurrent invocations
        # cannot exchange codes against the same local state path.
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise DeviceError("This device state already exists. Pair using a new --state file.") from None
    os.close(descriptor)
    try:
        code = _pairing_code()
        reply = _request(server, "POST", "/device/v1/pair", code)
        device = _public_view(reply.get("device"), _DEVICE_FIELDS)
        token = reply.get("device_token")
        if not isinstance(token, str) or not _DEVICE_TOKEN.fullmatch(token):
            raise DeviceError("The device management server returned an invalid credential.")
        _save_state(path, _State(server=server, device_token=SecretStr(token), selections=[]))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return device


def _register(path: Path, state: _State, selected: Path, alias: str, *, new_selection: bool) -> dict:
    try:
        alias = device_label(alias)
    except ValueError as error:
        raise DeviceError(str(error)) from None
    root = selected.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise DeviceError("Select a local directory.")
    selection = None if new_selection else next(
        (item for item in reversed(state.selections) if Path(item.root) == root and item.alias == alias),
        None,
    )
    if selection is None:
        selection = _Selection(root=str(root), alias=alias, directory_id="dir_" + uuid4().hex)
        state.selections.append(selection)
        # Save before making the request, so a timeout or lost reply leaves the
        # same opaque ID available for an explicit retry.
        _save_state(path, state)
    _try_remember_root(path, selection, root)
    reply = _request(
        state.server, "POST", "/device/v1/directories", state.device_token.get_secret_value(),
        body={"directory_id": selection.directory_id, "alias": selection.alias},
    )
    return _public_view(reply, _WORKSPACE_FIELDS)


def _question() -> str:
    if _interactive_stdin():
        print("Question: ", end="", file=sys.stderr, flush=True)
        line = sys.stdin.readline(_MAX_QUESTION_CHARS + 3)
    elif (pipe := getattr(sys.stdin, "buffer", None)) is not None:
        line = pipe.readline(4 * _MAX_QUESTION_CHARS + 3).decode("utf-8")
    else:
        line = sys.stdin.readline(_MAX_QUESTION_CHARS + 3)
    if len(line.rstrip("\r\n")) > _MAX_QUESTION_CHARS or not line.strip():
        raise DeviceError("Enter one question of 1–8000 characters.")
    return line.strip()


def _user_token() -> str:
    token = (_secret_input("project user bearer token") if _interactive_stdin()
             else os.environ.get("DARA_DEVICE_USER_TOKEN", "").strip())
    if not re.fullmatch(r"[!-~]{1,4096}", token) or DEVICE_CREDENTIAL.search(token):
        raise DeviceError("Provide a project user bearer token using the terminal prompt or DARA_DEVICE_USER_TOKEN.")
    return token


def _receipt(reply: dict, user_token: str) -> dict:
    value = _public_view(reply, _MESSAGE_FIELDS)
    entry_id, _, role = value["message_id"].partition(":")
    task_id = value["task_id"]
    if (not _ROUTE_ID.fullmatch(entry_id) or role != "user"
            or value["reply_id"] != entry_id + ":assistant" or not _ROUTE_ID.fullmatch(task_id)
            or value["events_url"] != f"/tasks/{task_id}/events"
            or any(user_token in item for item in value.values())):
        raise DeviceError("The server returned an invalid project message receipt.")
    return value


def _selected_root(path: Path, state: _State, directory_id: str) -> tuple[Path, str]:
    selection = next((item for item in state.selections if item.directory_id == directory_id), None)
    if selection is None:
        raise DeviceError("This device has no local selection for the confirmed directory binding.")
    identity = _load_root(path, selection.directory_id)
    if identity is None:
        raise DeviceError("Run register once with the original directory and alias to confirm its local identity. Only supported local roots can be read.")
    return Path(selection.root), identity


def _local_fragments(root, identity, question, user_token):
    from .device_workspace import WorkspaceReadError, find_evidence

    try:
        fragments = find_evidence(root, question, expected_root_identity=identity)
    except WorkspaceReadError as error:
        raise DeviceError(str(error)) from None
    if not fragments:
        raise DeviceError("No matching local text was found. Ask with a file name or a phrase from the material.")
    if any(user_token in item or DEVICE_CREDENTIAL.search(item)
           for fragment in fragments for item in (fragment["path"], fragment["text"])):
        raise DeviceError("A matching fragment contains a credential, so the question was not sent.")
    return fragments


def _ask(path: Path, state: _State, conversation: str, binding: str, key: str | None) -> dict:
    from .device_workspace import WorkspaceReadError, root_identity

    if not _ROUTE_ID.fullmatch(conversation) or not _ROUTE_ID.fullmatch(binding):
        raise DeviceError("Use a valid conversation and directory binding ID.")
    key = key if key is not None else "device-ask-" + uuid4().hex
    if not _REQUEST_KEY.fullmatch(key) or DEVICE_CREDENTIAL.search(key):
        raise DeviceError("Use a request key with up to 200 letters, numbers, dots, dashes or underscores.")
    question, user_token = _question(), _user_token()
    device_token = state.device_token.get_secret_value()
    if user_token in question or DEVICE_CREDENTIAL.search(question) or user_token in key:
        raise DeviceError("Keep credentials separate from the question and request key.")

    target = {"binding_id": binding, "conversation_id": conversation}
    question_sha256 = sha256(question.encode("utf-8")).hexdigest()
    checked = _request(state.server, "POST", "/device/v1/workspace-evidence/check", device_token,
                       body=target | {"question_sha256": question_sha256}, idempotency_key=key)
    active = _public_view(checked, _ACTIVE_WORKSPACE_FIELDS)
    if (active["binding_id"] != binding or active["conversation_id"] != conversation
            or not _ROUTE_ID.fullmatch(active["project_id"]) or active["generation"] < 1):
        raise DeviceError("The server returned a different directory binding or conversation.")
    root, identity = _selected_root(path, state, active["directory_id"])
    reuse = "evidence_id" in checked
    try:
        if reuse:
            draft = _public_view(checked, ("evidence_id",))
            if root_identity(root) != identity:
                raise WorkspaceReadError("The selected local directory has changed. Confirm a new binding.")
        else:
            fragments = _local_fragments(root, identity, question, user_token)
    except WorkspaceReadError as error:
        raise DeviceError(str(error)) from None
    try:
        if not reuse:
            upload = target | {"expected_generation": active["generation"], "question_sha256": question_sha256,
                               "fragments": fragments}
            draft = _public_view(_request(
                state.server, "POST", "/device/v1/workspace-evidence", device_token, body=upload, idempotency_key=key,
            ), ("evidence_id", "expires_at"))
        evidence_id = draft["evidence_id"]
        if not _ROUTE_ID.fullmatch(evidence_id):
            raise DeviceError("The server returned an invalid evidence reference.")
        reply = _request(
            state.server, "POST", f"/conversations/{conversation}/messages", user_token,
            body={"text": question, "mode": "text", "workspace_evidence_id": evidence_id}, idempotency_key=key,
        )
        return _receipt(reply, user_token)
    except DeviceError as error:
        raise DeviceError(f"{error} For the same question, reuse --idempotency-key {key} when retrying.") from None


def _confirmed(label, confirmed, *, declined="Local continuation was cancelled. The original question is still waiting."):
    if not confirmed:
        print(label + " [y/N] ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline(16).strip().casefold() not in {"y", "yes"}:
            raise DeviceError(declined)


def _wait_receipt(reply, wait_id, user_token, *, pending=False):
    if not isinstance(reply, dict):
        raise DeviceError("The server returned an invalid local question receipt.")
    wait = _public_view(reply.get("workspace_wait"), ("id", "status", "expires_at", "binding_id", "alias"))
    if (wait["id"] != wait_id or reply.get("message_id") != f"{wait_id}:user"
            or reply.get("reply_id") != f"{wait_id}:assistant"
            or any(user_token in value for value in wait.values())):
        raise DeviceError("The server returned a different local question.")
    if wait["status"] == "submitted":
        return _receipt(reply, user_token) | {"workspace_wait": wait}
    if (pending and wait["status"] == "waiting_local"
            and reply.get("task_id") is None and reply.get("events_url") is None):
        return wait
    raise DeviceError("The local question is no longer waiting.")


def _display_line(value):
    return "".join(character if character.isprintable() else " " for character in value)


def _resume_wait(path: Path, state: _State, wait_id: str, *, confirmed: bool) -> dict:
    if not _ROUTE_ID.fullmatch(wait_id):
        raise DeviceError("Use a valid local question ID.")
    if not confirmed and not _interactive_stdin():
        raise DeviceError("Use the local terminal to confirm the question, or pass --confirm to preapprove.")
    user_token = _user_token()
    device_token = state.device_token.get_secret_value()
    base = "/device/v1/workspace-waits"
    detail = _request(state.server, "POST", base + "/detail", device_token, body={"wait_id": wait_id},
                      project_user_token=user_token)
    receipt = _wait_receipt(detail.get("receipt"), wait_id, user_token, pending=True)
    if "task_id" in receipt:
        return receipt
    target = _public_view(detail, ("project_id", "project_name", "conversation_id", "conversation_title",
                                   "binding_id", "directory_id", "alias", "question"))
    if (receipt["binding_id"] != target["binding_id"] or receipt["alias"] != target["alias"]
            or any(user_token in value for value in target.values())):
        raise DeviceError("The server returned a different local question.")
    for label, value in (("Project", target["project_name"]), ("Conversation", target["conversation_title"]),
                         ("Directory", target["alias"]), ("Question", target["question"])):
        print(label + " " + _display_line(value), file=sys.stderr)
    _confirmed("Read within this directory?", confirmed)
    root, identity = _selected_root(path, state, target["directory_id"])
    fragments = _local_fragments(root, identity, target["question"], user_token)
    for fragment in fragments:
        print(f"{fragment['path']} ({fragment['start_line']}–{fragment['end_line']})", file=sys.stderr)
    _confirmed("Send only these excerpts to the original conversation?", confirmed)
    reply = _request(state.server, "POST", base + "/submit", device_token,
                     body={"wait_id": wait_id, "fragments": fragments}, project_user_token=user_token)
    return _wait_receipt(reply, wait_id, user_token)


_SYNC_ROUTE = "/device/v1/table-syncs"
_SOURCE_ID = re.compile(r"source_[a-f0-9]{32}")
_SYNC_ID = re.compile(r"sync_[a-f0-9]{32}")
_SHA256 = re.compile(r"[a-f0-9]{64}")


class _PendingTable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sequence: int
    revision: int
    sha256: str


class _TableBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str
    source: str
    workspace: str
    selection_id: str
    directory_id: str
    filename: str
    parent_identity: str
    initial_revision: int
    sync_id: str | None = None
    sequence: int = 0
    revision: int | None = None
    sha256: str | None = None
    pending: _PendingTable | None = None


@contextmanager
def _sync_state(path: Path, source: str):
    if not _SOURCE_ID.fullmatch(source):
        raise DeviceError("Select a valid project source ID.")
    with _private_operation(path, ".table-sync", source) as file:
        yield file


@contextmanager
def _private_operation(path: Path, suffix: str, identifier: str):
    directory = path.with_name(path.name + suffix)
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or (os.name == "posix" and stat.S_IMODE(directory.stat().st_mode) & 0o077):
        raise DeviceError("This operation requires a private local state directory.")
    file = directory / (identifier + ".json")
    lock = file.with_suffix(".lock")
    if lock.is_symlink():
        raise DeviceError("The local operation lock must be a private file.")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(lock, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and stat.S_IMODE(info.st_mode) & 0o077):
            raise DeviceError("The local operation lock must be a private file.")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DeviceError("Another foreground process is using this operation.") from None
        yield file
    finally:
        os.close(descriptor)


def _saved_table(file):
    try:
        return _TableBinding.model_validate_json(_read_private_state(file))
    except FileNotFoundError:
        return None
    except ValidationError:
        raise DeviceError("Cannot read the local table sync state.") from None


def _save_table(file, binding):
    _write_private_state(file, binding.model_dump(mode="json"), retry_locked=True)


def _sync_request(state, user_token, method, operation, **kwargs):
    return _request(state.server, method, _SYNC_ROUTE + "/" + operation, state.device_token.get_secret_value(),
                    project_user_token=user_token, **kwargs)


def _read_sync_bytes(path, state, binding, *, require_parent=True, limit=None):
    from .device_workspace import TableReadPending, WorkspaceReadError, read_selected_table
    from .dialogue_attachments import TABLE_LIMIT

    root, identity = _selected_root(path, state, binding.directory_id)
    try:
        return read_selected_table(root, Path(binding.filename), expected_root=identity,
                                   expected_parent=binding.parent_identity if require_parent else None,
                                   limit=TABLE_LIMIT if limit is None else limit)
    except TableReadPending as exc:
        raise _TableReadPending(str(exc)) from None
    except WorkspaceReadError as exc:
        raise DeviceError(str(exc)) from None


def _verify_table_view(view, binding):
    if (view.get("source_id") != binding.source or view.get("workspace_binding_id") != binding.workspace
            or view.get("selection_id") != binding.selection_id or view.get("project_id") != binding.project
            or not _SYNC_ID.fullmatch(str(view.get("id"))) or binding.sync_id not in (None, view["id"])
            or type(view.get("revision")) is not int or view["revision"] < 1
            or type(view.get("sequence")) is not int or view["sequence"] < 0
            or not _SHA256.fullmatch(str(view.get("sha256")))):
        raise DeviceError("The server returned an invalid table sync binding.")
    return view


def _bind_table(path, file, state, args):
    if (not re.fullmatch(r"project_[a-f0-9]{32}", args.project)
            or not re.fullmatch(r"workspace_[a-f0-9]{32}", args.workspace) or not 0 < args.expected_revision < 10**19):
        raise DeviceError("Select a valid project, workspace, and current project revision.")
    target = args.filename.expanduser().absolute()
    suffix = target.suffix.lower()[1:]
    if suffix not in {"csv", "xlsx"}:
        raise DeviceError("Select a CSV or XLSX file.")
    options = [item for item in reversed(state.selections)
               if target.is_relative_to(Path(item.root)) and item.directory_id == (args.directory_id or item.directory_id)]
    selected = max(options, key=lambda item: len(Path(item.root).parts), default=None)
    if selected is None:
        raise DeviceError("Choose the file inside the registered local directory.")
    if not args.confirm and not _interactive_stdin():
        raise DeviceError("Confirm the local file in a terminal, or preapprove it with --confirm.")
    print(f"Upload future versions of {_display_line(str(target))} to {_display_line(args.source)}?", file=sys.stderr)
    _confirmed("Authorize this file and project source?", args.confirm, declined="Table sync was not authorized.")
    actor = _user_token()
    existing = _saved_table(file)
    proposal_file = file.with_suffix(".pending.json")
    proposal = _saved_table(proposal_file)
    selected_target = (args.project, args.source, args.workspace, selected.directory_id, str(target), args.expected_revision)
    binding = proposal or (existing if not args.new_selection else None)
    if binding:
        prior_target = (binding.project, binding.source, binding.workspace, binding.directory_id,
                        binding.filename, binding.initial_revision)
        if selected_target != prior_target:
            raise DeviceError("Revoke the previous sync and use --new-selection to bind this file.")
        _read_sync_bytes(path, state, binding)
    else:
        binding = _TableBinding(
            project=args.project, source=args.source, workspace=args.workspace, directory_id=selected.directory_id,
            initial_revision=args.expected_revision, selection_id="selection_" + uuid4().hex, filename=str(target),
            parent_identity="",
        )
        _, binding.parent_identity = _read_sync_bytes(path, state, binding, require_parent=False)
        _save_table(proposal_file, binding)
    try:
        reply = _verify_table_view(_sync_request(state, actor, "POST", "register", body={
            "project_id": binding.project, "source_id": binding.source, "workspace_binding_id": binding.workspace,
            "directory_id": binding.directory_id, "selection_id": binding.selection_id,
            "format": suffix, "expected_revision": binding.initial_revision,
        }), binding)
    except _DeviceRequestError as exc:
        if not exc.retryable:
            proposal_file.unlink(missing_ok=True)
        raise
    if binding.sync_id is None:
        if reply["sequence"] != 0 or reply["revision"] != binding.initial_revision:
            raise DeviceError("The server returned a different table sync baseline.")
        binding.sync_id, binding.revision, binding.sha256 = reply["id"], reply["revision"], reply["sha256"]
        _save_table(file, binding)
        proposal_file.unlink(missing_ok=True)
    return reply


def _accept_table_receipt(file, binding, receipt):
    pending = binding.pending
    if (not isinstance(receipt, dict) or receipt.get("source_id") != binding.source
            or receipt.get("sha256") != pending.sha256 or type(receipt.get("revision")) is not int
            or receipt["revision"] < pending.revision or receipt.get("outcome") not in {"created", "no_change"}):
        raise DeviceError("The server returned an invalid table version receipt.")
    binding.sequence, binding.revision, binding.sha256 = pending.sequence, receipt["revision"], pending.sha256
    binding.pending = None
    _save_table(file, binding)
    return receipt


def _check_table(state, actor, binding, *, retire=False):
    body = {"sync_id": binding.sync_id}
    if binding.pending:
        body.update(pending_sequence=binding.pending.sequence, retire_uncommitted=retire)
    return _verify_table_view(_sync_request(state, actor, "POST", "check", body=body), binding)


def _watch_table(path, file, state, args):
    if not 0.2 <= args.interval <= 60:
        raise DeviceError("Use a watch interval between 0.2 and 60 seconds.")
    binding = _saved_table(file)
    if binding is None or binding.sync_id is None:
        raise DeviceError("Bind a single local table to this source first.")
    actor = _user_token()
    changed = None
    failures = 0
    unstable = 0
    while True:
        try:
            view = _check_table(state, actor, binding)
            recovered = None
            if binding.pending and view.get("pending_receipt") is not None:
                recovered = _accept_table_receipt(file, binding, view["pending_receipt"])
            elif binding.pending and view["sequence"] == binding.pending.sequence:
                # The response to a previous retirement may itself be lost.
                binding.sequence, binding.pending = binding.pending.sequence, None
                _save_table(file, binding)
            if view["current_revision"] != binding.revision:
                raise DeviceError("Table sync paused: the project source revision changed. Revoke and explicitly rebind to resume.")
            content, _ = _read_sync_bytes(path, state, binding)
            unstable = 0
            digest = sha256(content).hexdigest()
            if binding.pending and digest != binding.pending.sha256:
                sequence = binding.pending.sequence
                view = _check_table(state, actor, binding, retire=True)
                if view.get("pending_receipt") is not None:
                    recovered = _accept_table_receipt(file, binding, view["pending_receipt"])
                elif view["sequence"] == sequence:
                    binding.sequence, binding.pending = sequence, None
                    _save_table(file, binding)
                if view["current_revision"] != binding.revision:
                    raise DeviceError("Table sync paused: the project source revision changed. Revoke and explicitly rebind to resume.")
            if recovered is not None and not args.once:
                print(json.dumps(recovered), flush=True)
            if view["sequence"] != binding.sequence:
                raise DeviceError("Table sync paused: another client changed this binding.")
            if digest == binding.sha256 and binding.pending is None:
                changed = None
                if args.once:
                    return recovered or {"status": "unchanged", "source_id": binding.source,
                                         "revision": binding.revision, "sha256": binding.sha256}
            elif changed == digest or binding.pending is not None:
                if binding.pending is None:
                    binding.pending = _PendingTable(sequence=binding.sequence + 1, revision=binding.revision, sha256=digest)
                    _save_table(file, binding)
                receipt = _sync_request(state, actor, "PUT", "versions", sync_id=binding.sync_id,
                                        idempotency_key=str(binding.pending.sequence),
                                        expected_revision=binding.pending.revision, content=content)
                accepted = _accept_table_receipt(file, binding, receipt)
                if args.once:
                    return accepted
                print(json.dumps(accepted), flush=True)
                changed = None
            else:
                changed = digest
            failures = 0
        except _DeviceRequestError as exc:
            failures += 1
            if not exc.retryable or failures >= 3:
                raise
            sleep(min(2**failures, 8))
            continue
        except _TableReadPending:
            unstable += 1
            changed = None
            if unstable >= 3:
                raise
        sleep(args.interval)


def _fixed_job_binding(path, source):
    # P2 replaces this private JSON atomically. Do not wait for a foreground
    # sync watcher to release its long-lived writer lock just to read the binding.
    directory = path.with_name(path.name + ".table-sync")
    try:
        info = directory.lstat()
    except FileNotFoundError:
        raise DeviceError("Bind a single local table to this source first.") from None
    if (not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (os.name == "posix" and stat.S_IMODE(info.st_mode) & 0o077)):
        raise DeviceError("The table sync state directory must be local and private.")
    binding = _saved_table(directory / f"{source}.json")
    if binding is None or not isinstance(binding.sync_id, str) or not _SYNC_ID.fullmatch(binding.sync_id):
        raise DeviceError("Bind a single local table to this source first.")
    if binding.source != source or not re.fullmatch(r"project_[a-f0-9]{32}", binding.project):
        raise DeviceError("The saved table does not match the requested project source.")
    return binding


def _fixed_job_call(state, actor, operation, body, *, key=None):
    return _request(state.server, "POST", f"/device/v1/fixed-jobs/{operation}", state.device_token.get_secret_value(),
                    body=body, idempotency_key=key, project_user_token=actor)


def _fixed_job_receipt(reply, actor, binding, conversation, recipe, *, input_version=None):
    from .contracts import TaskStatus

    receipt = _receipt(reply, actor)
    fields = ("conversation_id", "source_id", "recipe", "column", "revision", "sha256", "status",
              "verified", "published", "available", "output_source_id", "output_revision", "total_rows", "group_count")
    data = {field: reply.get(field) for field in fields}
    output = data["output_source_id"]
    output_revision = data["output_revision"]
    if (data["conversation_id"] != conversation or data["source_id"] != binding.source or data["recipe"] != recipe
            or not isinstance(data["column"], str) or not data["column"]
            or not isinstance(data["sha256"], str) or not _SHA256.fullmatch(data["sha256"])
            or type(data["revision"]) is not int or data["revision"] < 1
            or any(type(data[field]) is not bool for field in ("verified", "published", "available"))
            or (data["available"] and not data["published"])
            or not isinstance(data["status"], str) or data["status"] not in {status.value for status in TaskStatus}
            or any(type(data[field]) is not int or data[field] < 1 for field in ("total_rows", "group_count"))
            or data["group_count"] > data["total_rows"]
            or any(actor in item or DEVICE_CREDENTIAL.search(item) for item in data.values() if isinstance(item, str))):
        raise DeviceError("The server returned a different or invalid fixed-job receipt.")
    if data["published"]:
        if (not data["verified"] or data["status"] != TaskStatus.SUCCEEDED
                or not isinstance(output, str) or not _SOURCE_ID.fullmatch(output)
                or output == binding.source
                or type(output_revision) is not int or output_revision < 1):
            raise DeviceError("The server returned an invalid fixed-job publication.")
    elif output is not None or output_revision is not None:
        raise DeviceError("The server returned an invalid fixed-job publication.")
    if input_version is not None and (data["column"], data["revision"], data["sha256"]) != input_version:
        raise DeviceError("The server returned a different or invalid fixed-job receipt.")
    return receipt | data


def _fixed_job_preview(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return "".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in raw)


def _fixed_job(path, state, args):
    from .fixed_job_recipe import MAX_INPUT_BYTES, RECIPE, count_csv

    conversation, key = args.conversation, args.idempotency_key
    if (not _SOURCE_ID.fullmatch(args.source) or not re.fullmatch(r"conv_[a-f0-9]{32}", conversation)
            or not _REQUEST_KEY.fullmatch(key) or DEVICE_CREDENTIAL.search(key)):
        raise DeviceError("Use valid project conversation and source IDs and an operation key.")
    actor = _user_token()
    if actor in key:
        raise DeviceError("Keep credentials separate from the operation key.")
    if _request(state.server, "GET", "/dialogue/skills", actor).get("device_fixed_jobs") != 1:
        raise DeviceError("Fixed data jobs are not enabled for this project user.")
    binding = _fixed_job_binding(path, args.source)
    target = {"conversation_id": conversation, "sync_id": binding.sync_id}
    if args.fixed_job_command == "status":
        reply = _fixed_job_call(state, actor, "status", target, key=key)
        return _fixed_job_receipt(reply, actor, binding, conversation, RECIPE)

    column = args.column
    if actor in column or DEVICE_CREDENTIAL.search(column):
        raise DeviceError("Keep credentials separate from the selected column.")
    if Path(binding.filename).suffix.lower() != ".csv":
        raise DeviceError("This recipe requires one synced CSV source.")
    checked = _fixed_job_call(state, actor, "check", target)
    revision, digest = checked.get("revision"), checked.get("sha256")
    if (any(checked.get(field) != value for field, value in (target | {
        "source_id": binding.source, "project_id": binding.project, "recipe": RECIPE,
    }).items()) or type(revision) is not int or revision < 1
            or not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
        raise DeviceError("The server returned a different fixed-job input version.")
    content, _ = _read_sync_bytes(path, state, binding, limit=MAX_INPUT_BYTES)
    if sha256(content).hexdigest() != digest:
        raise DeviceError("The local CSV differs from the latest synced version. Sync the file before running this job.")
    try:
        result = count_csv(content, column)
    except ValueError as exc:
        raise DeviceError(str(exc)) from None
    rendered = _fixed_job_preview(result)
    if actor in rendered or DEVICE_CREDENTIAL.search(rendered):
        raise DeviceError("The selected column contains device or project credentials and was not shared.")
    print(f"Computed locally: {RECIPE}, source {binding.source}, revision {revision}, SHA-256 {digest}.",
          file=sys.stderr)
    print(f"Column: {_fixed_job_preview(column)}. Result: {rendered}", file=sys.stderr)
    if not args.confirm and not _interactive_stdin():
        raise DeviceError("Confirm in a terminal, or use --confirm to submit this result.")
    _confirmed("Submit the displayed values, frequencies, and source version for independent verification?",
               args.confirm, declined="The fixed data job was not submitted.")
    current, _ = _read_sync_bytes(path, state, binding, limit=MAX_INPUT_BYTES)
    if sha256(current).hexdigest() != digest:
        raise DeviceError("The local CSV changed during confirmation. Sync the current version and start again.")
    try:
        reply = _fixed_job_call(state, actor, "submit", target | {
            "recipe": RECIPE, "column": column, "revision": revision, "sha256": digest, "result": result,
        }, key=key)
    except _DeviceRequestError as exc:
        if exc.retryable:
            raise DeviceError(f"{exc} Check fixed-job status with the same operation key before retrying.") from None
        raise
    return _fixed_job_receipt(reply, actor, binding, conversation, RECIPE, input_version=(column, revision, digest))


def _workspace_pages_command(path, state, args, *, revision=None, question=None, actor=None):
    from .device_workspace import WorkspaceReadError, list_text_files, read_selected_text
    from .workspace_pages import MAX_SNAPSHOT, visible_text_path

    actor = actor if actor is not None else _user_token()
    c = args.conversation
    binding = args.binding
    if not re.fullmatch(r"conv_[a-f0-9]{32}", c) or not re.fullmatch(r"workspace_[a-f0-9]{32}", binding):
        raise DeviceError("Select a valid project conversation and workspace binding.")
    checks = {"conversation_id": c, "binding_id": binding}
    key, chosen = None, None
    if args.workspace_command == "ask-long":
        chosen = args.file.replace("\\", "/")
        if not visible_text_path(chosen):
            raise DeviceError("Choose one relative workspace text file.")
        if not args.confirm and not _interactive_stdin():
            raise DeviceError("Confirm the file in a terminal, or preapprove it with --confirm.")
        question = question if question is not None else _question()
        key = args.idempotency_key or "device-snapshot-" + uuid4().hex
        if not _REQUEST_KEY.fullmatch(key) or actor in key or actor in question or DEVICE_CREDENTIAL.search(question + key):
            raise DeviceError("Enter a valid request key and keep credentials separate from the question.")
        checks["question_sha256"] = sha256(question.encode()).hexdigest()
    device_token = state.device_token.get_secret_value()
    endpoint = "/device/v1/workspace-snapshots"
    found = _request(state.server, "POST", endpoint + "/check", device_token, project_user_token=actor,
                     idempotency_key=key, body=checks)
    view = _public_view(found, _ACTIVE_WORKSPACE_FIELDS)
    if (view["binding_id"] != binding or view["conversation_id"] != c
            or any(actor in item for item in view.values() if isinstance(item, str))):
        raise DeviceError("The server returned a different workspace scope.")
    root, identity = _selected_root(path, state, view["directory_id"])
    try:
        if args.workspace_command == "list":
            if len(args.match) > 128:
                raise DeviceError("Use a name filter of up to 128 characters.")
            return {"items": list_text_files(root, expected_root=identity, match=args.match)}
        if found.get("snapshot_id"):
            if found.get("relative_path") != chosen:
                raise DeviceError("This request key belongs to a different file selection.")
            snapshot = found
        else:
            data = (_read_revision(root, identity, revision) if revision is not None else
                    read_selected_text(root, chosen, expected_root=identity, limit=MAX_SNAPSHOT))
            text = data.decode("utf-8", "strict")
            if actor in text or DEVICE_CREDENTIAL.search(text):
                raise DeviceError("The selected file contains a credential and was not uploaded.")
            print(f"Upload one snapshot of {_display_line(chosen)} ({len(data)} UTF-8 bytes) for this question?",
                  file=sys.stderr, flush=True)
            _confirmed("Authorize this snapshot?", args.confirm, declined="The workspace snapshot was not uploaded.")
            snapshot = _request(state.server, "POST", endpoint, device_token, project_user_token=actor,
                                idempotency_key=key,
                                body=checks | {"expected_generation": view["generation"], "relative_path": chosen,
                                               "file_sha256": sha256(data).hexdigest(),
                                               "content_base64": b64encode(data).decode("ascii")})
    except WorkspaceReadError as exc:
        raise DeviceError(str(exc)) from None
    except UnicodeDecodeError:
        raise DeviceError("Select a valid UTF-8 text file.") from None
    snapshot_id = snapshot.get("snapshot_id")
    if (not isinstance(snapshot_id, str) or not re.fullmatch(r"snapshot_[a-f0-9]{32}", snapshot_id)
            or actor in snapshot_id or snapshot.get("relative_path") != chosen):
        raise DeviceError("The server returned an invalid workspace snapshot receipt.")
    if revision is not None and snapshot.get("file_sha256") != revision.sha256:
        raise DeviceError("The project suggestion is tied to a different original file version.")
    return _receipt(_request(state.server, "POST", f"/conversations/{c}/messages", actor, idempotency_key=key,
                             body={"mode": "text", "text": question, "workspace_snapshot_id": snapshot_id}), actor)


_MANY_SNAPSHOTS = "/device/v1/workspace-snapshots/many"
_SNAPSHOT_ID = re.compile(r"snapshot_[a-f0-9]{32}")
_FILE_HASH = re.compile(r"[a-f0-9]{64}")


def _workspace_many_receipt(snapshot, actor, expected):
    from .workspace_pages import MAX_SNAPSHOT, MAX_SOURCES, visible_text_path

    sources, snapshot_id = snapshot.get("sources"), snapshot.get("snapshot_id")
    if (not isinstance(snapshot_id, str) or not _SNAPSHOT_ID.fullmatch(snapshot_id) or actor in snapshot_id
            or not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES):
        raise DeviceError("The server returned an invalid multi-source snapshot receipt.")
    selected = {}
    used_ids = {snapshot_id}
    for row in sources:
        source = _public_view(row, ("relative_path", "file_sha256", "snapshot_id"))
        path, digest, source_id = source["relative_path"], source["file_sha256"], source["snapshot_id"]
        if (not visible_text_path(path) or not _FILE_HASH.fullmatch(digest) or not _SNAPSHOT_ID.fullmatch(source_id)
                or path in selected or source_id in used_ids or any(actor in value for value in source.values())
                or type(size := row.get("total_bytes")) is not int or not 0 < size <= MAX_SNAPSHOT):
            raise DeviceError("The server returned an invalid multi-source snapshot receipt.")
        selected[path] = digest
        used_ids.add(source_id)
    if expected and expected != selected:
        raise DeviceError("This request key belongs to a different file selection or version.")
    return snapshot_id, selected


def _workspace_many_choose(items, max_sources):
    for number, item in enumerate(items, 1):
        status = f"{item['required_pages']} pages" if item["eligible"] else "over the per-file byte limit"
        print(f"{number}. {_display_line(item['relative_path'])} ({item['total_bytes']} UTF-8 bytes, {status}) "
              f"SHA-256 {item['file_sha256']}", file=sys.stderr)
        for match in item["preview"]:
            print(f"   line {match['line']}: {_display_line(match['text'])}", file=sys.stderr)
    print(f"Select up to {max_sources} file numbers separated by spaces, or Enter to cancel. "
          "Only selected files will be shared, so the answer may cover only part of the directory.",
          file=sys.stderr, flush=True)
    choices = sys.stdin.readline(64).split()
    if not 1 <= len(choices) <= max_sources or any(not re.fullmatch(r"[1-9][0-9]?", value) for value in choices):
        raise DeviceError("No valid file selection was made. No files were uploaded.")
    indices = [int(value) - 1 for value in choices]
    if len(set(indices)) != len(indices) or max(indices) >= len(items):
        raise DeviceError("Select distinct numbers from the preview. No files were uploaded.")
    return {items[index]["relative_path"]: items[index]["file_sha256"] for index in indices}


def _workspace_many_payload(root, identity, selected, actor):
    from .device_workspace import read_selected_text, required_workspace_pages, workspace_contains_credential
    from .workspace_pages import BYTE_PAGE, MAX_PAGES, MAX_SNAPSHOT, MAX_TOTAL

    sources = []
    total_bytes = total_pages = 0
    for path, digest in selected.items():
        data = read_selected_text(root, path, expected_root=identity, limit=MAX_SNAPSHOT)
        if sha256(data).hexdigest() != digest:
            raise DeviceError("A selected file changed after preview. Preview and confirm the current version first.")
        body = data.decode("utf-8", "strict")
        if b"\0" in data or workspace_contains_credential(path, body, actor):
            raise DeviceError("A selected file contains sensitive or unsupported data. No files were uploaded.")
        total_bytes += len(data)
        total_pages += required_workspace_pages(data, BYTE_PAGE)
        if total_bytes > MAX_TOTAL or total_pages > MAX_PAGES:
            raise DeviceError(f"The selection exceeds {MAX_TOTAL} UTF-8 bytes or {MAX_PAGES} readable pages. Select fewer files.")
        sources.append({"relative_path": path, "file_sha256": digest, "content_base64": b64encode(data).decode("ascii")})
    return sources


def _workspace_many_command(path, state, args):
    from .device_workspace import WorkspaceReadError, find_workspace_sources
    from .workspace_pages import BYTE_PAGE, MAX_PAGES, MAX_SNAPSHOT, MAX_SOURCES, MAX_TOTAL, visible_text_path

    c, binding = args.conversation, args.binding
    if not re.fullmatch(r"conv_[a-f0-9]{32}", c) or not re.fullmatch(r"workspace_[a-f0-9]{32}", binding):
        raise DeviceError("Select a valid project conversation and workspace binding.")
    if not args.preview and not args.select and not _interactive_stdin():
        raise DeviceError("Use --preview or provide explicitly approved --select PATH SHA256 entries.")
    if args.select and not args.idempotency_key:
        raise DeviceError("Use --idempotency-key with --select, and retain it for a retry.")
    if args.preview and args.idempotency_key:
        raise DeviceError("--preview does not stage a snapshot and does not need an operation key.")
    actor, question = _user_token(), _question()
    selected = dict(args.select or [])
    if (len(selected) != len(args.select or []) or len(selected) > MAX_SOURCES
            or any(not visible_text_path(name) or not _FILE_HASH.fullmatch(digest) or actor in name
                   for name, digest in selected.items())):
        raise DeviceError(f"Select up to {MAX_SOURCES} distinct relative paths with their preview SHA-256 values.")
    key = None if args.preview else args.idempotency_key or "device-many-" + uuid4().hex
    if (actor in question or DEVICE_CREDENTIAL.search(question)
            or key is not None and (not _REQUEST_KEY.fullmatch(key) or actor in key or DEVICE_CREDENTIAL.search(key))):
        raise DeviceError("Use a valid operation key and keep credentials separate from the question.")
    target = {"conversation_id": c, "binding_id": binding}
    if key is not None:
        target["question_sha256"] = sha256(question.encode("utf-8")).hexdigest()
    token = state.device_token.get_secret_value()
    try:
        found = _request(state.server, "POST", _MANY_SNAPSHOTS + "/check", token, body=target,
                         project_user_token=actor, idempotency_key=key)
        view = _public_view(found, _ACTIVE_WORKSPACE_FIELDS)
        if (view["binding_id"] != binding or view["conversation_id"] != c
                or any(actor in item for item in view.values() if isinstance(item, str))):
            raise DeviceError("The server returned a different workspace scope.")
        if found.get("snapshot_id"):
            snapshot_id, existing = _workspace_many_receipt(found, actor, selected)
            if not selected:
                for name, digest in existing.items():
                    print(f"{_display_line(name)} SHA-256 {digest}", file=sys.stderr)
                _confirmed("Resume submission with these already uploaded versions?", False,
                           declined="The existing snapshot was not submitted again.")
        else:
            root, identity = _selected_root(path, state, view["directory_id"])
            items = find_workspace_sources(root, question, expected_root=identity, user_token=actor,
                                           max_source_bytes=MAX_SNAPSHOT, page_size=BYTE_PAGE)
            if args.preview:
                return {"items": items, "max_sources": MAX_SOURCES, "max_bytes_per_source": MAX_SNAPSHOT,
                        "max_total_bytes": MAX_TOTAL, "max_total_pages": MAX_PAGES,
                        "notice": ("Only matches in eligible local text are shown. If the search reaches its time, byte, "
                                   "entry or file limit, it stops with an error. Preview uploads nothing. "
                                   "Selection authorizes uploading each entire chosen file.")}
            if not items:
                raise DeviceError("No matching local text was found within the search limits. No files were uploaded.")
            if not selected:
                selected = _workspace_many_choose(items, MAX_SOURCES)
                _confirmed("Upload the full text of each chosen file for this question?", False,
                           declined="No files were uploaded.")
            by_path = {item["relative_path"]: item for item in items}
            for name, digest in selected.items():
                item = by_path.get(name)
                if not item or item["file_sha256"] != digest:
                    raise DeviceError("A chosen match or version changed. Preview again. No files were uploaded.")
                if not item["eligible"]:
                    raise DeviceError(f"A chosen file exceeds {MAX_SNAPSHOT} UTF-8 bytes. No files were uploaded.")
            sources = _workspace_many_payload(root, identity, selected, actor)
            print(f"Submitting {len(sources)} of {len(items)} matched files with operation key {key}. "
                  "This uploads the full text of each selected file. "
                  "The answer only covers selected sources.", file=sys.stderr, flush=True)
            snapshot = _request(state.server, "POST", _MANY_SNAPSHOTS, token, project_user_token=actor,
                                idempotency_key=key, body=target | {"expected_generation": view["generation"],
                                                                    "sources": sources})
            snapshot_id, _ = _workspace_many_receipt(snapshot, actor, selected)
        return _receipt(_request(state.server, "POST", f"/conversations/{c}/messages", actor, idempotency_key=key,
                                 body={"mode": "text", "text": question, "workspace_snapshot_id": snapshot_id}), actor)
    except WorkspaceReadError as exc:
        raise DeviceError(str(exc)) from None
    except UnicodeDecodeError:
        raise DeviceError("Select only valid UTF-8 files. No files were uploaded.") from None
    except _DeviceRequestError as exc:
        if exc.retryable and key is not None:
            raise DeviceError(f"{exc} Retry the same question and selection with --idempotency-key {key}.") from None
        raise


_EXPORT_ID = re.compile(r"export_[a-f0-9]{32}")
_EXPORT_ROUTE = "/device/v1/exports/"
_EXPORT_TERMINAL = {"written", "cancelled", "conflict", "not_written", "expired", "revoked"}
_PROPOSAL_ID = re.compile(r"revision_[a-f0-9]{32}")


class _RevisionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relative_path: str
    version: str
    sha256: str


class _RevisionProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base: _RevisionBase
    conversation_id: str
    binding_id: str
    directory_id: str
    root_identity: str
    question_sha256: str
    reply_id: str | None = None


class _RevisionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base: _RevisionBase
    conversation_id: str
    binding_id: str
    message_id: str
    key: str


class _ExportJournal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    export_id: str
    request_hash: str
    directory_id: str
    directory_identity: str
    root_identity: str
    filename: str
    destination_digest: str
    format: str
    sha256: str
    size_bytes: int
    stage: str | None = None
    staged_identity: str | None = None
    permit: str | None = None
    outcome: str | None = None
    revision: _RevisionIntent | None = Field(default=None, exclude_if=lambda value: value is None)

    def intent(self):
        return {"export_id": self.export_id, "request_hash": self.request_hash}


def _save_export(path, journal):
    _write_private_state(path, journal.model_dump(mode="json"))
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _export_call(state, actor, operation, body, *, key=None):
    return _request(state.server, "POST", _EXPORT_ROUTE + operation, state.device_token.get_secret_value(),
                    project_user_token=actor, idempotency_key=key, body=body)


def _directory_for_export(state, actor, cid, workspace_id):
    conversation = _request(state.server, "GET", f"/conversations/{cid}", actor)
    project = conversation.get("project_id")
    if not isinstance(project, str) or not re.fullmatch(r"project_[a-f0-9]{32}", project):
        raise DeviceError("Select an original project conversation.")
    bindings = _request(state.server, "GET", f"/projects/{project}/workspaces", actor)
    for item in bindings.get("items", []):
        if item["id"] == workspace_id and item["status"] == "active" and _DIRECTORY_ID.fullmatch(item["directory_id"]):
            return item["directory_id"]
    raise DeviceError("Select one of the confirmed workspace directories for this project.")


def _export_destination(binding, directory_id, root_id, folder_id, filename):
    return sha256(json.dumps([binding, directory_id, root_id, folder_id, filename],
                            ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _init_export(path, state, actor, args):
    from .device_export_workspace import OUTPUT_DIRECTORY, initialize_export_directory

    if not re.fullmatch(r"conv_[a-f0-9]{32}", args.conversation) or not re.fullmatch(r"workspace_[a-f0-9]{32}", args.binding):
        raise DeviceError("Select a valid project conversation and workspace.")
    if _request(state.server, "GET", "/dialogue/skills", actor).get("device_export") != 1:
        raise DeviceError("Device export is not enabled for this project user.")
    directory_id = _directory_for_export(state, actor, args.conversation, args.binding)
    root, identity = _selected_root(path, state, directory_id)
    if not args.confirm and not _interactive_stdin():
        raise DeviceError("Confirm initializing the export directory in a terminal, or use --confirm.")
    print("Export directory: " + _display_line(str(root / OUTPUT_DIRECTORY)), file=sys.stderr)
    _confirmed("Initialize this dedicated export directory?", args.confirm, declined="Export initialization cancelled.")
    return {"directory": OUTPUT_DIRECTORY, "created": initialize_export_directory(root, identity)}


def _export_range(view):
    count = view.get("row_count")
    if type(count) is not int or count < 0:
        return ""
    unit = "data rows (excluding header)" if view["format"] == "csv" else "lines"
    return f"{count} {unit}, "


def _prepare_export(path, state, actor, args):
    from .device_export_workspace import OUTPUT_DIRECTORY, export_directory, valid_export_name

    if (not re.fullmatch(r"conv_[a-f0-9]{32}", args.conversation)
            or not re.fullmatch(r"workspace_[a-f0-9]{32}", args.binding)
            or not re.fullmatch(r"msg_[a-f0-9]{32}:assistant", args.message)
            or not re.fullmatch(r"art_[a-f0-9]{32}", args.artifact)
            or not valid_export_name(args.name) or Path(args.name).suffix.lower() not in {".txt", ".csv"}):
        raise DeviceError("Select a project reply, one verified result and a safe TXT or CSV filename.")
    key = args.idempotency_key
    if not _REQUEST_KEY.fullmatch(key) or DEVICE_CREDENTIAL.search(key) or actor in key:
        raise DeviceError("Use a valid request key without credentials.")
    directory_id = _directory_for_export(state, actor, args.conversation, args.binding)
    root, root_id = _selected_root(path, state, directory_id)
    with export_directory(root, root_id) as folder:
        destination = _export_destination(args.binding, directory_id, root_id, folder.identity, args.name)
        reply = _export_call(state, actor, "prepare", {
            "conversation_id": args.conversation, "message_id": args.message, "artifact_id": args.artifact,
            "binding_id": args.binding, "destination_digest": destination,
        }, key=key)
        if (reply["directory_id"] != directory_id or reply["destination_digest"] != destination
                or reply["conversation_id"] != args.conversation or reply["message_id"] != args.message
                or reply["artifact_id"] != args.artifact or reply["binding_id"] != args.binding
                or reply["format"] != Path(args.name).suffix.lower()[1:]
                or not _EXPORT_ID.fullmatch(reply["export_id"]) or not _SHA256.fullmatch(reply["request_hash"])
                or not _SHA256.fullmatch(reply["sha256"]) or type(reply["size_bytes"]) is not int):
            raise DeviceError("The server returned a different export selection or file type.")
        with _private_operation(path, ".exports", reply["export_id"]) as file:
            if not file.exists():
                _save_export(file, _ExportJournal(
                    export_id=reply["export_id"], request_hash=reply["request_hash"], directory_id=directory_id,
                    root_identity=root_id, directory_identity=folder.identity, filename=args.name,
                    destination_digest=destination, format=reply["format"], sha256=reply["sha256"], size_bytes=reply["size_bytes"],
                ))
        print(f"Selected {_display_line(str(root / OUTPUT_DIRECTORY / args.name))} "
              f"({reply['format']}, {_export_range(reply)}{reply['size_bytes']} bytes, SHA-256 {reply['sha256']}).", file=sys.stderr)
        preview = reply.pop("preview", "")
        if preview and actor not in preview and not DEVICE_CREDENTIAL.search(preview):
            print("Result preview: " + _display_line(preview), file=sys.stderr)
        return reply


def _read_revision(root, identity, base):
    from .device_revision import MAX_BASE_BYTES
    from .device_workspace import WorkspaceReadError, read_selected_text_version

    try:
        data, version = read_selected_text_version(root, base.relative_path, expected_root=identity, limit=MAX_BASE_BYTES)
    except (OSError, WorkspaceReadError):
        raise DeviceError("The original file is unavailable or has changed. Request a fresh revision.") from None
    if version != base.version or sha256(data).hexdigest() != base.sha256:
        raise DeviceError("The original file has changed. Request a fresh revision.")
    return data


def _propose_revision(path, state, actor, args):
    from .device_revision import MAX_BASE_BYTES, REVISION_INSTRUCTION, RevisionConflict, validate_revision_base
    from .device_workspace import read_selected_text_version
    from .workspace_pages import visible_text_path

    if _request(state.server, "GET", "/dialogue/skills", actor).get("device_revision") != 1:
        raise DeviceError("Device revisions are not enabled for this project user.")
    chosen = args.file.replace("\\", "/")
    key = args.idempotency_key
    if (not re.fullmatch(r"conv_[a-f0-9]{32}", args.conversation)
            or not re.fullmatch(r"workspace_[a-f0-9]{32}", args.binding)
            or not visible_text_path(chosen) or not _REQUEST_KEY.fullmatch(key)
            or actor in key or DEVICE_CREDENTIAL.search(key)):
        raise DeviceError("Select one relative project text file and a valid request key.")
    if not args.confirm and not _interactive_stdin():
        raise DeviceError("Confirm the selected original in a terminal, or use --confirm.")
    question = REVISION_INSTRUCTION + _question()
    if len(question) > _MAX_QUESTION_CHARS or actor in question or DEVICE_CREDENTIAL.search(question):
        raise DeviceError("Enter a shorter revision request without credentials.")
    question_hash = sha256(question.encode()).hexdigest()
    identifier = "revision_" + sha256((args.conversation + ":" + key).encode()).hexdigest()[:32]
    directory_id = _directory_for_export(state, actor, args.conversation, args.binding)
    root, root_id = _selected_root(path, state, directory_id)
    with _private_operation(path, ".revision-proposals", identifier) as file:
        if file.exists():
            saved = _RevisionProposal.model_validate_json(_read_private_state(file))
            if (saved.base.relative_path, saved.binding_id, saved.question_sha256, saved.directory_id, saved.root_identity) != (
                chosen, args.binding, question_hash, directory_id, root_id,
            ):
                raise DeviceError("This proposal key belongs to a different original selection or request.")
        else:
            data, version = read_selected_text_version(root, chosen, expected_root=root_id, limit=MAX_BASE_BYTES)
            try:
                validate_revision_base(data)
            except RevisionConflict as exc:
                raise DeviceError(str(exc)) from None
            saved = _RevisionProposal(
                base=_RevisionBase(relative_path=chosen, version=version, sha256=sha256(data).hexdigest()),
                conversation_id=args.conversation, binding_id=args.binding, directory_id=directory_id,
                root_identity=root_id, question_sha256=question_hash,
            )
            _write_private_state(file, saved.model_dump(mode="json"))
        receipt = _workspace_pages_command(path, state, args, revision=saved.base, question=question, actor=actor)
        if saved.reply_id is not None and receipt["reply_id"] != saved.reply_id:
            raise DeviceError("The server returned a different project reply for this proposal.")
        saved.reply_id = receipt["reply_id"]
        _write_private_state(file, saved.model_dump(mode="json"))
        return receipt | {"proposal_id": identifier, "conversation_id": args.conversation, "base_sha256": saved.base.sha256}


def _revision_preview(state, actor, selection, directory_id, destination, original):
    from .device_revision import RevisionConflict, apply_revision

    try:
        view = _export_call(state, actor, "prepare-revision", {
            "conversation_id": selection.conversation_id, "message_id": selection.message_id,
            "binding_id": selection.binding_id, "destination_digest": destination,
            "base_sha256": selection.base.sha256,
        }, key=selection.key)
    except _DeviceRequestError as exc:
        if exc.status_code == 409:
            raise DeviceError("Revision conflict: check the original passage, file version, and request key.") from None
        if exc.status_code == 400:
            raise DeviceError("The project reply is not a valid single-file revision. Request a fresh suggestion.") from None
        raise
    if (view.get("operation") != "save_revision" or view.get("original_changed") is not False
            or view["conversation_id"] != selection.conversation_id or view["message_id"] != selection.message_id
            or view["binding_id"] != selection.binding_id or view["directory_id"] != directory_id
            or view["base_sha256"] != selection.base.sha256 or view["destination_digest"] != destination
            or view["format"] != Path(selection.base.relative_path).suffix.lower()[1:]
            or not _EXPORT_ID.fullmatch(view["export_id"]) or not _SHA256.fullmatch(view["request_hash"])):
        raise DeviceError("The server returned a different revision selection.")
    patch = view.pop("proposal", None)
    if view["status"] not in {"prepared", "approved"}:
        return view, None
    if not isinstance(patch, str) or actor in patch or DEVICE_CREDENTIAL.search(patch):
        raise DeviceError("The server returned an invalid revision preview.")
    try:
        updated, diff = apply_revision(original, patch)
    except RevisionConflict as exc:
        raise DeviceError(str(exc)) from None
    if (sha256(patch.encode()).hexdigest() != view["suggestion_sha256"] or
            sha256(updated).hexdigest() != view["sha256"] or len(updated) != view["size_bytes"]):
        raise DeviceError("The preview does not match the project revision.")
    return view, diff


def _show_revision(root, filename, base, view, diff):
    from .device_export_workspace import OUTPUT_DIRECTORY

    print(f"Original (kept): {_display_line(str(root / base.relative_path))} (SHA-256 {view['base_sha256']}).",
          file=sys.stderr)
    print(f"Save revised copy: {_display_line(str(root / OUTPUT_DIRECTORY / filename))} "
          f"({view['size_bytes']} bytes, SHA-256 {view['sha256']}).", file=sys.stderr)
    for line in diff.split("\n"):
        print("".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in line), file=sys.stderr)


def _prepare_revision(path, state, actor, args):
    from .device_export_workspace import export_directory, valid_export_name

    if (not _PROPOSAL_ID.fullmatch(args.proposal) or not _REQUEST_KEY.fullmatch(args.idempotency_key)
            or actor in args.idempotency_key or DEVICE_CREDENTIAL.search(args.idempotency_key)
            or not valid_export_name(args.name) or Path(args.name).suffix.lower() not in {".txt", ".md"}):
        raise DeviceError("Select a saved proposal, a new TXT or Markdown filename, and a valid request key.")
    with _private_operation(path, ".revision-proposals", args.proposal) as proposal_file:
        if not proposal_file.exists():
            raise DeviceError("This proposal has no local file selection. Run revision propose on the original device.")
        proposal = _RevisionProposal.model_validate_json(_read_private_state(proposal_file))
    if proposal.reply_id is None:
        raise DeviceError("The project proposal was not submitted. Retry revision propose with its original key.")
    if Path(args.name).suffix.lower() != Path(proposal.base.relative_path).suffix.lower():
        raise DeviceError("Use the same file extension for the revised copy as the original.")
    root, root_id = _selected_root(path, state, proposal.directory_id)
    if root_id != proposal.root_identity:
        raise DeviceError("The confirmed workspace directory has changed.")
    original = _read_revision(root, root_id, proposal.base)
    selection = _RevisionIntent(base=proposal.base, conversation_id=proposal.conversation_id,
                                binding_id=proposal.binding_id, message_id=proposal.reply_id, key=args.idempotency_key)
    with export_directory(root, root_id) as folder:
        destination = _export_destination(selection.binding_id, proposal.directory_id, root_id, folder.identity, args.name)
        view, diff = _revision_preview(state, actor, selection, proposal.directory_id, destination, original)
        with _private_operation(path, ".exports", view["export_id"]) as file:
            if not file.exists():
                _save_export(file, _ExportJournal(
                    export_id=view["export_id"], request_hash=view["request_hash"], directory_id=proposal.directory_id,
                    root_identity=root_id, directory_identity=folder.identity, filename=args.name,
                    destination_digest=destination, format=view["format"], sha256=view["sha256"], size_bytes=view["size_bytes"],
                    revision=selection,
                ))
        if diff is not None:
            _show_revision(root, args.name, selection.base, view, diff)
        return view


def _download_export(state, actor, journal):
    from .device_export_workspace import MAX_EXPORT_BYTES

    if not 0 < journal.size_bytes <= MAX_EXPORT_BYTES:
        raise DeviceError("The export exceeds the file size limit.")
    headers = {"Authorization": "Bearer " + state.device_token.get_secret_value(),
               "X-Dara-User-Authorization": "Bearer " + actor, "Accept-Encoding": "identity"}
    try:
        with httpx.Client(timeout=10, verify=True, follow_redirects=False, trust_env=False) as client:
            with client.stream("POST", state.server + _EXPORT_ROUTE + "content", headers=headers, json=journal.intent()) as reply:
                if not reply.is_success:
                    raise DeviceError(f"Export download was refused (HTTP {reply.status_code}).")
                if reply.headers.get("X-Content-Hash") != "sha256:" + journal.sha256:
                    raise DeviceError("The download does not match the approved export hash.")
                data = bytearray()
                for part in reply.iter_bytes():
                    if len(data) + len(part) > journal.size_bytes:
                        raise DeviceError("The download exceeds the approved export size.")
                    data.extend(part)
    except httpx.HTTPError:
        raise DeviceError("The export download was interrupted.") from None
    if len(data) != journal.size_bytes or sha256(data).hexdigest() != journal.sha256:
        raise DeviceError("The download does not match the approved bytes.")
    return bytes(data)


def _export_receipt(state, actor, journal, outcome):
    # Only the permit holder reports a fact about its actual local attempt.
    return _export_call(state, actor, "receipt", journal.intent() | {
        "permit": journal.permit, "outcome": outcome, "sha256": journal.sha256 if outcome == "written" else None,
    })


def _export_cleanup(folder, journal):
    if journal.stage and journal.outcome != "unknown":
        try:
            folder.discard(journal.stage, journal.staged_identity)
        except (OSError, RuntimeError):
            print("The original export staging file could not be safely cleaned up.", file=sys.stderr)


def _reconcile_export(file, folder, state, actor, journal, view):
    if view["status"] in _EXPORT_TERMINAL or not journal.permit or not journal.staged_identity:
        return view
    if folder.proof(journal.filename, journal.staged_identity, journal.sha256, journal.size_bytes):
        journal.outcome = "written"
    elif journal.outcome not in {"conflict", "not_written"}:
        journal.outcome = "unknown"
    _save_export(file, journal)
    _export_cleanup(folder, journal)
    return _export_receipt(state, actor, journal, journal.outcome)


def _perform_export(path, file, state, actor, args, journal, *, revision=False):
    from .device_export_workspace import OUTPUT_DIRECTORY, export_directory

    if journal.export_id != args.export:
        raise DeviceError("The saved export does not match this operation.")
    if bool(journal.revision) != revision:
        raise DeviceError("Use the command for the original operation type.")
    view = _export_call(state, actor, "status", journal.intent())
    if (view["request_hash"] != journal.request_hash or view["destination_digest"] != journal.destination_digest
            or view["sha256"] != journal.sha256 or view["size_bytes"] != journal.size_bytes
            or (view.get("operation") == "save_revision") != revision):
        raise DeviceError("The server returned a different export operation.")
    if args.export_command == "cancel":
        return _export_call(state, actor, "decision", journal.intent() | {"decision": "cancel"})
    if view["status"] in _EXPORT_TERMINAL or (args.export_command == "status" and not journal.permit):
        return view
    root, identity = _selected_root(path, state, journal.directory_id)
    if identity != journal.root_identity:
        raise DeviceError("The approved export workspace has changed.")
    with export_directory(root, identity) as folder:
        destination = _export_destination(view.get("binding_id"), journal.directory_id, identity,
                                          folder.identity, journal.filename)
        if folder.identity != journal.directory_identity or destination != journal.destination_digest:
            raise DeviceError("The approved output directory has changed.")
        if view["status"] in {"writing", "unknown"}:
            return _reconcile_export(file, folder, state, actor, journal, view)
        if args.export_command == "status":
            return view
        if not args.confirm and not _interactive_stdin():
            raise DeviceError("Confirm this single-file export in a terminal, or use --confirm to preapprove it.")
        if journal.revision:
            original = _read_revision(root, identity, journal.revision.base)
            preview, diff = _revision_preview(state, actor, journal.revision, journal.directory_id, destination, original)
            if (preview["export_id"] != journal.export_id or preview["request_hash"] != journal.request_hash
                    or preview["sha256"] != journal.sha256):
                raise DeviceError("The original revision preview has changed.")
            if diff is None:
                return preview
            _show_revision(root, journal.filename, journal.revision.base, preview, diff)
        else:
            print(f"Export {_display_line(str(root / OUTPUT_DIRECTORY / journal.filename))} "
                  f"({journal.format}, {_export_range(view)}{journal.size_bytes} bytes, SHA-256 {journal.sha256}).", file=sys.stderr)
        try:
            prompt = ("Save this revised copy and keep the original?" if revision
                      else "Create this file without replacing an existing file?")
            _confirmed(prompt, args.confirm, declined="Revision cancelled." if revision else "Export cancelled.")
        except DeviceError:
            _export_call(state, actor, "decision", journal.intent() | {"decision": "cancel"})
            raise
        if journal.revision:
            _read_revision(root, identity, journal.revision.base)
        _export_call(state, actor, "decision", journal.intent() | {"decision": "approve"})
        if journal.stage is not None:
            folder.discard(journal.stage, journal.staged_identity)
        data = _download_export(state, actor, journal)
        journal.stage, journal.staged_identity = folder.stage(data)
        _save_export(file, journal)
        try:
            permit = _export_call(state, actor, "begin-write", journal.intent())
        except _DeviceRequestError as exc:
            if not exc.retryable:
                folder.discard(journal.stage, journal.staged_identity)
                journal.stage, journal.staged_identity = None, None
                _save_export(file, journal)
            raise
        if (permit.get("status") != "writing" or permit.get("request_hash") != journal.request_hash
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", str(permit.get("permit")))):
            raise DeviceError("The server returned an invalid write permit.")
        journal.permit = permit["permit"]
        _save_export(file, journal)
        try:
            if journal.revision:
                _read_revision(root, identity, journal.revision.base)
            if datetime.fromisoformat(permit["write_expires_at"]) <= datetime.now(timezone.utc):
                journal.outcome = "not_written"
            else:
                folder.publish(journal.stage, journal.filename, journal.staged_identity)
                journal.outcome = "written"
        except DeviceError as exc:
            print(exc, file=sys.stderr)
            journal.outcome = "not_written"
        except FileExistsError:
            journal.outcome = "conflict"
        except (OSError, RuntimeError):
            journal.outcome = "unknown"
        _save_export(file, journal)
        _export_cleanup(folder, journal)
        return _export_receipt(state, actor, journal, journal.outcome)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=get_daclaw_home() / "state" / "harness-device.json")
    commands = parser.add_subparsers(dest="command", required=True)
    pair = commands.add_parser("pair", help="pair this device using a one-time code on stdin")
    pair.add_argument("--server", required=True)
    register = commands.add_parser("register", help="select a directory and request project confirmation")
    register.add_argument("directory", type=Path)
    register.add_argument("--alias", required=True)
    register.add_argument("--new-selection", action="store_true", help="request a new grant after revocation or expiry")
    commands.add_parser("status", help="check the current device credential")
    ask = commands.add_parser("ask", help="read relevant excerpts locally and submit one project message")
    ask.add_argument("--conversation", required=True)
    ask.add_argument("--binding", required=True)
    ask.add_argument("--idempotency-key", help="reuse this key for an explicit retry of the same question")
    resume = commands.add_parser("resume-wait", help="review and continue one waiting project question")
    resume.add_argument("--wait", required=True)
    resume.add_argument("--confirm", action="store_true", help="preapprove this question and its bounded local excerpts")
    workspace = commands.add_parser("workspace", help="choose workspace text for paged reading")
    workspace_commands = workspace.add_subparsers(dest="workspace_command", required=True)
    listing = workspace_commands.add_parser("list", help="locally list visible authorized text names")
    listing.add_argument("--match", default="", help="filter by a literal part of the relative name")
    long = workspace_commands.add_parser("ask-long", help="submit a project question with one explicitly selected text snapshot")
    long.add_argument("--file", required=True, help="relative name from workspace list")
    long.add_argument("--idempotency-key")
    long.add_argument("--confirm", action="store_true", help="preapprove uploading this single text snapshot")
    many = workspace_commands.add_parser("ask-many", help="find local matches and choose text files for a project question")
    many_selection = many.add_mutually_exclusive_group()
    many_selection.add_argument("--preview", action="store_true",
                                help="show local matches without upload (scan limits stop the search with an error)")
    many_selection.add_argument("--select", nargs=2, metavar=("PATH", "SHA256"), action="append",
                                help="approve uploading a full file from a preview (repeat for each file)")
    many.add_argument("--idempotency-key", help="reuse this key for the same question and file versions")
    for workspace_command in (listing, long, many):
        workspace_command.add_argument("--conversation", required=True)
        workspace_command.add_argument("--binding", required=True)
    sync = commands.add_parser("sync", help="publish updates to one locally selected project table")
    sync_commands = sync.add_subparsers(dest="sync_command", required=True)
    bind = sync_commands.add_parser("bind", help="authorize one file to publish versions of a project source")
    bind.add_argument("filename", type=Path)
    bind.add_argument("--project", required=True)
    bind.add_argument("--workspace", required=True)
    bind.add_argument("--directory-id", help="choose a prior registration when the same directory was registered again")
    bind.add_argument("--source", required=True)
    bind.add_argument("--expected-revision", required=True, type=int)
    bind.add_argument("--confirm", action="store_true")
    bind.add_argument("--new-selection", action="store_true")
    watch = sync_commands.add_parser("watch", help="sync this source while the foreground process is running")
    watch.add_argument("--source", required=True)
    watch.add_argument("--interval", type=float, default=2)
    watch.add_argument("--once", action="store_true")
    fixed_job = commands.add_parser("fixed-job", help="compute one fixed result from a synced local CSV")
    job_commands = fixed_job.add_subparsers(dest="fixed_job_command", required=True)
    run_job = job_commands.add_parser("run", help="preview and submit a complete column frequency table")
    run_job.add_argument("--column", required=True)
    run_job.add_argument("--confirm", action="store_true", help="preapprove submitting the computed result")
    job_status = job_commands.add_parser("status", help="read status for a previously submitted operation")
    for command in (run_job, job_status):
        for field in ("conversation", "source", "idempotency-key"):
            command.add_argument("--" + field, required=True)
    export = commands.add_parser("export", help="save one explicitly approved project result to this device")
    export_commands = export.add_subparsers(dest="export_command", required=True)
    init_export = export_commands.add_parser("init", help="explicitly initialize DaraExports in the approved local workspace")
    init_export.add_argument("--conversation", required=True)
    init_export.add_argument("--binding", required=True)
    init_export.add_argument("--confirm", action="store_true")
    prepare_export = export_commands.add_parser("prepare", help="preview one export without writing a file")
    for field in ("conversation", "message", "artifact", "binding", "name", "idempotency-key"):
        prepare_export.add_argument("--" + field, required=True)
    run_export = export_commands.add_parser("run", help="confirm and create the approved file without replacement")
    run_export.add_argument("--confirm", action="store_true")
    status_export = export_commands.add_parser("status", help="read status and reconcile a known local receipt")
    cancel_export = export_commands.add_parser("cancel", help="cancel an export that has no writing permit")
    for export_command in (run_export, status_export, cancel_export):
        export_command.add_argument("--export", required=True)
    revision = commands.add_parser("revision", help="save a new revision of one explicitly selected text file")
    revision_commands = revision.add_subparsers(dest="export_command", required=True)
    propose = revision_commands.add_parser("propose", help="request a revision of one text file in the original project")
    for field in ("conversation", "binding", "file", "idempotency-key"):
        propose.add_argument("--" + field, required=True)
    propose.add_argument("--confirm", action="store_true", help="preapprove uploading this one text snapshot")
    propose.set_defaults(workspace_command="ask-long")
    prepare_revision = revision_commands.add_parser("prepare", help="preview the exact revision without saving the file")
    for field in ("proposal", "name", "idempotency-key"):
        prepare_revision.add_argument("--" + field, required=True)
    save = revision_commands.add_parser("save", help="confirm and save the revision alongside the preserved original")
    save.add_argument("--confirm", action="store_true")
    for command in (save, revision_commands.add_parser("status"), revision_commands.add_parser("cancel")):
        command.add_argument("--export", required=True)
    args = parser.parse_args(argv)

    try:
        path = args.state.expanduser()
        if args.command == "pair":
            result = _pair(path, args.server)
        else:
            state = _load_state(path)
            if args.command == "register":
                result = _register(path, state, args.directory, args.alias, new_selection=args.new_selection)
            elif args.command == "ask":
                result = _ask(path, state, args.conversation, args.binding, args.idempotency_key)
            elif args.command == "resume-wait":
                result = _resume_wait(path, state, args.wait, confirmed=args.confirm)
            elif args.command == "workspace":
                operation = _workspace_many_command if args.workspace_command == "ask-many" else _workspace_pages_command
                result = operation(path, state, args)
            elif args.command == "fixed-job":
                result = _fixed_job(path, state, args)
            elif args.command in {"export", "revision"}:
                from .device_workspace import WorkspaceReadError
                try:
                    actor = _user_token()
                    if args.command == "revision" and args.export_command == "propose":
                        result = _propose_revision(path, state, actor, args)
                    elif args.export_command == "init":
                        result = _init_export(path, state, actor, args)
                    elif args.export_command == "prepare":
                        prepare = _prepare_revision if args.command == "revision" else _prepare_export
                        result = prepare(path, state, actor, args)
                    else:
                        if not _EXPORT_ID.fullmatch(args.export):
                            raise DeviceError("Select a valid write operation ID.")
                        with _private_operation(path, ".exports", args.export) as file:
                            journal = _ExportJournal.model_validate_json(_read_private_state(file))
                            result = _perform_export(path, file, state, actor, args, journal,
                                                     revision=args.command == "revision")
                            if journal.revision:
                                from .device_export_workspace import OUTPUT_DIRECTORY

                                result |= {"original_relative_path": journal.revision.base.relative_path,
                                           "revision_relative_path": f"{OUTPUT_DIRECTORY}/{journal.filename}"}
                except WorkspaceReadError as exc:
                    raise DeviceError(str(exc)) from None
            elif args.command == "sync":
                with _sync_state(path, args.source) as file:
                    if args.sync_command == "bind":
                        result = _bind_table(path, file, state, args)
                    else:
                        try:
                            result = _watch_table(path, file, state, args)
                        except KeyboardInterrupt:
                            return 0
            else:
                reply = _request(state.server, "GET", "/device/v1/status", state.device_token.get_secret_value())
                result = _public_view(reply.get("device"), _DEVICE_FIELDS)
    except DeviceError as error:
        print(error, file=sys.stderr)
        return 1
    except (EOFError, OSError, RuntimeError, ValueError):
        print("Cannot complete the requested device operation with the selected local state.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    if args.command == "workspace" and args.workspace_command == "ask-many":
        rendered = json.dumps(result, ensure_ascii=False)
        # Redirected Windows output can use a legacy code page. Preserve all preview text in JSON.
        try:
            rendered.encode(sys.stdout.encoding or "utf-8")
        except UnicodeEncodeError:
            rendered = json.dumps(result, ensure_ascii=True)
        print(rendered)
    else:
        print(json.dumps(result, ensure_ascii=False))
    if args.command in {"export", "revision"} and args.export_command in {"run", "save"} and result["status"] != "written":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
