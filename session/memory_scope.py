"""Scope identity and visibility rules shared by memory subsystems."""
import getpass
import hashlib
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Iterator


_ACTIVE_SCOPE: ContextVar[dict | None] = ContextVar("penzer_memory_scope", default=None)
SCOPE_LEVELS = ("global", "user", "project", "task", "session")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]


def make_scope(task: str = "", session_id: str = "") -> dict:
    """Create stable user/project identity and per-task/session identifiers."""
    project_path = str(Path.cwd().resolve())
    username = os.environ.get("USER") or getpass.getuser()
    normalized_task = re.sub(r"\s+", " ", task.strip().lower())
    return {
        "level": "project",
        "user_id": _digest(username),
        "project_id": _digest(project_path),
        "project_label": Path(project_path).name or project_path,
        "task_id": _digest(normalized_task) if normalized_task else "",
        "session_id": str(session_id or ""),
    }


def current_scope() -> dict:
    scope = _ACTIVE_SCOPE.get()
    return dict(scope) if scope is not None else make_scope()


def scope_for(level: str | None = None) -> dict:
    scope = current_scope()
    if level is not None:
        if level not in SCOPE_LEVELS:
            raise ValueError(f"Unknown memory scope '{level}'")
        scope["level"] = level
    return scope


def scope_identity(scope: dict) -> dict:
    level = scope.get("level", "project")
    fields = {
        "global": (),
        "user": ("user_id",),
        "project": ("project_id",),
        "task": ("project_id", "task_id"),
        "session": ("project_id", "task_id", "session_id"),
    }.get(level, ())
    return {"level": level, **{field: scope.get(field, "") for field in fields}}


def same_scope(left: dict | None, right: dict | None) -> bool:
    return bool(left and right and scope_identity(left) == scope_identity(right))


def set_memory_scope(scope: dict) -> Token:
    if scope.get("level", "project") not in SCOPE_LEVELS:
        raise ValueError(f"Unknown memory scope '{scope.get('level')}'")
    return _ACTIVE_SCOPE.set(dict(scope))


def reset_memory_scope(token: Token) -> None:
    _ACTIVE_SCOPE.reset(token)


@contextmanager
def memory_scope(level: str) -> Iterator[None]:
    token = set_memory_scope(scope_for(level))
    try:
        yield
    finally:
        reset_memory_scope(token)


def scope_visible(record_scope: dict | None) -> bool:
    """Return whether a record belongs in the active task's context."""
    active = current_scope()
    if not record_scope:
        # Older JSON records are local to the .penzer directory they came
        # from, so they cannot cross project boundaries.
        return True

    level = record_scope.get("level", "project")
    if level == "global":
        return True
    if level == "user":
        return record_scope.get("user_id") == active.get("user_id")
    if record_scope.get("project_id") != active.get("project_id"):
        return False
    if level == "project":
        return True
    if level == "task":
        return bool(active.get("task_id")) and record_scope.get("task_id") == active.get("task_id")
    if level == "session":
        return bool(active.get("session_id")) and record_scope.get("session_id") == active.get("session_id")
    return False
