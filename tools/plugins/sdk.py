"""Plugin SDK scaffolding and manifest validation."""

from __future__ import annotations

import ast
import json
from pathlib import Path


def _plugin_root() -> Path:
    root = Path(__file__).resolve().parent
    root.mkdir(parents=True, exist_ok=True)
    return root


def validate_manifest(manifest: dict) -> None:
    required = {"name", "version", "description", "entrypoint"}
    missing = required - set(manifest)
    if missing:
        raise ValueError(f"Plugin manifest missing fields: {', '.join(sorted(missing))}")
    if not str(manifest["name"]).replace("-", "_").replace("_", "").isalnum():
        raise ValueError("Plugin name must contain only letters, numbers, hyphens or underscores")


def scaffold_plugin(name: str, description: str = "") -> dict:
    module_name = name.strip().replace("-", "_")
    if not module_name.isidentifier():
        raise ValueError("Plugin name must be a valid Python identifier")
    root = _plugin_root()
    module_path = root / f"{module_name}.py"
    manifest_path = root / f"{module_name}.manifest.json"
    if module_path.exists() or manifest_path.exists():
        raise FileExistsError(f"Plugin already exists: {name}")
    module_path.write_text(
        '"""Penzer plugin module."""\n\n'
        'def run(value: str = "") -> str:\n'
        '    """Return a deterministic plugin result."""\n'
        '    return str(value)\n',
        encoding="utf-8",
    )
    manifest = {
        "name": module_name,
        "version": "1.0.0",
        "description": description or f"{module_name} Penzer plugin",
        "entrypoint": "run",
        "permissions": ["workspace-read"],
    }
    validate_manifest(manifest)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    ast.parse(module_path.read_text(encoding="utf-8"))
    return {"name": module_name, "module": str(module_path), "manifest": str(manifest_path)}
