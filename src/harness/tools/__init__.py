"""Tool gateway, permission policy and connectors (spec 2: tools/)."""

from typing import TYPE_CHECKING

from .policy import PolicyToolCatalog, UserGrant, WhitelistPolicy

if TYPE_CHECKING:
    from .gateway import ToolGateway

__all__ = ["PolicyToolCatalog", "ToolGateway", "UserGrant", "WhitelistPolicy"]


def __getattr__(name: str):
    if name == "ToolGateway":
        from .gateway import ToolGateway

        return ToolGateway
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()).union(__all__))
