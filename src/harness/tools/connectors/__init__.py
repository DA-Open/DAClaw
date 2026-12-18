"""Connectors: the only code that touches files or outside services."""

from typing import TYPE_CHECKING

from .data import DATA_CONNECT, DATA_LIST, DATA_QUERY, DataConnector, data_connectors
from .files import ARTIFACTS_READ, ARTIFACTS_WRITE, FILES_READ, p0_connectors

if TYPE_CHECKING:
    from .feishu import FeishuSendConnector
    from .memory import MemoryReadConnector, MemorySearchConnector

__all__ = [
    "ARTIFACTS_READ",
    "ARTIFACTS_WRITE",
    "DATA_CONNECT",
    "DATA_LIST",
    "DATA_QUERY",
    "DataConnector",
    "FILES_READ",
    "FeishuSendConnector",
    "MemoryReadConnector",
    "MemorySearchConnector",
    "data_connectors",
    "p0_connectors",
]


def __getattr__(name: str):
    if name == "FeishuSendConnector":
        from .feishu import FeishuSendConnector

        return FeishuSendConnector
    if name in {"MemoryReadConnector", "MemorySearchConnector"}:
        from . import memory

        return getattr(memory, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()).union(__all__))
