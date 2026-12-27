"""Persistent benchmark result tracking."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def benchmark_root() -> Path:
    root = Path(".penzer") / "benchmarks"
    root.mkdir(parents=True, exist_ok=True)
    return root


def save_benchmark(result: dict[str, Any], *,
                   benchmark_id: str | None = None) -> dict[str, Any]:
    record = dict(result)
    record.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    record.setdefault("benchmark_id", benchmark_id or f"benchmark-{record['timestamp']}")
    path = benchmark_root() / f"{record['benchmark_id']}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def list_benchmarks(limit: int = 50) -> list[dict[str, Any]]:
    records = []
    for path in benchmark_root().glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                records.append(value)
        except (OSError, json.JSONDecodeError):
            continue
    records.sort(key=lambda item: str(item.get("timestamp", "")), reverse=True)
    return records[:max(1, limit)]
