"""Independent verification helpers for objective completion."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def verify_file(path: str | Path, *, exists: bool = True,
                contains: str | None = None) -> dict[str, Any]:
    target = Path(path)
    evidence: dict[str, Any] = {
        "kind": "file",
        "path": str(target),
        "exists": target.exists(),
    }
    passed = target.exists() == exists
    if passed and target.exists() and contains is not None:
        try:
            text = target.read_text(encoding="utf-8")
            evidence["contains"] = contains
            evidence["contains_found"] = contains in text
            passed = passed and evidence["contains_found"]
        except OSError as exc:
            evidence["error"] = str(exc)
            passed = False
    evidence["passed"] = passed
    return evidence


def verify_terminal(exit_code: int | None = None,
                    output_contains: str | None = None,
                    output: str = "") -> dict[str, Any]:
    passed = exit_code == 0 if exit_code is not None else True
    evidence: dict[str, Any] = {
        "kind": "terminal",
        "exit_code": exit_code,
        "passed": passed,
    }
    if output_contains is not None:
        evidence["output_contains"] = output_contains
        evidence["output_contains_found"] = output_contains in output
        passed = passed and evidence["output_contains_found"]
        evidence["passed"] = passed
    return evidence


def verify_objective(objective: dict[str, Any],
                     evidence: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    items = list(evidence or [])
    if not items:
        return {
            "status": "pending",
            "summary": "No verification evidence supplied",
            "evidence": [],
        }
    passed = all(bool(item.get("passed", False)) for item in items)
    return {
        "status": "passed" if passed else "failed",
        "summary": "All verification checks passed" if passed else "One or more verification checks failed",
        "evidence": items,
    }
