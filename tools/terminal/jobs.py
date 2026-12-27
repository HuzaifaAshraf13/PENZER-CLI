"""Background terminal process lifecycle and job queries."""

import os
import subprocess
import sys
import threading
import time
import uuid
import json
from pathlib import Path

from tools.sandbox import build_sandbox_command
from tools.standards import error, success


_JOB_ROOT = Path(__file__).resolve().parent.parent / "logs" / "jobs"
_JOB_ROOT.mkdir(parents=True, exist_ok=True)
_JOB_REGISTRY: dict[str, dict] = {}
_JOB_LOCK = threading.RLock()


def _metadata_path(job_id: str) -> Path:
    return _JOB_ROOT / f"{job_id}.json"


def _save_metadata(record: dict) -> None:
    try:
        payload = {key: value for key, value in record.items() if key != "proc"}
        _metadata_path(str(record["job_id"])).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def _load_metadata(job_id: str) -> dict | None:
    try:
        path = _metadata_path(job_id)
        if not path.exists():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _read_job_tail(log_path: Path, max_chars: int = 4000) -> str:
    try:
        if not log_path.exists():
            return ""
        content = log_path.read_text(encoding="utf-8", errors="replace")
        return content[-max_chars:] if len(content) > max_chars else content
    except Exception:
        return ""


def _refresh_status(record: dict) -> str:
    if record.get("killed"):
        return "killed"
    proc = record.get("proc")
    if proc is None:
        return record.get("status", "finished")
    returncode = proc.poll()
    if returncode is None:
        status = "running"
    else:
        status = "success" if returncode == 0 else "failed"
        record["returncode"] = returncode
    record["status"] = status
    return status


def start_job(payload: str, effective_workdir: str, mode: str, workflow: str, session_id: str | None) -> dict:
    job_id = uuid.uuid4().hex[:12]
    log_path = _JOB_ROOT / f"{job_id}.log"
    try:
        with log_path.open("w", encoding="utf-8") as output:
            command = ["bash", "-c", payload]
            if mode == "python":
                command = [sys.executable, "-c", payload]
            proc = subprocess.Popen(
                build_sandbox_command(command, effective_workdir),
                cwd=effective_workdir,
                stdout=output,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        record = {
            "job_id": job_id,
            "workflow": workflow,
            "session_id": session_id,
            "cwd": effective_workdir,
            "mode": mode,
            "command": payload[:400],
            "pid": proc.pid,
            "status": "running",
            "started_at": time.time(),
            "log_path": str(log_path),
            "proc": proc,
        }
        with _JOB_LOCK:
            _JOB_REGISTRY[job_id] = record
        _save_metadata(record)
        def _persist_completion() -> None:
            try:
                returncode = proc.wait()
                with _JOB_LOCK:
                    record["returncode"] = returncode
                    record["status"] = "success" if returncode == 0 else "failed"
                    record["killed"] = record.get("killed", False)
                _save_metadata(record)
            except Exception:
                return
        watcher = threading.Thread(
            target=_persist_completion,
            name=f"penzer-job-{job_id}",
            daemon=True,
        )
        watcher.start()
        return success(data={
            "job_id": job_id,
            "pid": proc.pid,
            "status": "running",
            "workflow": workflow,
            "cwd": effective_workdir,
            "session_id": session_id,
            "log_path": str(log_path),
        })
    except Exception as exc:
        return error(f"Could not start background job: {exc}")


def check_job(job_id: str) -> dict:
    if not job_id:
        return error("Provide a job_id")

    with _JOB_LOCK:
        record = _JOB_REGISTRY.get(job_id)
    if record is None:
        log_path = _JOB_ROOT / f"{job_id}.log"
        if log_path.exists():
            metadata = _load_metadata(job_id) or {}
            return success(data={
                "job_id": job_id,
                "status": metadata.get("status", "finished"),
                "workflow": metadata.get("workflow", "unknown"),
                "log_path": str(log_path),
                "output_tail": _read_job_tail(log_path),
                "returncode": metadata.get("returncode"),
                "session_id": metadata.get("session_id"),
                "cwd": metadata.get("cwd"),
                "command": metadata.get("command"),
            })
        return error(f"Unknown job_id: {job_id}")

    status = _refresh_status(record)
    _save_metadata(record)
    log_path = Path(record.get("log_path", _JOB_ROOT / f"{job_id}.log"))
    return success(data={
        "job_id": job_id,
        "status": status,
        "workflow": record.get("workflow", "general"),
        "session_id": record.get("session_id"),
        "pid": record.get("pid"),
        "cwd": record.get("cwd"),
        "command": record.get("command"),
        "returncode": record.get("returncode"),
        "output_tail": _read_job_tail(log_path),
    })


def list_jobs(status: str | None = None, session_id: str | None = None) -> dict:
    """List known background jobs, optionally filtered by status or session."""
    status_filter = status.lower().strip() if status else None
    with _JOB_LOCK:
        records = list(_JOB_REGISTRY.values())

    jobs = []
    known_ids = set()
    for record in records:
        job_status = _refresh_status(record)
        job_id = record["job_id"]
        known_ids.add(job_id)
        if status_filter and job_status != status_filter:
            continue
        if session_id is not None and record.get("session_id") != session_id:
            continue
        jobs.append({
            "job_id": job_id,
            "status": job_status,
            "workflow": record.get("workflow", "general"),
            "session_id": record.get("session_id"),
            "pid": record.get("pid"),
            "cwd": record.get("cwd"),
            "command": record.get("command"),
            "returncode": record.get("returncode"),
            "started_at": record.get("started_at"),
        })

    for log_path in _JOB_ROOT.glob("*.log"):
        job_id = log_path.stem
        if job_id in known_ids or (status_filter and status_filter != "finished"):
            continue
        metadata = _load_metadata(job_id) or {}
        disk_status = metadata.get("status", "finished")
        if status_filter and disk_status != status_filter:
            continue
        jobs.append({
            "job_id": job_id,
            "status": metadata.get("status", "finished"),
            "workflow": metadata.get("workflow", "unknown"),
            "session_id": metadata.get("session_id"),
            "log_path": str(log_path),
            "started_at": metadata.get("started_at", log_path.stat().st_mtime),
            "returncode": metadata.get("returncode"),
        })

    jobs.sort(key=lambda job: job.get("started_at") or 0, reverse=True)
    if session_id is not None:
        jobs = [job for job in jobs if job.get("session_id") == session_id]
    return success(data={"jobs": jobs, "count": len(jobs)})


def kill_job(job_id: str) -> dict:
    if not job_id:
        return error("Provide a job_id")

    with _JOB_LOCK:
        record = _JOB_REGISTRY.get(job_id)
    if record is None:
        return error(f"Unknown job_id: {job_id}")

    proc = record.get("proc")
    if proc is None:
        return success(data={"job_id": job_id, "killed": False, "status": "not_running"})

    try:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except Exception:
                proc.terminate()
        record["status"] = "killed"
        record["killed"] = True
        _save_metadata(record)
        return success(data={
            "job_id": job_id,
            "killed": True,
            "status": "killed",
            "pid": proc.pid,
            "workflow": record.get("workflow", "general"),
        })
    except Exception as exc:
        return error(f"Could not kill job {job_id}: {exc}")