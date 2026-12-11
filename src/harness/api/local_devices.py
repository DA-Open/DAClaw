"""Owner management and separate credential-only device enrollment routes."""

from ipaddress import ip_address

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from ..contracts import ErrorCode, HarnessError
from ..device_labels import MAX_DEVICE_LABEL_LENGTH, device_label
from .auth import bearer_token


PAIR_CALL = ("POST", "/device/v1/pair")
DEVICE_CALLS = frozenset({("GET", "/device/v1/status"), ("POST", "/device/v1/directories")})


def require_device_transport(request):
    if request.url.scheme == "https":
        return
    try:
        loopback = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise DeviceTransportError("device routes require HTTPS outside loopback")


class DeviceTransportError(HarnessError):
    code = ErrorCode.UNAUTHENTICATED


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PairIn(_Input):
    project_id: str = Field(min_length=1, max_length=64)
    device_name: str = Field(min_length=1, max_length=MAX_DEVICE_LABEL_LENGTH)

    @field_validator("device_name")
    @classmethod
    def display_name(cls, value):
        return device_label(value)


class RegistrationIn(_Input):
    directory_id: str = Field(pattern=r"^dir_[a-f0-9]{32}$")
    alias: str = Field(min_length=1, max_length=MAX_DEVICE_LABEL_LENGTH)

    @field_validator("alias")
    @classmethod
    def display_name(cls, value):
        return device_label(value)


class ConfirmIn(_Input):
    expected_generation: StrictInt = Field(ge=1, le=2**31 - 1)


def routes(devices):
    router = APIRouter()

    @router.post("/me/devices/pairings", status_code=201)
    async def start(payload: PairIn, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await devices.start_pairing(request.state.actor, payload.project_id, payload.device_name)

    @router.get("/me/devices")
    async def list_devices(request: Request):
        return {"items": await devices.devices(request.state.actor)}

    @router.delete("/me/devices/{device_id}")
    async def revoke_device(device_id: str, request: Request):
        return await devices.revoke_device(request.state.actor, device_id)

    @router.get("/projects/{project_id}/workspaces")
    async def list_bindings(project_id: str, request: Request):
        return {"items": await devices.bindings(request.state.actor, project_id)}

    @router.post("/projects/{project_id}/workspaces/{binding_id}/confirm")
    async def confirm(project_id: str, binding_id: str, payload: ConfirmIn, request: Request):
        return await devices.confirm(request.state.actor, project_id, binding_id, payload.expected_generation)

    @router.delete("/projects/{project_id}/workspaces/{binding_id}")
    async def revoke_binding(project_id: str, binding_id: str, request: Request):
        return await devices.revoke_binding(request.state.actor, project_id, binding_id)

    @router.post(PAIR_CALL[1], status_code=201)
    async def exchange(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await devices.exchange(bearer_token(request.headers.get("authorization")))

    @router.get("/device/v1/status")
    async def device_status(request: Request):
        return {"device": request.state.local_device}

    @router.post("/device/v1/directories", status_code=201)
    async def register(payload: RegistrationIn, request: Request):
        return await devices.register(request.state.local_device, payload.directory_id, payload.alias)

    return router
