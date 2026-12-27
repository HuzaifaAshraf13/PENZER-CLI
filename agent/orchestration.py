"""Objective orchestration helpers for Penzer."""

from __future__ import annotations

from typing import Any, Iterable

from session.task_store import (
    create_objective,
    create_task,
    get_ready_objectives,
    refresh_ready_objectives,
    transition_objective,
    validate_objectives,
)


DEFAULT_OBJECTIVE_TITLES = (
    ("understand", "Understand the request and collect relevant context"),
    ("execute", "Perform the smallest bounded implementation or investigation"),
    ("verify", "Verify the result with tests, evidence, or source checks"),
    ("report", "Report the outcome and remaining uncertainty"),
)


def create_default_plan(goal: str, *, task_id: str | None = None) -> dict[str, Any]:
    objectives = []
    previous: str | None = None
    for index, (_name, description) in enumerate(DEFAULT_OBJECTIVE_TITLES):
        dependencies = [previous] if previous else []
        objective_id = f"objective-{index + 1}"
        objectives.append(create_objective(
            description,
            dependencies=dependencies,
            executor="main" if index != 2 else "testing",
            acceptance_criteria=["Required evidence is persisted", "No known acceptance criterion remains unmet"],
            objective_id=objective_id,
        ))
        previous = objective_id
    task = create_task(goal, objectives, task_id=task_id)
    return task


def normalize_objectives(raw_objectives: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = []
    for index, item in enumerate(raw_objectives):
        normalized.append(create_objective(
            str(item.get("description") or item.get("title") or f"Objective {index + 1}"),
            dependencies=item.get("dependencies", []) or [],
            executor=str(item.get("executor") or "main"),
            expected_output=str(item.get("expected_output") or ""),
            acceptance_criteria=list(item.get("acceptance_criteria", []) or []),
            max_retries=int(item.get("max_retries", 2)),
            objective_id=str(item.get("id") or f"objective-{index + 1}"),
        ))
    validate_objectives(normalized)
    refresh_ready_objectives(normalized)
    return normalized
