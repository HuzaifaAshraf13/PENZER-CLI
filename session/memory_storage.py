"""
session/memory_storage.py
Low-level JSON storage: project-local sections, shared global/user sections,
process-local caching, and in-process + cross-process locking.

Nothing in here knows about episodic/semantic/graph *semantics* — it
only knows how to durably read and write a dict of named sections.
Everything above this layer (memory_core.py, memory_graph.py,
memory.py) goes through `_load()` / `_save()` / `_lock()`.

CACHING: every public function used to do a full read of all 11 JSON
section files on every call, even a single `kv_get`. `_load()` now
keeps a process-local cache keyed on the newest mtime across all
storage files. Repeated calls with no intervening write skip the file
reads entirely; a write from *this* process or any other (mtime
changes) invalidates it automatically. `_load()` always hands out a
deep copy of the cached dict, not the cached object itself — so a
caller mutating what it got back can never silently corrupt the cache
without going through `_save()`, regardless of the caller's control
flow. This trades a small amount of CPU (deep-copying an in-memory
dict, typically a few hundred entries at most) for skipping disk reads
entirely on cache hits.

LOCKING: `_lock()` is a combined in-process (threading.RLock) +
cross-process (fcntl.flock) reentrant lock. Every read/modify/write
cycle anywhere in the memory system goes through this, not a raw lock
directly. It tracks nesting depth so a function that calls _load()
and/or _save() from within its own `with _lock():` scope doesn't
self-deadlock on a fresh flock() call.

MULTI-FILE SAVES: `_save()` stages each JSON replacement and its rollback
copy before writing a durable journal. Reported failures attempt rollback;
an unfinished rollback or interrupted prepared transaction is retried on load.
"""
import json
import logging
import threading
import copy
import os
import tempfile
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from json import JSONEncoder

MEMORY_DIR = Path(".penzer") / "memory"
MEMORY_DIR.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger(__name__)

STORAGE_DIR  = Path(".penzer")
STORAGE_FILE = STORAGE_DIR / "session.json"
STORAGE_DIR.mkdir(exist_ok=True)

MEMORY_FILES = {
    "episodic":      MEMORY_DIR / "episodic.json",
    "semantic":      MEMORY_DIR / "semantic.json",
    "insights":      MEMORY_DIR / "insights.json",
    "post_mortem":   MEMORY_DIR / "post_mortem.json",
    "kv":            MEMORY_DIR / "kv.json",
    "history":       MEMORY_DIR / "history.json",
    "checkpoints":   MEMORY_DIR / "checkpoints.json",
    "consolidation": MEMORY_DIR / "consolidation.json",
    "graph_nodes":   MEMORY_DIR / "graph_nodes.json",
    "graph_edges":   MEMORY_DIR / "graph_edges.json",
    "steps":         MEMORY_DIR / "steps.json",
}
OBSERVATION_LOG_PATH = MEMORY_DIR / "observations.jsonl"

SHARED_STORAGE_DIR = Path.home() / ".penzer"
SHARED_MEMORY_DIR = SHARED_STORAGE_DIR / "memory"
SHARED_MEMORY_FILES = {
    key: path.name for key, path in MEMORY_FILES.items()
    if key in {"episodic", "semantic", "insights", "post_mortem", "kv", "graph_nodes", "graph_edges"}
}
SHARED_LOCK_FILE_PATH = SHARED_STORAGE_DIR / ".shared-memory.lock"

LAST_RUN_PATH = STORAGE_DIR / "last_run.json"

MAX_HISTORY = 500


class PersistenceError(RuntimeError):
    """Raised when durable JSON state cannot be saved safely."""


class SetEncoder(JSONEncoder):
    """Custom JSON encoder that converts sets to lists."""
    def default(self, obj):
        if isinstance(obj, set):
            return list(obj)
        return super().default(obj)


def _fresh() -> dict:
    return {
        "episodic":      [],
        "semantic":      [],
        "insights":      [],
        "post_mortem":   [],
        "kv":            {},
        "history":       [],
        "checkpoints":   [],
        "consolidation": {"count": 0, "last_run": ""},
        "graph_nodes":   {},   # node_id -> {name, type, attrs, created_at}
        "graph_edges":   [],   # {id, subject_id, relation, object_id, confidence,
                                #  valid_from, valid_until, source_event}
        "steps":         [],   # {id, run_id, iteration, phase, kind, description, timestamp, ...extra}
    }


