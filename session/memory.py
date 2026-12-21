"""
session/memory.py
Top-level orchestrator for the memory system. This is the module the
rest of the codebase (agent.py, cli.py, etc.) imports
from — everything from memory_storage.py, memory_core.py, and
memory_graph.py is re-exported here so existing `from session.memory
import X` call sites keep working unchanged after the split.

Split (this pass) out of a single memory.py into:
  session/memory.py            # this file — orchestrator + re-exports
  session/memory_storage.py    # storage/cache/locks
  session/memory_core.py       # episodic/semantic/KV/retrieval
  session/memory_graph.py      # graph subsystem

Owns, in addition to re-exporting the above:
  - checkpoints
  - the structured step log
  - scheduled episodic -> semantic consolidation

BUGFIX (this pass): `append_steps()` generated new step ids as
`next_id = len(data["steps"]) + 1` — a length-based id, same class of
bug as the one fixed in memory_graph.py's edge ids. `data["steps"]` is
truncated to the last MAX_STEPS entries whenever it grows past that
cap, which *shrinks* the list without touching the ids already
assigned to the entries that remain. The next `append_steps()` call
then computes next_id from the new (smaller) length and can mint an id
that's already in use by one of the surviving older steps — two steps
silently sharing an id, which breaks anything that looks a step up by
id (or assumes ids are unique) once the log has wrapped around once.
`_next_step_id()` now derives the next id from the max id actually
present in the log, which stays correct across any number of
truncations.

REFACTOR NOTE (carried over): consolidate_memory() always reloads
`data` right before its final save rather than only when
`consolidated_events` was non-empty — see the docstring on
consolidate_memory() below for why the old conditional reload was a
real data-loss bug (it could silently overwrite semantic.json with a
stale snapshot, wiping out patterns remember_semantic() had just
written in the same run).
"""
import json
import logging
import os
from datetime import datetime
from . import memory_storage as _storage

from .memory_storage import (  # noqa: F401  (re-exported for callers)
    MEMORY_DIR,
    STORAGE_DIR,
    STORAGE_FILE,
    MEMORY_FILES,
    LAST_RUN_PATH,
    MAX_HISTORY,
    _lock,
    _load,
    _save,
    save_last_run,
    load_last_run,
    clear_last_run,
    load_history,
    save_history,
    clear_history,
    get_storage_summary,
    PersistenceError,
)
from .memory_core import (  # noqa: F401  (re-exported for callers)
    MAX_EPISODIC,
    MAX_SEMANTIC,
    MAX_INSIGHTS,
    MAX_POST_MORTEM,
    DECAY_RATES,
    SR_INTERVALS,
    NEGATION_PAIRS,
    remember_episodic,
    estimate_iterations_needed,
    reinforce_episodic,
    get_associated,
    get_episode_replay,
    remember_semantic,
    detect_conflict,
    store_insight,
    get_insights,
    get_similar_trajectories,
    store_post_mortem,
    get_post_mortems,
    semantic_search,
    get_relevant_memories,
    kv_store,
    kv_get,
    kv_list,
    kv_delete,
    get_relevant_kv_facts,
    remember_user_facts,
    score_complexity,
)
from .memory_graph import (  # noqa: F401  (re-exported for callers)
    get_or_create_node,
    remember_triple,
    invalidate_triple,
    extract_triples_heuristic,
    extract_triples_llm,
    query_graph,
    get_graph_context,
    prune_invalidated_edges,
)
from .memory_scope import (
    current_scope,
    make_scope,
    memory_scope,
    reset_memory_scope,
    scope_for,
    scope_visible,
    set_memory_scope,
)

logger = logging.getLogger(__name__)

MAX_CHECKPOINTS = 5
MAX_STEPS       = 500  # persisted step log, across all runs (see append_steps/get_steps)


