"""Session export, attachment and log browsing utilities."""

from __future__ import annotations

import json
import shutil
import uuid
import html
from datetime import datetime, timezone
from pathlib import Path

from session.events import load_events
from session.memory import load_history, load_checkpoints, LAST_RUN_PATH
from session.task_store import list_tasks


def _root() -> Path:
    root = Path(".penzer")
    root.mkdir(parents=True, exist_ok=True)
    return root


def attach_file(source: str | Path) -> dict:
    source_path = Path(source).expanduser().resolve()
    if not source_path.exists() or not source_path.is_file():
        raise FileNotFoundError(str(source_path))
    attachment_root = _root() / "attachments"
    attachment_root.mkdir(parents=True, exist_ok=True)
    suffix = source_path.suffix
    stem = source_path.stem
    target = attachment_root / f"{stem}-{uuid.uuid4().hex[:10]}{suffix}"
    if source_path.resolve() != target.resolve():
        shutil.copy2(source_path, target)
    record = {
        "name": source_path.name,
        "path": str(target),
        "size": target.stat().st_size,
    }
    metadata_path = attachment_root / "attachments.json"
    records = []
    if metadata_path.exists():
        try:
            value = json.loads(metadata_path.read_text(encoding="utf-8"))
            if isinstance(value, list):
                records = value
        except (OSError, json.JSONDecodeError):
            records = []
    records.append(record)
    metadata_path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def list_attachments() -> list[dict]:
    root = _root() / "attachments"
    if not root.exists():
        return []
    metadata_path = root / "attachments.json"
    if metadata_path.exists():
        try:
            value = json.loads(metadata_path.read_text(encoding="utf-8"))
            if isinstance(value, list):
                return [
                    item for item in value
                    if isinstance(item, dict) and Path(str(item.get("path", ""))).exists()
                ]
        except (OSError, json.JSONDecodeError):
            pass
    return [
        {"name": path.name, "path": str(path), "size": path.stat().st_size}
        for path in sorted(root.iterdir())
        if path.is_file() and path.name != "attachments.json"
    ]


def browse_logs(run_id: str | None = None, limit: int = 100) -> list[dict]:
    events = load_events(run_id)
    return events[-max(1, limit):]


def export_session(destination: str | Path,
                   *, run_id: str | None = None,
                   format: str = "json") -> dict:
    destination_path = Path(destination).expanduser()
    data = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "history": load_history(),
        "checkpoints": load_checkpoints(),
        "tasks": list_tasks(),
        "events": browse_logs(run_id),
        "attachments": list_attachments(),
    }
    snapshot = LAST_RUN_PATH
    if snapshot.exists():
        try:
            data["last_run"] = json.loads(snapshot.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data["last_run"] = {
                "snapshot_error": "corrupt JSON snapshot",
                "snapshot_path": str(snapshot),
            }
        except OSError as exc:
            data["last_run"] = {
                "snapshot_error": f"snapshot unreadable: {exc}",
                "snapshot_path": str(snapshot),
            }

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    if format.lower() == "markdown":
        lines = [
            "# Penzer Session Export",
            f"- Exported: {data['exported_at']}",
            f"- Run: {run_id or 'all'}",
            "",
            "## Conversation",
        ]
        for message in data["history"]:
            if isinstance(message, dict):
                lines.append(
                    f"- **{html.escape(str(message.get('role', 'message')))}**: "
                    f"{html.escape(str(message.get('content', '')))}"
                )
        lines.append("")
        lines.append("## Tasks")
        for task in data["tasks"]:
            lines.append(
                f"- `{html.escape(str(task.get('task_id')))}` "
                f"[{html.escape(str(task.get('status')))}] "
                f"{html.escape(str(task.get('original_request')))}"
            )
        lines.append("")
        lines.append("## Task Records")
        lines.append("<pre>")
        lines.append(html.escape(json.dumps(data["tasks"], ensure_ascii=False, indent=2)))
        lines.append("</pre>")
        lines.append("")
        lines.append("## Checkpoints")
        for checkpoint in data["checkpoints"]:
            if isinstance(checkpoint, dict):
                lines.append(
                    f"- `{html.escape(str(checkpoint.get('run_id', 'unknown')))}` "
                    f"{html.escape(str(checkpoint.get('status', 'unknown')))}: "
                    f"{html.escape(str(checkpoint.get('goal', '')))}"
                )
        lines.append("")
        lines.append("## Execution Events")
        for event in data["events"]:
            if isinstance(event, dict):
                lines.append(
                    f"- `{html.escape(str(event.get('timestamp', '')))}` "
                    f"{html.escape(str(event.get('event_type', 'event')))} "
                    f"({html.escape(str(event.get('run_id', '')))})"
                )
        lines.append("")
        lines.append("## Event Records")
        lines.append("<pre>")
        lines.append(html.escape(json.dumps(data["events"], ensure_ascii=False, indent=2)))
        lines.append("</pre>")
        lines.append("")
        lines.append("## Last Run Snapshot")
        lines.append("<pre>")
        lines.append(html.escape(json.dumps(data.get("last_run"), ensure_ascii=False, indent=2)))
        lines.append("</pre>")
        lines.append("")
        lines.append("## Attachments")
        for attachment in data["attachments"]:
            lines.append(
                f"- {html.escape(str(attachment['name']))} "
                f"({html.escape(str(attachment['path']))})"
            )
        destination_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        destination_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return {
        "path": str(destination_path.resolve()),
        "format": format.lower(),
        "events": len(data["events"]),
        "attachments": len(data["attachments"]),
    }