def _quarantine_corrupt_file(path: Path, section: str, error: Exception) -> None:
    """Move a malformed JSON blob aside so startup can continue."""
    quarantine_path = None
    moved = False
    try:
        fd, quarantine_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=".corrupt", dir=path.parent
        )
        os.close(fd)
        quarantine_path = Path(quarantine_name)
        path.replace(quarantine_path)
        moved = True
        logger.warning(
            "Preserved corrupted memory section %s at %s; it will not be resumed automatically: %s",
            section, quarantine_path, error,
        )
    except Exception as quarantine_error:
        if quarantine_path is not None and not moved:
            try:
                quarantine_path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not remove incomplete quarantine file %s", quarantine_path)
        logger.warning("Unable to quarantine corrupted memory section %s at %s: %s", section, path, quarantine_error)


def _load_section(section: str) -> any:
    path = MEMORY_FILES.get(section)
    if not path:
        return None
    try:
        if path.exists():
            with open(path) as f:
                return json.load(f)
    except Exception as e:
        _quarantine_corrupt_file(path, section, e)
        logger.warning("Section load %s fell back to defaults after corruption recovery: %s", section, e)
    return None


def _load_shared_section(section: str, filename: str) -> any:
    path = SHARED_MEMORY_DIR / filename
    try:
        if path.exists():
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        _quarantine_corrupt_file(path, f"shared {section}", e)
        logger.warning("Shared section load %s recovered after corruption: %s", section, e)
    return None


def _is_shared_record(record: dict) -> bool:
    return isinstance(record, dict) and (record.get("scope") or {}).get("level") in {
        "global", "user"
    }


def _merge_shared_section(section: str, local: any, shared: any) -> any:
    if section == "kv":
        return {**local, **shared}
    if section == "graph_nodes":
        return {**local, **shared}
    if isinstance(local, list) and isinstance(shared, list):
        return local + shared
    return local


def _partition_section(
    section: str, value: any, *, shared_node_ids: set[str]
) -> tuple[any, any]:
    empty = _fresh().get(section)
    if section not in SHARED_MEMORY_FILES:
        return value, empty
    if section == "kv":
        local = {key: item for key, item in value.items() if not _is_shared_record(item)}
        shared = {key: item for key, item in value.items() if _is_shared_record(item)}
        return local, shared
    if section == "graph_nodes":
        shared = {key: item for key, item in value.items() if key in shared_node_ids}
        local = {key: item for key, item in value.items() if key not in shared_node_ids}
        return local, shared
    local = [item for item in value if not _is_shared_record(item)]
    shared = [item for item in value if _is_shared_record(item)]
    return local, shared


