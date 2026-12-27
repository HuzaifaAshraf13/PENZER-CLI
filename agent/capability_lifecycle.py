"""Lazy lifecycle management for optional Penzer capabilities."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable


@dataclass
class Capability:
    name: str
    status: str = "stopped"
    start: Callable[[], Awaitable[None] | None] | None = None
    stop: Callable[[], Awaitable[None] | None] | None = None


class CapabilityLifecycle:
    def __init__(self) -> None:
        self._capabilities: dict[str, Capability] = {}
        self._lock = asyncio.Lock()

    def register(self, name: str,
                 start: Callable[[], Awaitable[None] | None] | None = None,
                 stop: Callable[[], Awaitable[None] | None] | None = None) -> None:
        self._capabilities[name] = Capability(name=name, start=start, stop=stop)

    async def start(self, name: str) -> dict:
        async with self._lock:
            capability = self._capabilities.get(name)
            if capability is None:
                raise KeyError(f"Unknown capability: {name}")
            if capability.status == "running":
                return {"name": name, "status": "running"}
            if capability.start is not None:
                result = capability.start()
                if hasattr(result, "__await__"):
                    await result
            capability.status = "running"
            return {"name": name, "status": "running"}

    async def stop(self, name: str) -> dict:
        async with self._lock:
            capability = self._capabilities.get(name)
            if capability is None:
                raise KeyError(f"Unknown capability: {name}")
            if capability.status == "stopped":
                return {"name": name, "status": "stopped"}
            if capability.stop is not None:
                result = capability.stop()
                if hasattr(result, "__await__"):
                    await result
            capability.status = "stopped"
            return {"name": name, "status": "stopped"}

    def status(self) -> list[dict]:
        return [
            {"name": item.name, "status": item.status}
            for item in sorted(self._capabilities.values(), key=lambda value: value.name)
        ]
