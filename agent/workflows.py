"""Reusable workflow definitions and execution helpers."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from agent.orchestration import normalize_objectives
from session.task_store import create_task, save_task


BUILTIN_WORKFLOWS: dict[str, dict[str, Any]] = {
    "research": {
        "workflow_id": "research",
        "workflow_version": "1",
        "description": "Research, source, synthesize and report",
        "objectives": [
            {"id": "research-plan", "description": "Define the research questions", "executor": "planning"},
            {"id": "research-source", "description": "Gather and verify primary sources", "dependencies": ["research-plan"], "executor": "research"},
            {"id": "research-report", "description": "Synthesize findings with citations", "dependencies": ["research-source"], "executor": "documentation"},
        ],
    },
    "code-change": {
        "workflow_id": "code-change",
        "workflow_version": "1",
        "description": "Inspect, implement, test and report a code change",
        "objectives": [
            {"id": "inspect", "description": "Inspect the relevant code and constraints", "executor": "analysis"},
            {"id": "implement", "description": "Implement the smallest complete change", "dependencies": ["inspect"], "executor": "coding"},
            {"id": "test", "description": "Run focused tests and inspect the diff", "dependencies": ["implement"], "executor": "testing"},
            {"id": "document", "description": "Update directly related documentation", "dependencies": ["test"], "executor": "documentation"},
        ],
    },
    "debug": {
        "workflow_id": "debug",
        "workflow_version": "1",
        "description": "Reproduce, diagnose, fix and verify a failure",
        "objectives": [
            {"id": "reproduce", "description": "Reproduce the failure and capture evidence", "executor": "testing"},
            {"id": "diagnose", "description": "Identify the root cause", "dependencies": ["reproduce"], "executor": "analysis"},
            {"id": "fix", "description": "Apply the smallest likely fix", "dependencies": ["diagnose"], "executor": "coding"},
            {"id": "verify", "description": "Verify the fix with focused tests", "dependencies": ["fix"], "executor": "testing"},
        ],
    },
}


def workflow_root() -> Path:
    root = Path(".penzer") / "workflows"
    root.mkdir(parents=True, exist_ok=True)
    return root


def list_workflows() -> list[dict[str, Any]]:
    workflows = {key: copy.deepcopy(value) for key, value in BUILTIN_WORKFLOWS.items()}
    for path in workflow_root().glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and value.get("workflow_id"):
                workflows[str(value["workflow_id"])] = value
        except (OSError, json.JSONDecodeError):
            continue
    return list(workflows.values())


def get_workflow(workflow_id: str) -> dict[str, Any] | None:
    for workflow in list_workflows():
        if workflow.get("workflow_id") == workflow_id:
            return copy.deepcopy(workflow)
    return None


def save_workflow(workflow: dict[str, Any]) -> dict[str, Any]:
    workflow_id = str(workflow.get("workflow_id") or "").strip()
    if not workflow_id:
        raise ValueError("workflow_id is required")
    workflow["workflow_version"] = str(workflow.get("workflow_version") or "1")
    normalize_objectives(workflow.get("objectives", []) or [])
    path = workflow_root() / f"{workflow_id}.json"
    path.write_text(json.dumps(workflow, ensure_ascii=False, indent=2), encoding="utf-8")
    return copy.deepcopy(workflow)


def execute_workflow(goal: str, workflow_id: str,
                     execution_config: dict[str, Any] | None = None) -> dict[str, Any]:
    workflow = get_workflow(workflow_id)
    if workflow is None:
        raise KeyError(f"Unknown workflow: {workflow_id}")
    objectives = normalize_objectives(workflow.get("objectives", []) or [])
    task = create_task(
        goal,
        objectives,
        workflow=workflow,
        execution_config=execution_config,
    )
    save_task(task)
    return task
