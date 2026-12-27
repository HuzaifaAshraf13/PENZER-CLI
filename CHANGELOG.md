# Changelog

## 0.3.0rc1 - 2026-12-27

Release candidate for the Penzer execution and extensibility improvements
since `0.2.0`.

### Added

- Durable task and objective state with dependency validation, workflow
  snapshots, checkpoints, queued messages, and pause/resume/cancel controls.
- Fresh-context specialist execution contracts and role-scoped tool policies.
- Built-in reusable workflows for research, code changes, and debugging.
- Ordered execution middleware while keeping context selection in Penzer's
  existing context engine.
- Provider failure classification, model fallback configuration, and
  per-call model tiers.
- Workspace-scoped filesystem operations and objective verification helpers.
- Persistent metadata for background terminal jobs and reusable interactive
  terminal sessions.
- Plugin scaffolding and manifest metadata; plugin execution requires
  Bubblewrap and fails closed when it is unavailable.
- Session JSON/Markdown export, local attachments, and event-log browsing.
- Knowledge source provenance, content hashes, and retrieval auditing.
- Persistent replay benchmark records and optional capability lifecycle
  controls.
- CLI commands for tasks, pause/cancel, queue, workflows, export, attachments,
  logs, plugin scaffolding, knowledge, and capability inspection.

### Changed

- Preserved Penzer's context-engine-driven architecture; orchestration and
  workflow state remain separate from context retrieval and construction.
- Added role/tool restrictions and persisted task/workflow state alongside
  existing conversation history and recovery snapshots.
- Aligned packaging and setup requirements to Python 3.10 or later.
- Documented OpenRouter, browser, and sandbox runtime requirements.

### Fixed

- Preserved workflow task identity across agent reset and recovery.
- Prevented plugin code from using host subprocess or builtins access and
  removed unsandboxed plugin execution fallback.
- Ensured cancellation propagates through provider fallback handling.
- Persisted background job completion status.
- Applied configured sandboxing to interactive terminal sessions and closed
  PTY resources idempotently.
- Preserved the CLI interrupt handler when agents initialize and closed
  interactive sessions on interruption.
- Made session export resilient to corrupt snapshots and escape session data
  in Markdown output.
- Preserved attachment metadata when filenames collide.
- Pinned a Requests-compatible `chardet` release to avoid HTTP client
  dependency warnings.
- Reported benchmark persistence failures instead of silently discarding them.

### Validation

- Offline unit/evaluation suite and agent-loop replay pass in the release
  candidate environment.
- Live provider behavior requires credentials and was not exercised when
  those credentials were unavailable.
- Browser and sandboxed plugin operation depend on external Chrome/Chromium
  and Bubblewrap installations respectively.
