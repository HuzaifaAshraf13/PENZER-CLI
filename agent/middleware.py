"""Ordered execution middleware for Penzer.

Middleware complements the context engine: it controls execution lifecycle,
while context compilation remains responsible for context selection.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass
class MiddlewareContext:
    agent: Any
    goal: str
    phase: str = "before"
    metadata: dict[str, Any] = field(default_factory=dict)


MiddlewareHook = Callable[[MiddlewareContext], Awaitable[None] | None]


class MiddlewarePipeline:
    def __init__(self) -> None:
        self._hooks: list[tuple[int, str, MiddlewareHook]] = []

    def add(self, name: str, hook: MiddlewareHook, order: int = 100) -> None:
        if any(existing_name == name for _, existing_name, _ in self._hooks):
            raise ValueError(f"Duplicate middleware: {name}")
        self._hooks.append((order, name, hook))
        self._hooks.sort(key=lambda item: (item[0], item[1]))

    def remove(self, name: str) -> bool:
        before = len(self._hooks)
        self._hooks = [item for item in self._hooks if item[1] != name]
        return len(self._hooks) != before

    async def run(self, agent: Any, goal: str, phase: str = "before",
                  metadata: dict[str, Any] | None = None) -> MiddlewareContext:
        context = MiddlewareContext(agent=agent, goal=goal, phase=phase, metadata=dict(metadata or {}))
        for _order, _name, hook in list(self._hooks):
            result = hook(context)
            if hasattr(result, "__await__"):
                await result
        return context

    def names(self) -> list[str]:
        return [name for _order, name, _hook in self._hooks]


def build_default_pipeline() -> MiddlewarePipeline:
    pipeline = MiddlewarePipeline()

    async def input_normalization(context: MiddlewareContext) -> None:
        context.goal = " ".join(str(context.goal or "").split())
        context.metadata["normalized"] = True

    async def trust_boundary(context: MiddlewareContext) -> None:
        context.metadata["untrusted_content"] = True

    async def budget(context: MiddlewareContext) -> None:
        context.metadata["max_iterations"] = getattr(context.agent, "_max_iter", 10)

    async def logging(context: MiddlewareContext) -> None:
        context.metadata["run_id"] = getattr(context.agent, "_run_id", "")

    async def checkpoint(context: MiddlewareContext) -> None:
        if context.phase == "before":
            context.metadata["checkpoint"] = "before_run"
        elif context.phase == "after":
            context.metadata["checkpoint"] = "after_run"

    pipeline.add("input-normalization", input_normalization, 10)
    pipeline.add("trust-boundary", trust_boundary, 20)
    pipeline.add("budget", budget, 30)
    pipeline.add("logging", logging, 40)
    pipeline.add("checkpoint", checkpoint, 90)
    return pipeline
