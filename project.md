# Penzer CLI — Project Blueprint

## Purpose

Penzer CLI is a Python terminal-based AI agent. It sends a task and conversation
context to a configured language model, interprets structured tool calls, runs
tools, and returns a result. It also provides an interactive terminal UI,
session memory, browser automation, and optional plugins.

The project is in alpha. Its tools can interact with files, run terminal
commands, and control a browser. Use it only in environments and against
systems you are authorized to access; review approval and sandbox settings
before changing execution behavior.

## Runtime at a glance

```text
cli.py
  └── PenzerAgent (agent/agent.py)
       ├── LLM adapter (agent/llm.py)
       ├── context-compiled system prompt (agent/system_prompts.py)
       ├── intent-aware loop and stop policies (agent/penzermodule/loop.py, intent.py)
       ├── tool routing and dispatch (agent/penzermodule/execution.py)
       │    ├── terminal, browser, file editor (tools/)
       │    ├── memory (session/)
       │    └── optional plugins (tools/plugins/)
       └── activity, checkpoints, and persisted run state (agent/, session/)
```

### A task’s lifecycle

1. `cli.py` starts an interactive session or runs a supplied task
   non-interactively.
2. `PenzerAgent` loads conversation history, memory, plugins, and runtime state.
3. The agent retrieves scoped memory and compiles recent conversation, tool
   observations, and active task state into a bounded model context.
4. `agent/penzermodule/intent.py` classifies whether the current request permits
   tools; `agent/penzermodule/loop.py` enforces that boundary while governing
   iterations, stop conditions, and checkpoints. `agent/penzermodule/execution.py`
   routes and dispatches permitted tools.
5. Tool results are added back to the conversation. The loop continues until
   completion, interruption, or a budget/health stop.
6. Conversation history, the task snapshot, a task checkpoint, and run steps are
   persisted during execution. Finalization records the terminal task status;
   closing the CLI does not clear these records.
7. On startup, Penzer loads saved history and identifies the latest task record.
   It reports recoverable work without executing it; an explicit continuation
   request is required to resume.

## Source map

| Area | Responsibility |
| --- | --- |
| `cli.py` | CLI entry point, interactive commands, configuration prompts, status rendering, shutdown, and non-interactive mode |
| `config.py`, `env_config.py`, `agent/config.py` | Application settings, environment-derived settings, profiles, and agent budgets |
| `agent/agent.py` | `PenzerAgent`: task context, orchestration, response handling, and run lifecycle |
| `agent/llm.py` | Async HTTP interface for OpenAI-compatible APIs, Anthropic, and Gemini; response parsing and retry behavior |
| `agent/system_prompts.py` | System prompt and context construction |
| `agent/penzermodule/loop.py` | Model/tool iteration, stop conditions, and per-iteration tasks |
| `agent/penzermodule/intent.py` | Deterministic conversation/action/continuation intent checks guarding tool execution |
| `agent/penzermodule/execution.py` | Direct tool registry, confidence scoring, tool routing, parallel/sequential dispatch, and plugin dispatch |
| `agent/penzermodule/resource_monitor.py` | Resource monitoring used by agent execution |
| `tools/terminal/` | Foreground/background terminal operations, job tracking, and session working directories |
| `tools/browser/` | Browser lifecycle, navigation, search, page interaction, and browser policy |
| `tools/file_editor/` | File read/write/edit operations |
| `tools/executor.py`, `tools/sandbox.py` | Command execution, confirmation/approval hooks, process tracking, and optional bubblewrap sandbox setup |
| `tools/plugins/` | Plugin validation, discovery, subprocess execution, and plugin runner |
| `session/memory.py` | Memory-facing API and re-exports, scoped context assembly, checkpoints, and run steps |
| `session/memory_core.py`, `session/memory_graph.py`, `session/memory_scope.py`, `session/memory_storage.py` | Scope-aware episodic/semantic/fact retrieval, temporal graph memory, scope rules, and JSON persistence |
| `session/events.py` | Durable tool-start/completion journal used to reconcile interrupted executions |
| `agent/activity_timeline.py`, `ui/terminal.py` | Activity reporting and terminal presentation |
| `evals/agent_loop.py` | Deterministic replay and explicitly opted-in live agent-loop evaluations |
| `setup.py`, `setup.sh`, `requirements.txt` | Package metadata, Linux setup launcher, and pinned dependencies |

## Main extension points

### Adding or changing a tool

- Implement the tool in its focused `tools/<area>/` module and follow the
  existing result conventions in `tools/standards.py`.
- Register agent-callable direct tools in
  `agent/penzermodule/execution.py` (`DIRECT_TOOLS`); keep the dispatch path and
  any CLI health checks consistent.
