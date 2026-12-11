"""Pair a device and declare a selected local directory to Dara."""

from __future__ import annotations

import argparse
import getpass
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from uuid import uuid4
import warnings

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from daclaw_constants import get_daclaw_home

from .device_labels import DEVICE_CREDENTIAL, device_label

_PAIRING_CODE = re.compile(r"dara-pair-[A-Za-z0-9_-]{43}")
_DEVICE_TOKEN = re.compile(r"dara-device-[A-Za-z0-9_-]{43}")
_MAX_STATE_BYTES = 1024 * 1024
_DEVICE_FIELDS = ("id", "name", "project_id", "generation", "status", "expires_at")
_WORKSPACE_FIELDS = ("id", "directory_id", "alias", "device_id", "project_id", "generation", "status", "expires_at")


class DeviceError(Exception):
    """An error whose message is suitable for the device's terminal."""


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str
    alias: str
    directory_id: str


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


def _pairing_code() -> str:
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                code = getpass.getpass("Pairing code: ").strip()
            except getpass.GetPassWarning:
                raise DeviceError("Cannot read the pairing code without echo on this terminal.") from None
    else:
        code = sys.stdin.readline(128).strip()
    if not _PAIRING_CODE.fullmatch(code):
        raise DeviceError("A valid one-time pairing code is required.")
    return code


def _load_state(path: Path) -> _State:
    try:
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
        state = _State.model_validate_json(raw)
    except FileNotFoundError:
        raise DeviceError("Pair this device first.") from None
    except (OSError, ValidationError):
        raise DeviceError("Cannot read the local device state.") from None
    state.server = _server_url(state.server)
    if not _DEVICE_TOKEN.fullmatch(state.device_token.get_secret_value()):
        raise DeviceError("The saved device credential is invalid. Pair using a new --state file.")
    return state


def _save_state(path: Path, state: _State) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    values = state.model_dump(mode="json", exclude={"device_token"})
    # Persist the credential on the device so separate CLI invocations can
    # authenticate. NamedTemporaryFile is private on POSIX before it is renamed.
    values["device_token"] = state.device_token.get_secret_value()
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
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _request(server: str, method: str, suffix: str, token: str, *, body: dict | None = None) -> dict:
    try:
        with httpx.Client(timeout=10, verify=True, follow_redirects=False, trust_env=False) as client:
            response = client.request(
                method, server + suffix, headers={"Authorization": "Bearer " + token}, json=body,
            )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise DeviceError("Could not contact the device management server.") from None
    if not response.is_success:
        # The server may have echoed request details. Report only the status.
        raise DeviceError(f"The device management server rejected the request (HTTP {response.status_code}).")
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
    reply = _request(
        state.server, "POST", "/device/v1/directories", state.device_token.get_secret_value(),
        body={"directory_id": selection.directory_id, "alias": selection.alias},
    )
    return _public_view(reply, _WORKSPACE_FIELDS)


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
    args = parser.parse_args(argv)

    try:
        path = args.state.expanduser()
        if args.command == "pair":
            result = _pair(path, args.server)
        else:
            state = _load_state(path)
            if args.command == "register":
                result = _register(path, state, args.directory, args.alias, new_selection=args.new_selection)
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
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
