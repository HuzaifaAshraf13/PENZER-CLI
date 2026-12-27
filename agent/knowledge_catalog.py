"""Knowledge catalog metadata, provenance and retrieval auditing."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def catalog_root() -> Path:
    root = Path(".penzer") / "knowledge"
    root.mkdir(parents=True, exist_ok=True)
    return root


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def register_source(source_id: str, content: str, *,
                    kind: str = "document",
                    provenance: dict[str, Any] | None = None,
                    role_visibility: list[str] | None = None) -> dict[str, Any]:
    source_id = str(source_id).strip()
    if not source_id:
        raise ValueError("source_id is required")
    record = {
        "source_id": source_id,
        "kind": kind,
        "content_hash": content_hash(content),
        "provenance": dict(provenance or {}),
        "role_visibility": list(role_visibility or ["main"]),
        "registered_at": datetime.now(timezone.utc).isoformat(),
        "version": 1,
        "retrieval_count": 0,
    }
    path = catalog_root() / f"{source_id}.json"
    if path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            record["version"] = int(previous.get("version", 1)) + 1
            record["retrieval_count"] = int(previous.get("retrieval_count", 0))
        except (OSError, json.JSONDecodeError):
            pass
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def list_sources() -> list[dict[str, Any]]:
    records = []
    for path in catalog_root().glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                records.append(value)
        except (OSError, json.JSONDecodeError):
            continue
    return sorted(records, key=lambda item: item.get("source_id", ""))


def audit_retrieval(source_id: str, *,
                    query: str,
                    role: str = "main",
                    selected: bool = True) -> dict[str, Any]:
    path = catalog_root() / f"{source_id}.json"
    record = None
    if path.exists():
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            record = None
    event = {
        "source_id": source_id,
        "query_hash": content_hash(query),
        "role": role,
        "selected": selected,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    audit_path = catalog_root() / "retrieval-audit.jsonl"
    with audit_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, sort_keys=True) + "\n")
    if record is not None:
        record["retrieval_count"] = int(record.get("retrieval_count", 0)) + 1
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return event


def retrieval_audit(limit: int = 100) -> list[dict[str, Any]]:
    path = catalog_root() / "retrieval-audit.jsonl"
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                records.append(value)
        except json.JSONDecodeError:
            continue
    return records[-max(1, limit):]