def _compact_context(blocks: list[str], max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    text = "\n\n".join(blocks)
    if len(text) <= max_chars:
        return text
    marker = "\n[truncated]"[:max_chars]
    if max_chars <= len(marker):
        return marker
    limit = max(0, max_chars - len(marker))
    prefix = text[:limit]
    if "\n" in prefix:
        prefix = prefix.rsplit("\n", 1)[0]
    return prefix + marker


class MemoryManager:
    """Frontier-style memory interface for the agent.

    This keeps the existing storage layer intact while exposing a single,
    consistent API for the agent to think in terms of: events, facts, and
    semantic patterns, all retrieved through one context-builder.
    """

    def __init__(self):
        self._last_query = ""

    def remember_event(self, event: str, outcome: str, *, importance: float = 0.5,
                       task_type: str = "", iterations_used: int | None = None) -> dict:
        remember_episodic(event, outcome, importance=importance, task_type=task_type,
                          iterations_used=iterations_used)
        return {"event": event, "outcome": outcome, "task_type": task_type, "importance": importance}

    def remember_fact(
        self, key: str, value: object, scope_level: str | None = None
    ) -> dict:
        if not key:
            raise ValueError("Memory fact key cannot be empty")
        kv_store(str(key), value, scope_level=scope_level)
        return {"key": str(key), "value": value, "scope": scope_level}

    def remember_semantic(self, pattern: str, confidence: float = 0.6) -> dict:
        remember_semantic(pattern, confidence=confidence)
        return {"pattern": pattern, "confidence": confidence}

    def remember_user_facts(self, text: str) -> list[dict]:
        return remember_user_facts(text)

    def search(self, query: str, n: int = 5) -> list[dict]:
        results = []
        for fact in get_relevant_kv_facts(query, n=n):
            results.append({"kind": "fact", "key": fact.get("key"), "value": fact.get("value")})
        for item in semantic_search(query, n=n):
            results.append({"kind": "semantic", "pattern": item.get("pattern"), "confidence": item.get("confidence")})
        for ep in get_relevant_memories(query, n=n, deep=False).splitlines():
            if ep.strip():
                results.append({"kind": "episodic", "text": ep.strip()})
        return self._dedupe(results)

    @staticmethod
    def _dedupe(items: list[dict]) -> list[dict]:
        deduped: list[dict] = []
        seen: set[str] = set()
        for item in items:
            marker = json.dumps(item, sort_keys=True, default=str)
            if marker in seen:
                continue
            seen.add(marker)
            deduped.append(item)
        return deduped

    def get_context(
        self, query: str, n: int = 5, deep: bool = False, max_chars: int = 2400
    ) -> str:
        if not query:
            return ""
        self._last_query = query
        scope = current_scope()
        blocks: list[str] = [
            "## Active Memory Scope\n"
            f"- Project: {scope.get('project_label', 'current project')}\n"
            f"- Task: {scope.get('task_id', '')[:8] or 'current task'}"
        ]

        kv_facts = get_relevant_kv_facts(query, n=n)
        fact_entries = self._dedupe(
            [{"key": f.get("key"), "value": f.get("value")} for f in kv_facts]
        )
        if fact_entries:
            lines = []
            for fact in fact_entries[:n]:
                lines.append(f"- {fact.get('key')}: {fact.get('value')}")
            blocks.append("## Stored Facts\n" + "\n".join(lines))

        memories = get_relevant_memories(query, n=n, deep=deep)
        if memories and memories.strip():
            blocks.append(memories.strip())
        post_mortems = get_post_mortems(query, n=min(2, n))
        if post_mortems:
            lines = [
                f"- [{item['task_type']}] Worked: {item['what_worked']} "
                f"| Avoid: {item['what_failed']} | Next: {item['next_time']}"
                for item in post_mortems
            ]
            blocks.append("## Previous Experience\n" + "\n".join(lines))
        if deep:
            replay = get_episode_replay(query, n=min(2, n))
            if replay:
                blocks.append(replay)
        else:
            episodes = get_similar_trajectories(query, n=min(2, n))
            if episodes:
                blocks.append(
                    "## Previous Experiences\n" + "\n".join(
                        f"- {item['event']} -> {item['outcome']}" for item in episodes
                    )
                )

        return _compact_context(blocks, max_chars=max_chars)

    def get_summary(self) -> dict:
        data = _load()
        return {
            "episodic": len(data["episodic"]),
            "semantic": len(data["semantic"]),
            "facts": len(data["kv"]),
            "graph_edges": len(data["graph_edges"]),
            "steps": len(data["steps"]),
        }

    def clear(self) -> None:
        with _lock():
            data = _load()
            data["episodic"] = []
            data["semantic"] = []
            data["insights"] = []
            data["post_mortem"] = []
            data["kv"] = {}
            data["history"] = []
            data["checkpoints"] = []
            data["graph_nodes"] = {}
            data["graph_edges"] = []
            data["steps"] = []
            data["consolidation"] = {"count": 0, "last_run": ""}
            _save(data)


# -- Observations ---------------------------------------------------------
def append_observation(
    *,
    run_id: str,
    execution_id: str,
    tool_name: str,
    status: str,
    result: object,
    args: object | None = None,
    task: str = "",
) -> dict:
    """Persist the original tool result and return a bounded context record."""
    now = datetime.now().isoformat()
    record = {
        "id": execution_id,
        "run_id": run_id,
        "execution_id": execution_id,
        "tool_name": tool_name,
        "status": status,
        "timestamp": now,
        "task": task[:200],
        "args": args,
        "result": result,
    }
    with _lock():
        path = _storage.MEMORY_DIR / "observations.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("a", encoding="utf-8") as stream:
                if os.name == "posix":
                    os.fchmod(stream.fileno(), 0o600)
                stream.seek(0, os.SEEK_END)
                start = stream.tell()
                try:
                    stream.write(json.dumps(record, cls=_storage.SetEncoder, ensure_ascii=False))
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                except Exception:
                    try:
                        stream.seek(start)
                        stream.truncate()
                        stream.flush()
                        os.fsync(stream.fileno())
                    except Exception:
                        logger.exception("Could not remove partial observation after append failure")
                    raise
        except Exception as exc:
            logger.error("Append observation failed: %s", exc)
            raise _storage.PersistenceError(
                f"Could not durably append tool observation: {exc}"
            ) from exc
    return record


def get_observation(execution_id: str) -> dict | None:
    path = _storage.MEMORY_DIR / "observations.jsonl"
    if not path.exists():
        return None
    result = None
    with _lock(), path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("Skipping malformed observation line %d: %s", line_number, exc)
                continue
            if str(record.get("execution_id", "")) == execution_id:
                result = record
    return result


def get_observations(run_id: str | None = None, limit: int = 25) -> list[dict]:
    path = _storage.MEMORY_DIR / "observations.jsonl"
    if not path.exists():
        return []
    records = []
    with _lock(), path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("Skipping malformed observation line %d: %s", line_number, exc)
                continue
            if run_id is None or record.get("run_id") == run_id:
                records.append(record)
    return records[-max(1, limit):]


# -- Checkpoints -----------------------------------------------------------
def add_checkpoint(checkpoint: dict) -> bool:
    with _lock():
        data = _load()
        checkpoint = dict(checkpoint)
        checkpoint.setdefault("timestamp", datetime.now().isoformat())
        checkpoint.setdefault("status", "in_progress")
        data["checkpoints"].append(checkpoint)
        if len(data["checkpoints"]) > MAX_CHECKPOINTS:
            data["checkpoints"] = data["checkpoints"][-MAX_CHECKPOINTS:]
        return _save(data, sections=("checkpoints",), write_legacy=False)


def load_checkpoints(run_id: str | None = None) -> list[dict]:
    checkpoints = _load().get("checkpoints", [])
    if run_id:
        checkpoints = [
            item for item in checkpoints if item.get("run_id") == run_id
        ]
    return list(checkpoints)


def mark_checkpoints_completed(run_id: str, status: str = "completed") -> bool:
    with _lock():
        data = _load()
        changed = False
        for checkpoint in data.get("checkpoints", []):
            if checkpoint.get("run_id") == run_id:
                checkpoint["status"] = status
                changed = True
        if changed:
            return _save(data, sections=("checkpoints",), write_legacy=False)
        return True


# -- Step Log (structured, retrievable "what is the agent doing") -----------
#
# Distinct from `history` (the raw LLM message transcript) and `trace`
# (agent.py's own in-memory per-run list) — this is a durable, queryable
# record of human-readable steps, tagged with a `kind` that's intentionally
# open-ended so new step types don't require touching this module. Steps
# are appended in batches (one call per agent iteration, not one call per
# step) for the same reason `get_relevant_memories` batches its
# reinforcement writes — avoiding an extra full load/save cycle per item.
def _next_step_id(steps: list[dict]) -> int:
    """Max-based id generation — see module bugfix note at the top of
    this file for why len-based generation breaks once the step log has
    been truncated at least once."""
    max_id = 0
    for s in steps:
        try:
            max_id = max(max_id, int(s.get("id", 0)))
        except (TypeError, ValueError):
            continue
    return max_id + 1


def append_steps(run_id: str, new_steps: list[dict]) -> bool:
    """Append a batch of steps for one run in a single load/save cycle."""
    with _lock():
        if not new_steps:
            return True
        data = _load()
        next_id = _next_step_id(data["steps"])
        for i, s in enumerate(new_steps):
            entry = dict(s)
            entry["run_id"] = run_id
            entry.setdefault("timestamp", datetime.now().isoformat())
            entry["id"] = next_id + i
            data["steps"].append(entry)
        if len(data["steps"]) > MAX_STEPS:
            data["steps"] = data["steps"][-MAX_STEPS:]
        return _save(data, sections=("steps",), write_legacy=False)


def get_steps(run_id: str | None = None, n: int = 100) -> list[dict]:
    """Retrieve the most recent steps, optionally filtered to one run.
    Works from any process — a UI or a different agent instance can call
    this to show what a specific run (past or in-progress) actually did."""
    data = _load()
    steps = data["steps"]
    if run_id:
        steps = [s for s in steps if s.get("run_id") == run_id]
    return steps[-n:]


def get_run_trace(run_id: str | None = None, n: int = 100) -> list[dict]:
    """Replay a run's persisted step trace for regression and inspection."""
    return get_steps(run_id, n)


def render_run_trace(run_id: str | None = None, n: int = 100) -> str:
    """Render a replayable summary of a persisted run trace."""
    steps = get_run_trace(run_id, n)
    lines = []
    for s in steps:
        lines.append(
            f"{s.get('iteration', '?'):>3} "
            f"{s.get('phase', '?'):<10} "
            f"{s.get('kind', '?'):<12} "
            f"{s.get('description', '')}"
        )
    return "\n".join(lines)


def clear_steps(run_id: str | None = None) -> int:
    """Clear steps, optionally only for one run. Returns count removed."""
    with _lock():
        data = _load()
        before = len(data["steps"])
        if run_id:
            data["steps"] = [s for s in data["steps"] if s.get("run_id") != run_id]
        else:
            data["steps"] = []
        removed = before - len(data["steps"])
        if removed:
            _save(data, sections=("steps",), write_legacy=False)
        return removed


# -- Memory Consolidation ------------------------------------------------------
# Cluster episodic -> distil into semantic -> prune raw episodes
CONSOLIDATE_EVERY = 20  # consolidate after every N new episodic entries


def should_consolidate() -> bool:
    data  = _load()
    count = data.get("consolidation", {}).get("count", 0)
    return count >= CONSOLIDATE_EVERY


async def consolidate_memory(llm) -> None:
    """
    Background consolidation:
    1. Cluster episodic memories by task_type
    2. Distil each cluster into a semantic pattern via LLM
    3. Store the distilled pattern, then prune the consolidated episodes
       (keep high-importance ones, since they still carry unique detail)

    `data` is reloaded unconditionally right before the final save, not
    only inside `if consolidated_events:`. remember_semantic() calls
    earlier in this function each do their own independent load/save, so
    the `data` object grabbed at the top of this function goes stale the
    moment the first of those calls runs. Saving that stale copy at the
    end (which happened whenever no cluster qualified for pruning) would
    silently wipe out every semantic pattern this same run had just
    written.
    """
    import asyncio

    data = _load()
    scoped_episodes = [
        ep for ep in data["episodic"]
        if scope_visible(ep.get("scope"))
    ]
    if not scoped_episodes:
        return

    clusters: dict[str, list] = {}
    for ep in scoped_episodes:
        tt = ep.get("task_type", "general")
        clusters.setdefault(tt, []).append(ep)

    consolidated_events: set[str] = set()
    for task_type, episodes in clusters.items():
        if len(episodes) < 3:
            continue
        try:
            summaries = "\n".join(
                f"- {ep['event'][:60]} -> {ep['outcome']}"
                for ep in episodes[:8]
            )
            r = await asyncio.wait_for(
                llm.chat(
                    system=(
                        "Distil these experiences into ONE reusable pattern. "
                        "Return a single sentence describing what tends to work "
                        "or fail for this kind of task. No preamble."
                    ),
                    messages=[{"role": "user", "content": summaries}],
                ),
                timeout=30,
            )
            pattern = str(r.get("content", "")).strip()
            if pattern:
                remember_semantic(pattern, confidence=0.6)
                for ep in episodes[:8]:
                    if ep.get("importance", 0.5) < 0.7:
                        consolidated_events.add(json.dumps(
                            [ep["event"], ep.get("timestamp"), ep.get("scope")],
                            sort_keys=True,
                        ))
        except Exception as e:
            logger.debug("Consolidation failed for %s: %s", task_type, e)

    # Always reload before the final save — see fix note in the module
    # and function docstrings above.
    data = _load()
    if consolidated_events:
        data["episodic"] = [
            ep for ep in data["episodic"]
            if json.dumps(
                [ep["event"], ep.get("timestamp"), ep.get("scope")], sort_keys=True
            ) not in consolidated_events
        ]
    data["consolidation"] = {"count": 0, "last_run": datetime.now().isoformat()}
    _save(data, sections=("episodic", "consolidation"), write_legacy=False)