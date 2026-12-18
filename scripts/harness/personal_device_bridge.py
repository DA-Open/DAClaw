"""Native folder selection for the single-user loopback web service."""
import asyncio
from hashlib import sha256
from pathlib import Path
import subprocess
import sys

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from harness import device_cli
from harness.api.errors import ApiError
from harness.contracts import ErrorCode, InvalidTransition, NotFound
from harness.device_labels import device_label
from harness.local_devices import DeviceAuthenticationError
from scripts.harness.local_device_session import install_local_session
from scripts.harness.local_folder_projects import install_folder_projects
from scripts.harness.local_folder_tree import install_folder_tree
from scripts.harness.local_folder_write_routes import install_folder_writes


class DirectoryChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    device_id: str | None = Field(default=None, max_length=80, min_length=1)
    alias: str = Field(min_length=1, max_length=80)
    validate_alias = field_validator("alias")(device_label)


_MAC_PICK_FOLDER = """
try
    return POSIX path of (choose folder with prompt "DaraOS · 选择要授权给当前项目的文件夹")
on error errMessage number errNumber
    if errNumber is -128 then return ""
    error errMessage number errNumber
end try
"""


def _mac_selected_path(path: Path) -> Path:
    # macOS exposes /tmp and /var as aliases for system-owned /private paths.
    # Normalize only these OS aliases before the normal no-follow root check.
    if path.anchor == "/" and len(path.parts) > 1 and path.parts[1] in {"tmp", "var"}:
        alias = Path("/") / path.parts[1]
        real = Path("/private") / alias.name
        if alias.is_symlink() and alias.readlink() in {real, real.relative_to("/")}:
            return real.joinpath(*path.parts[2:])
    return path


def pick_folder():
    # Never take a path from the browser or return one in an API response.
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/bin/osascript", "-e", _MAC_PICK_FOLDER], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=90, check=True)
        selected = result.stdout.decode("utf-8").removesuffix("\n")
        return _mac_selected_path(Path(selected)) if selected else None

    # Windows and existing development environments use the Tk picker.
    program = """
import tkinter as tk
from tkinter import filedialog
import sys
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
folder = filedialog.askdirectory(parent=root, title="DaraOS · 选择要授权给当前项目的文件夹", mustexist=True)
root.destroy()
if folder:
    sys.stdout.buffer.write(folder.encode("utf-8"))
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=90,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
    return Path(result.stdout.decode("utf-8")) if result.stdout else None


def install(app, system, owner, folder, *, host="127.0.0.1:5187",
            server="http://127.0.0.1:8190/personal-device", chooser=pick_folder, folder_tree=True, reveal=None):
    devices = system.local_devices
    if devices is None:
        return
    mutex = asyncio.Lock()
    base = "/projects/{project_id}/local-device"

    def available(request):
        return (request.state.actor == owner and request.state.login_method in ("feishu", "local_session", "bearer")
                and request.client is not None and request.client.host == "127.0.0.1"
                and request.headers.get("host") == host and request.headers.get("sec-fetch-site") == "same-origin"
                and (request.method == "GET" or request.headers.get("origin") == "http://" + host)
                and devices.enabled(owner))

    app.state.local_device_bridge = available
    owner_key = sha256("\0".join((owner.scope_id, owner.actor_id)).encode()).hexdigest()
    session = install_local_session(app, owner_key=owner_key, folder=folder, server=server,
                                    clock=system.clock, available=available)

    def state_path(project_id):
        slot = sha256("\0".join((owner.scope_id, owner.actor_id, project_id)).encode()).hexdigest()
        return folder / (slot + ".json")

    install_folder_projects(app, system=system, owner=owner, session=session, state_path=state_path,
                            available=available, chooser=chooser, picker_lock=mutex)
    if folder_tree:
        tree = install_folder_tree(app, system=system, owner=owner, session=session, state_path=state_path,
                                   available=available, reveal=reveal)
        install_folder_writes(app, tree, folder, available)

    async def local_state(request, project_id):
        if not available(request):
            raise NotFound("此入口仅限本人版网页。")
        await system.dialogue.store.get("projects", project_id, owner)
        path = state_path(project_id)
        if not path.exists():
            return path, None, None
        try:
            state = device_cli._load_state(path)
            if state.server != server:
                raise InvalidTransition("当前设备入口已变化，请检查本机配置。")
            device = await devices.authenticate(state.device_token.get_secret_value())
        except DeviceAuthenticationError:
            return path, None, None  # revoked or expired
        except (OSError, device_cli.DeviceError):
            raise InvalidTransition("无法读取本机配对记录，请检查本人版服务。") from None
        if device["project_id"] != project_id or not any(
                row["id"] == device["id"] for row in await devices.devices(owner)):
            raise NotFound("此设备不属于当前项目。")
        return path, state, device

    @app.get(base)
    async def status(project_id: str, request: Request):
        _, _, device = await local_state(request, project_id)
        return {"device": device}

    async def connect(project_id, path):
        issued = await devices.start_pairing(owner, project_id, "我的电脑")
        result = await devices.exchange(issued["code"])
        state = device_cli._State(server=server, device_token=SecretStr(result["device_token"]), selections=[])
        try:
            device_cli._save_state(path, state)
        except (OSError, device_cli.DeviceError):
            await devices.revoke_device(owner, result["device"]["id"])
            raise InvalidTransition("无法保存本机配对，请检查本机存储后重试。") from None
        return state

    @app.post(base + "/directory")
    async def directory(project_id: str, data: DirectoryChoice, request: Request):
        if mutex.locked():
            raise InvalidTransition("请先完成当前目录选择。")
        async with mutex:
            async with session.lock:
                epoch = await session.legacy_selection_epoch()
            path, state, device = await local_state(request, project_id)
            if data.device_id and (not device or device["id"] != data.device_id):
                raise InvalidTransition("设备已变更，请刷新后重新连接。")
            try:
                selected = await asyncio.to_thread(chooser)
                if not selected or await request.is_disconnected():
                    return {"binding": None}
                async with session.lock:
                    if epoch != await session.legacy_selection_epoch():
                        raise InvalidTransition("本机连接已变化，请重新选择。")
                    if state is None:
                        state = await connect(project_id, path)
                    # Registration is a pending request. The web user must still
                    # confirm the exact binding before any directory can be read.
                    row = await asyncio.to_thread(device_cli._register, path, state, selected, data.alias, new_selection=False)
                    if row["status"] in ("expired", "revoked"):
                        row = await asyncio.to_thread(device_cli._register, path, state, selected, data.alias, new_selection=True)
                return {"binding": row}
            except subprocess.TimeoutExpired:
                raise ApiError(408, ErrorCode.INVALID_REQUEST, "选择文件夹已超时，请重新选择。") from None
            except (OSError, subprocess.SubprocessError, device_cli.DeviceError, ValueError):
                raise ApiError(503, ErrorCode.INTERNAL, "无法登记目录，请确认本机设备和文件夹可用。") from None
