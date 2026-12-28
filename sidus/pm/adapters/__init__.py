"""Platforms that workers run on. Each module in this folder defines one Adapter as `ADAPTER`; adding a platform
means adding a module here, and nothing else.

Standard library only at import time: agents' MCP servers load this through db.py."""
from __future__ import annotations

import importlib
import pkgutil

from .base import Adapter, Job, Launch, PMChat, Started, tab_platform, tab_status

_all: dict[str, Adapter] = {}


def adapters() -> dict[str, Adapter]:
    if not _all:
        found = [importlib.import_module(f"{__name__}.{m.name}") for m in pkgutil.iter_modules(__path__)]
        for a in sorted((m.ADAPTER for m in found if hasattr(m, "ADAPTER")), key=lambda a: (a.stub, a.sort, a.id)):
            _all[a.id] = a
    return _all


def get(adapter_id: str) -> Adapter:
    try:
        return adapters()[adapter_id]
    except KeyError:
        raise ValueError(f"Platform must be one of {', '.join(adapters())}.")


def for_cli(cli: str | None) -> Adapter | None:
    """The adapter that knows how to run and watch a CLI: the one named after it."""
    return adapters().get(cli or "")


__all__ = ["Adapter", "Job", "Launch", "PMChat", "Started", "adapters", "for_cli", "get", "tab_platform", "tab_status"]
