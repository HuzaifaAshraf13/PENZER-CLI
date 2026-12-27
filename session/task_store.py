"""Durable objective and task state for Penzer.

This is intentionally a small project-local JSON store, separate from
conversation history and context memory.  It gives orchestration and
recovery one stable source of truth without introducing a database.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import memory_storage


VALID_TASK_STATUSES = {"pending", "running", "paused", "completed", "failed", "blocked", "cancelled"}
VALID_OBJECTIVE_STATUSES = {"pending", "ready", "running", "completed", "failed", "blocked", "cancelled"}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _task_root() -> Path:
    root = Path(memory_storage.STORAGE_DIR) / "tasks"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def workflow_snapshot(workflow: dict[str, Any] | None = None,
                      execution_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create an immutable, content-addressed workflow snapshot."""
    definition = copy.deepcopy(workflow or {})
    configuration = copy.deepcopy(execution_config or {})
    snapshot = {
        "workflow_id": definition.pop("workflow_id", "default"),
        "workflow_version": definition.pop("workflow_version", "1"),
        "definition": definition,
        "execution_config": configuration,
    }
    snapshot["content_hash"] = hashlib.sha256(
        _canonical({"definition": definition, "execution_config": configuration}).encode("utf-8")
    ).hexdigest()
    return snapshot


def create_objective(description: str, *,
                     dependencies: Iterable[str] = (),
                     executor: str = "main",
                     expected_output: str = "",
                     acceptance_criteria: list[str] | None = None,
                     max_retries: int = 2,
                     objective_id: str | None = None) -> dict[str, Any]:
    return {
        "id": objective_id or f"objective-{uuid.uuid4().hex[:12]}",
        "description": str(description),
        "dependencies": list(dict.fromkeys(str(item) for item in dependencies)),
        "status": "pending",
        "executor": str(executor),
        "expected_output": str(expected_output),
        "acceptance_criteria": list(acceptance_criteria or []),
        "retry_count": 0,
        "max_retries": max(0, int(max_retries)),
        "verification_status": "pending",
        "evidence": [],
        "artifacts": [],
        "result": None,
        "error": None,
    }


def create_task(original_request: str, objectives: Iterable[dict[str, Any]],
                *, workflow: dict[str, Any] | None = None,
                execution_config: dict[str, Any] | None = None,
                task_id: str | None = None) -> dict[str, Any]:
    now = _utcnow()
    normalized = [copy.deepcopy(dict(item)) for item in objectives]
    for item in normalized:
        item.setdefault("id", f"objective-{uuid.uuid4().hex[:12]}")
        item.setdefault("dependencies", [])
        item.setdefault("status", "pending")
        item.setdefault("executor", "main")
        item.setdefault("expected_output", "")
        item.setdefault("acceptance_criteria", [])
        item.setdefault("retry_count", 0)
        item.setdefault("max_retries", 2)
        item.setdefault("verification_status", "pending")
        item.setdefault("evidence", [])
        item.setdefault("artifacts", [])
        item.setdefault("result", None)
        item.setdefault("error", None)
    validate_objectives(normalized)
    refresh_ready_objectives(normalized)
    return {
        "task_id": task_id or f"task-{uuid.uuid4().hex[:12]}",
        "original_request": str(original_request),
        "workflow_snapshot": workflow_snapshot(workflow, execution_config),
        "objectives": normalized,
        "status": "pending",
        "message_queue": [],
        "checkpoints": [],
        "created_at": now,
        "updated_at": now,
        "completed_at": None,
    }


def validate_objectives(objectives: Iterable[dict[str, Any]]) -> None:
    items = list(objectives)
    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        objective_id = str(item.get("id", "")).strip()
        if not objective_id:
            raise ValueError("Objective id is required")
        if objective_id in by_id:
            raise ValueError(f"Duplicate objective id: {objective_id}")
        by_id[objective_id] = item

    for item in items:
        status = str(item.get("status", "pending"))
        if status not in VALID_OBJECTIVE_STATUSES:
            raise ValueError(f"Invalid objective status: {status}")
        for dependency in item.get("dependencies", []) or []:
            dependency = str(dependency)
            if dependency not in by_id:
                raise ValueError(
                    f"Objective {item['id']} has unknown dependency: {dependency}"
                )

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(objective_id: str) -> None:
        if objective_id in visiting:
            raise ValueError("Circular objective dependency")
        if objective_id in visited:
            return
        visiting.add(objective_id)
        for dependency in by_id[objective_id].get("dependencies", []) or []:
            visit(str(dependency))
        visiting.remove(objective_id)
        visited.add(objective_id)

    for objective_id in by_id:
        visit(objective_id)


def refresh_ready_objectives(objectives: list[dict[str, Any]]) -> None:
    by_id = {str(item["id"]): item for item in objectives}
    changed = True
    while changed:
        changed = False
        for item in objectives:
            if item.get("status") != "pending":
                continue
            dependencies = [str(value) for value in item.get("dependencies", []) or []]
            if all(by_id[value].get("status") == "completed" for value in dependencies):
                item["status"] = "ready"
                changed = True