- Consider timeouts, ordering, approval, side effects, errors, and activity
  reporting when changing dispatch behavior.

### Changing the agent loop or model interface

- Keep iteration/stop policy in `agent/penzermodule/loop.py`; keep tool
  execution mechanics in `agent/penzermodule/execution.py`.
- Update prompt/response parsing in the existing prompt or LLM modules rather
  than duplicating protocol logic.
- Add or update a deterministic case in `evals/agent_loop.py` for observable
  loop behavior. Live evaluations should remain read-only and explicitly
  allowlisted.

### Changing memory or persisted state

- Route memory reads and writes through `session/memory_storage.py` helpers;
  preserve its locking and atomic-write behavior.
- Keep memory semantics in `memory_core.py` or `memory_graph.py`, and expose
  the public API through `session/memory.py` where appropriate.
- Treat `.penzer/` data as user state. Preserve compatibility with existing
  JSON files when changing stored shapes; do not assume memory is disposable.
- New memory records carry global/user/project/task/session scope metadata.
  Global/user records are stored in `~/.penzer/memory/` behind a shared lock;
  project/task/session records remain in the project-local `.penzer/` store.
  Legacy records without scope metadata remain local and are treated as
  project memories. Retrieval applies lexical relevance,
  recency, importance/confidence, and visible graph links before context is
  assembled; keep the context bounded and avoid adding unrelated history.
- JSON remains the persistence backend: current memory volumes are small and
  the existing storage layer already provides locking, cache invalidation,
  corruption recovery, and atomic writes. SQLite FTS5 is available in the
  runtime but is not currently justified by the observed data size; no
  embedding model is bundled, so retrieval intentionally does not claim
  embedding-based vector similarity.
- Active task snapshots are atomically replaced at `.penzer/last_run.json`;
  checkpoints, conversation history, run steps, and full tool observations use
  the existing project-local memory store. Tool-start and terminal events are
  fsynced in `.penzer/events.jsonl`. A journal entry with no durable result is
  treated as uncertain and is never replayed automatically; recovery pauses
  for user review.

## Configuration and runtime data

- Model settings are read from `.env` or the process environment. Common
  variables are `LOCAL_SERVER_URL`, `LLM_API_KEY`, `LLM_API_URL`, and
  `LLM_MODEL`. Keep credentials out of source control and logs.
- Profiles are selected with `PENZER_PROFILE`; profile behavior is defined in
  `config.py`. Agent runtime budgets and related tunables are in
  `agent/config.py`.
- Terminal sandbox mode is controlled by `PENZER_SANDBOX_MODE` (`off`,
  `read-only`, or `workspace-write`). Sandboxing uses bubblewrap when enabled.
  The default is `off`; do not treat approval prompts or optional sandboxing as
  a guarantee that arbitrary tool actions are safe.
- Memory and run state are stored in `.penzer/` relative to the process working
  directory. Browser profile storage is described in `readme.md`; those
  profiles may contain cookies and other private site data.

## Development and verification

- Install using `./setup.sh` on Linux, or use an environment with the
  dependencies in `requirements.txt` installed.
- The project has no tracked `tests/` directory or configured pytest/tox
  project file. Focused memory regression tests and the offline agent-loop
  evaluation are:

  ```bash
  PYTHONPATH=. python -m unittest discover -s evals -p 'test_memory_system.py'
  PYTHONPATH=. python -m evals.agent_loop --mode replay
  ```

- Live evaluation is opt-in, uses configured services and real tools, and is
  restricted by the harness to approved read-only browser actions:

  ```bash
  PYTHONPATH=. python -m evals.agent_loop --mode live --case browser-grounded-answer
  ```

- At the time this blueprint was written, replay mode did not complete: its
  mocked tool callback rejected the `on_start` argument passed by dispatch.
  The system Python also lacked `cdpify`, while the repository virtual
  environment had it. Fix the harness mismatch before treating the replay
  command as a passing verification.

## Repository notes to verify before changing

- `readme.md` contains a simplified structure that does not match the current
  package layout; for example, it refers to a `tests/` directory that is not
  tracked.
- `setup.py` declares `python_requires >=3.9`, but `setup.sh` accepts only
  Python 3.14, and the codebase uses syntax requiring Python 3.10 or later.
  Confirm the intended supported Python range before changing compatibility or
  installer behavior.
- Configuration is split across `config.py`, `env_config.py`, and
  `agent/config.py`. Check which module owns a setting before adding another
  copy or changing a default.
- There is no `pyproject.toml` or checked-in test/lint configuration at the
  repository root. Prefer the existing module conventions and offline eval
  harness unless the project adopts a broader tooling setup.
