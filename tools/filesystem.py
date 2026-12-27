"""Workspace-scoped filesystem abstraction used without shell commands."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from tools.file_editor.tool import file_editor_direct


def workspace_root() -> Path:
    return Path.cwd().resolve()


def validate_path(path: str | Path, *, workspace: Path | None = None) -> Path:
    root = (workspace or workspace_root()).resolve(strict=False)
    target = Path(path)
    if not target.is_absolute():
        target = root / target
    resolved = target.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError:
        raise PermissionError(f"Path is outside the workspace: {resolved}")
    return resolved


def read(path: str | Path, line_start: int | None = None,
         line_end: int | None = None) -> dict:
    return file_editor_direct(
        action="read",
        filepath=str(validate_path(path)),
        line_start=line_start,
        line_end=line_end,
    )


def write(path: str | Path, content: str) -> dict:
    return file_editor_direct(action="write", filepath=str(validate_path(path)), content=content)


def append(path: str | Path, content: str) -> dict:
    return file_editor_direct(action="append", filepath=str(validate_path(path)), content=content)


def replace(path: str | Path, find: str, replacement: str) -> dict:
    return file_editor_direct(
        action="replace",
        filepath=str(validate_path(path)),
        find=find,
        replace=replacement,
    )


def create(path: str | Path) -> dict:
    return file_editor_direct(action="create", filepath=str(validate_path(path)))


def delete(path: str | Path) -> dict:
    return file_editor_direct(action="delete", filepath=str(validate_path(path)))


def list_directory(path: str | Path = ".") -> dict:
    return file_editor_direct(action="list", filepath=str(validate_path(path)))


def glob(pattern: str, *, root: str | Path = ".") -> list[str]:
    base = validate_path(root)
    return [
        str(path.relative_to(workspace_root()))
        for path in sorted(base.glob(pattern))
    ]