def get_ready_objectives(task: dict[str, Any]) -> list[dict[str, Any]]:
    refresh_ready_objectives(task.get("objectives", []))
    return [
        copy.deepcopy(item)
        for item in task.get("objectives", [])
        if item.get("status") == "ready"
    ]


def transition_objective(task: dict[str, Any], objective_id: str,
                         status: str, *, result: Any = None,
                         error: str | None = None,
                         evidence: list[dict[str, Any]] | None = None,
                         artifacts: list[str] | None = None) -> dict[str, Any]:
    if status not in VALID_OBJECTIVE_STATUSES:
        raise ValueError(f"Invalid objective status: {status}")
    objective = next(
        (item for item in task.get("objectives", []) if item.get("id") == objective_id),
        None,
    )
    if objective is None:
        raise KeyError(f"Unknown objective: {objective_id}")
    allowed = {
        "pending": {"ready", "cancelled"},
        "ready": {"running", "cancelled"},
        "running": {"completed", "failed", "blocked", "cancelled"},
        "completed": set(),
        "failed": {"ready", "blocked", "cancelled"},
        "blocked": {"ready", "cancelled"},
        "cancelled": set(),
    }
    if status not in allowed.get(str(objective["status"]), set()):
        raise ValueError(
            f"Cannot transition objective {objective_id} "
            f"from {objective['status']} to {status}"
        )
    objective["status"] = status
    if result is not None:
        objective["result"] = result
    if error:
        objective["error"] = error
    if evidence is not None:
        objective["evidence"].extend(copy.deepcopy(evidence))
        objective["verification_status"] = (
            "passed"
            if evidence and all(bool(item.get("passed", False)) for item in evidence)
            else "failed"
        )
    if artifacts is not None:
        objective["artifacts"].extend(str(item) for item in artifacts)
    if status == "failed":
        objective["retry_count"] = int(objective.get("retry_count", 0)) + 1
    task["updated_at"] = _utcnow()
    refresh_ready_objectives(task["objectives"])
    return copy.deepcopy(objective)


def set_task_status(task: dict[str, Any], status: str) -> dict[str, Any]:
    if status not in VALID_TASK_STATUSES:
        raise ValueError(f"Invalid task status: {status}")
    task["status"] = status
    task["updated_at"] = _utcnow()
    if status in {"completed", "failed", "cancelled"}:
        task["completed_at"] = task["updated_at"]
    return task


def enqueue_message(task: dict[str, Any], message: str) -> dict[str, Any]:
    item = {
        "id": f"message-{uuid.uuid4().hex[:12]}",
        "message": str(message),
        "queued_at": _utcnow(),
        "status": "queued",
    }
    task.setdefault("message_queue", []).append(item)
    task["updated_at"] = _utcnow()
    return copy.deepcopy(item)


def dequeue_message(task: dict[str, Any]) -> dict[str, Any] | None:
    queue = task.setdefault("message_queue", [])
    for item in queue:
        if item.get("status") == "queued":
            item["status"] = "processing"
            task["updated_at"] = _utcnow()
            return copy.deepcopy(item)
    return None


def clear_message_queue(task: dict[str, Any]) -> int:
    queue = task.setdefault("message_queue", [])
    removed = len([item for item in queue if item.get("status") == "queued"])
    task["message_queue"] = [item for item in queue if item.get("status") != "queued"]
    task["updated_at"] = _utcnow()
    return removed


def checkpoint_task(task: dict[str, Any], checkpoint: dict[str, Any] | None = None) -> dict[str, Any]:
    item = copy.deepcopy(checkpoint or {})
    item.setdefault("checkpoint_id", f"checkpoint-{uuid.uuid4().hex[:12]}")
    item.setdefault("created_at", _utcnow())
    item["task_status"] = task.get("status")
    task.setdefault("checkpoints", []).append(item)
    task["updated_at"] = _utcnow()
    return copy.deepcopy(item)


def _atomic_save(path: Path, data: dict[str, Any]) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(path.parent),
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = stream.name
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        directory_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return True
    except Exception:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except Exception:
                pass
        return False


def save_task(task: dict[str, Any]) -> bool:
    task_id = str(task.get("task_id", "")).strip()
    if not task_id:
        return False
    task["updated_at"] = _utcnow()
    validate_objectives(task.get("objectives", []))
    path = _task_root() / f"{task_id}.json"
    with memory_storage._lock():
        return _atomic_save(path, task)


def load_task(task_id: str) -> dict[str, Any] | None:
    path = _task_root() / f"{task_id}.json"
    with memory_storage._lock():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            validate_objectives(data.get("objectives", []))
            return data
        except (OSError, json.JSONDecodeError, ValueError):
            return None


def list_tasks(status: str | None = None) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for path in _task_root().glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (status is None or data.get("status") == status):
                tasks.append(data)
        except (OSError, json.JSONDecodeError):
            continue
    tasks.sort(key=lambda item: str(item.get("updated_at", "")), reverse=True)
    return tasks