def _atomic_write_json(path: Path, value: any, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(
                value,
                f,
                indent=None if compact else 2,
                separators=(",", ":") if compact else None,
                cls=SetEncoder,
            )
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _transaction_journal_path() -> Path:
    return STORAGE_DIR / ".memory-transaction.json"


def _fsync_directory(path: Path) -> None:
    if os.name == "posix":
        directory_fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _write_temp_bytes(path: Path, contents: bytes, *, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.txn-", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            if mode is not None and os.name == "posix":
                os.fchmod(stream.fileno(), mode)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        return temp_path
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _stage_json(path: Path, value: any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.txn-", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, cls=SetEncoder)
            stream.flush()
            os.fsync(stream.fileno())
        return temp_path
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _transaction_targets() -> set[Path]:
    return {
        path.resolve()
        for path in (
            *MEMORY_FILES.values(),
            *(SHARED_MEMORY_DIR / filename for filename in SHARED_MEMORY_FILES.values()),
            STORAGE_FILE,
        )
    }


def _validate_transaction_entry(entry: dict) -> tuple[Path, Path | None, Path | None]:
    target = Path(entry["target"])
    new_temp = Path(entry["new_temp"])
    backup_value = entry.get("backup_temp")
    backup = Path(backup_value) if backup_value else None
    if target.resolve() not in _transaction_targets():
        raise PersistenceError(f"Invalid target in memory transaction: {target}")
    expected_prefix = f".{target.name}.txn-"
    for temp_path in (new_temp, backup):
        if temp_path is not None and (
            temp_path.parent.resolve() != target.parent.resolve()
            or not temp_path.name.startswith(expected_prefix)
            or not temp_path.name.endswith(".tmp")
        ):
            raise PersistenceError(f"Invalid staging file in memory transaction: {temp_path}")
    return target, new_temp, backup


def _remove_transaction_journal(path: Path) -> None:
    path.unlink(missing_ok=True)
    _fsync_directory(path.parent)


def _recover_pending_transaction() -> None:
    journal_path = _transaction_journal_path()
    if not journal_path.exists():
        return
    try:
        with journal_path.open(encoding="utf-8") as stream:
            journal = json.load(stream)
        if journal.get("version") != 1 or journal.get("state") not in {
            "prepared", "rollback", "committed"
        }:
            raise PersistenceError("Unsupported memory transaction journal")
        entries = journal.get("entries")
        if not isinstance(entries, list) or not entries:
            raise PersistenceError("Invalid memory transaction journal entries")
        validated = [_validate_transaction_entry(entry) for entry in entries]

        if journal["state"] != "committed":
            for entry, (target, _new_temp, backup) in zip(entries, validated):
                if entry.get("existed"):
                    if backup is None or not backup.exists():
                        raise PersistenceError(
                            f"Missing rollback data for memory file: {target}"
                        )
                    _atomic_write_bytes(
                        target, backup.read_bytes(), int(entry["mode"])
                    )
                else:
                    target.unlink(missing_ok=True)
                    _fsync_directory(target.parent)

        _remove_transaction_journal(journal_path)
        global _cache_state
        _cache_state = {"data": None, "mtime": None}
        _cleanup_transaction_files(validated)
    except PersistenceError:
        raise
    except Exception as exc:
        raise PersistenceError(
            f"Could not recover interrupted memory transaction: {exc}"
        ) from exc


def _cleanup_orphaned_transaction_temps() -> None:
    targets = _transaction_targets()
    for target in targets:
        try:
            for path in target.parent.glob(f".{target.name}.txn-*.tmp"):
                path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove orphaned memory transaction files beside %s", target)


def _cleanup_transaction_files(
    entries: list[tuple[Path, Path | None, Path | None]],
) -> None:
    for _target, new_temp, backup in entries:
        for temp_path in (new_temp, backup):
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove memory transaction temp file %s", temp_path)


def _atomic_write_bytes(path: Path, contents: bytes, mode: int | None = None) -> None:
    temp_path = _write_temp_bytes(path, contents, mode=mode)
    try:
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _transactional_write_json(writes: list[tuple[Path, any]]) -> None:
    _cleanup_orphaned_transaction_temps()
    journal_path = _transaction_journal_path()
    journal = {"version": 1, "state": "prepared", "entries": []}
    try:
        for target, value in writes:
            new_temp = _stage_json(target, value)
            existed = target.exists()
            entry = {
                "target": str(target.resolve()),
                "new_temp": str(new_temp.resolve()),
                "backup_temp": None,
                "existed": existed,
                "mode": stat.S_IMODE(target.stat().st_mode) if existed else 0o600,
            }
            journal["entries"].append(entry)
            if existed:
                backup = _write_temp_bytes(
                    target,
                    target.read_bytes(),
                )
                entry["backup_temp"] = str(backup.resolve())
        for target, *_ in writes:
            _fsync_directory(target.parent)
        _atomic_write_json(journal_path, journal, compact=True)

        for entry in journal["entries"]:
            target, new_temp, _backup = _validate_transaction_entry(entry)
            os.replace(new_temp, target)
            _fsync_directory(target.parent)

        journal["state"] = "committed"
        _atomic_write_json(journal_path, journal, compact=True)
        _remove_transaction_journal(journal_path)
        _cleanup_transaction_files([
            _validate_transaction_entry(entry) for entry in journal["entries"]
        ])
    except Exception as exc:
        if journal_path.exists():
            try:
                journal["state"] = "rollback"
                _atomic_write_json(journal_path, journal, compact=True)
                _recover_pending_transaction()
            except Exception as rollback_error:
                logger.exception("Memory transaction rollback needs recovery on next load")
                raise PersistenceError(
                    f"Memory save failed and rollback could not finish: {rollback_error}"
                ) from exc
        else:
            for entry in journal["entries"]:
                for temp_key in ("new_temp", "backup_temp"):
                    temp_value = entry.get(temp_key)
                    if temp_value:
                        try:
                            Path(temp_value).unlink(missing_ok=True)
                        except OSError:
                            logger.warning(
                                "Could not remove staged memory file %s", temp_value
                            )
        raise


def _save_section(section: str, value: any) -> None:
    path = MEMORY_FILES.get(section)
    if not path:
        return
    _atomic_write_json(path, value)


_cache_state: dict = {"data": None, "mtime": None}

# threading.RLock protects _cache_state AND the file read/modify/write
# cycle in _load()/_save() — covers races between threads in the SAME
# process (for example, background memory consolidation vs the CLI loop).
_memory_lock = threading.RLock()

# fcntl-based file locks protect project-local writes and serialize shared
# global/user updates across project directories. stdlib only; POSIX-only,
# with a safe no-op fallback elsewhere.
try:
    import fcntl
    _HAS_FCNTL = True
except ImportError:
    _HAS_FCNTL = False

_LOCK_FILE_PATH = STORAGE_DIR / ".memory.lock"
_lock_depth = 0
_lock_fh = None
_shared_lock_fh = None


@contextmanager
def _lock():
    """
    Combined in-process, project-local, and shared-store lock. Every
    read/modify/write cycle goes through this, not a raw RLock directly.

    Tracks nesting depth: only the OUTERMOST entry actually opens the
    lock file and takes the flock; nested entries just increment/
    decrement the depth counter (already safe to do without their own
    thread-lock, since `with _memory_lock:` below already serializes
    access — only one thread is ever "inside" this function's critical
    section at a time, nested or not). Without this depth tracking,
    any function that calls _load() and/or _save() from within its own
    `with _lock():` scope (nearly all of them) would try to flock() a
    brand-new file handle while the outer call's handle was still
    holding the lock — a guaranteed self-deadlock on the very first
    write, not a rare race.
    """
    global _lock_depth, _lock_fh, _shared_lock_fh
    with _memory_lock:
        _lock_depth += 1
        try:
            if not _HAS_FCNTL:
                yield
                return
            if _lock_depth == 1:
                STORAGE_DIR.mkdir(exist_ok=True)
                _lock_fh = open(_LOCK_FILE_PATH, "w")
                fcntl.flock(_lock_fh, fcntl.LOCK_EX)
                SHARED_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
                _shared_lock_fh = open(SHARED_LOCK_FILE_PATH, "w")
                fcntl.flock(_shared_lock_fh, fcntl.LOCK_EX)
            yield
        finally:
            _lock_depth -= 1
            if _lock_depth == 0 and _lock_fh is not None:
                if _shared_lock_fh is not None:
                    fcntl.flock(_shared_lock_fh, fcntl.LOCK_UN)
                    _shared_lock_fh.close()
                    _shared_lock_fh = None
                fcntl.flock(_lock_fh, fcntl.LOCK_UN)
                _lock_fh.close()
                _lock_fh = None


def _newest_mtime() -> tuple[float, float] | None:
    """Track local and shared stores independently for cache invalidation."""
    try:
        latest = STORAGE_FILE.stat().st_mtime if STORAGE_FILE.exists() else 0.0
        for p in MEMORY_FILES.values():
            if p.exists():
                m = p.stat().st_mtime
                if m > latest:
                    latest = m
        shared_latest = 0.0
        for filename in SHARED_MEMORY_FILES.values():
            path = SHARED_MEMORY_DIR / filename
            if path.exists():
                shared_latest = max(shared_latest, path.stat().st_mtime)
        return latest, shared_latest
    except Exception:
        return None  # any stat failure -> treat as "can't trust the cache"


def _cache_fingerprint(mtime: tuple[float, float] | None) -> tuple | None:
    if mtime is None:
        return None
    return (
        str(STORAGE_DIR.resolve()),
        str(MEMORY_DIR.resolve()),
        str(SHARED_MEMORY_DIR.resolve()),
        mtime,
    )


def _load() -> dict:
    global _cache_state
    with _lock():
        _recover_pending_transaction()
        mtime = _newest_mtime()
        fingerprint = _cache_fingerprint(mtime)
        if (
            _cache_state["data"] is not None
            and fingerprint is not None
            and _cache_state["mtime"] == fingerprint
        ):
            return copy.deepcopy(_cache_state["data"])
        data = _fresh()
        try:
            for key in data:
                loaded = _load_section(key)
                if loaded is not None:
                    data[key] = loaded
            for key, filename in SHARED_MEMORY_FILES.items():
                shared = _load_shared_section(key, filename)
                if shared is not None:
                    data[key] = _merge_shared_section(key, data[key], shared)
            if STORAGE_FILE.exists():
                with open(STORAGE_FILE) as f:
                    legacy = json.load(f)
                if isinstance(legacy, dict):
                    for k, v in legacy.items():
                        data.setdefault(k, v)
        except Exception as e:
            logger.debug("Storage load: %s", e)
        _cache_state = {"data": data, "mtime": fingerprint}
        return copy.deepcopy(data)


def _save(
    data: dict,
    *,
    sections: tuple[str, ...] | None = None,
    write_legacy: bool = True,
) -> bool:
    global _cache_state
    with _lock():
        try:
            _recover_pending_transaction()
            local_snapshot = copy.deepcopy(data)
            writes = []
            section_names = sections or (
                "episodic", "semantic", "insights", "post_mortem", "kv",
                "history", "checkpoints", "consolidation",
                "graph_nodes", "graph_edges", "steps",
            )
            shared_node_ids = {
                node_id
                for edge in data.get("graph_edges", [])
                if _is_shared_record(edge)
                for node_id in (edge.get("subject_id"), edge.get("object_id"))
                if node_id
            }
            for key in section_names:
                value = data.get(key, _fresh().get(key))
                local_value, shared_value = _partition_section(
                    key, value, shared_node_ids=shared_node_ids
                )
                local_snapshot[key] = local_value
                path = MEMORY_FILES.get(key)
                if path is not None:
                    writes.append((path, local_value))
                if key in SHARED_MEMORY_FILES:
                    writes.append((
                        SHARED_MEMORY_DIR / SHARED_MEMORY_FILES[key],
                        shared_value,
                    ))
            if write_legacy:
                for key in local_snapshot:
                    local_snapshot[key] = _partition_section(
                        key, data.get(key, _fresh().get(key)),
                        shared_node_ids=shared_node_ids,
                    )[0]
                writes.append((STORAGE_FILE, local_snapshot))
            if writes:
                _transactional_write_json(writes)
            _cache_state = {
                "data": copy.deepcopy(data),
                "mtime": _cache_fingerprint(_newest_mtime()),
            }
            return True
        except Exception as e:
            logger.error("Storage save failed: %s", e)
            # A failed save may have left disk and cache disagreeing about
            # what's true — force the next _load() to re-read from disk
            # rather than serve a cache that might now be wrong.
            _cache_state = {"data": None, "mtime": None}
            raise PersistenceError(f"Could not durably save memory state: {e}") from e


def save_last_run(snapshot: dict) -> bool:
    try:
        _atomic_write_json(LAST_RUN_PATH, snapshot, compact=True)
        return True
    except Exception as e:
        logger.error("Save last run failed: %s", e)
        raise PersistenceError(f"Could not save task snapshot: {e}") from e


def load_last_run() -> dict | None:
    if not LAST_RUN_PATH.exists():
        return None
    try:
        with open(LAST_RUN_PATH) as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.error("Load last run found corrupted JSON: %s", e)
        if LAST_RUN_PATH.exists():
            _quarantine_corrupt_file(LAST_RUN_PATH, "last run", e)
    except Exception as e:
        logger.error("Load last run: %s", e)
    return None


def clear_last_run() -> bool:
    try:
        if LAST_RUN_PATH.exists():
            LAST_RUN_PATH.unlink()
        return True
    except Exception as e:
        logger.error("Clear last run failed: %s", e)
        raise PersistenceError(f"Could not clear task snapshot: {e}") from e


def load_history() -> list:
    data = _load()
    return data.get("history", [])


def save_history(history: list) -> bool:
    with _lock():
        data = _load()
        data["history"] = history[-MAX_HISTORY:]
        return _save(data, sections=("history",), write_legacy=False)


def clear_history() -> bool:
    with _lock():
        data = _load()
        data["history"] = []
        return _save(data, sections=("history",), write_legacy=False)


def get_storage_summary() -> dict:
    data = _load()
    return {
        "episodic":      len(data["episodic"]),
        "semantic":      len(data["semantic"]),
        "insights":      len(data["insights"]),
        "post_mortem":   len(data["post_mortem"]),
        "kv":            len(data["kv"]),
        "checkpoints":   len(data["checkpoints"]),
        "pending_consolidation": data["consolidation"].get("count", 0),
    }