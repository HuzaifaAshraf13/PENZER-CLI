# Agent capabilities

Penzer's model decides how to solve tasks. The runtime exposes these native
capabilities directly:

- Shell execution and background process management
- Durable objective/task state with atomic task checkpoints
- Fresh-context specialist contracts with role-specific tool policies
- Pause, resume, cancellation and FIFO queued-message APIs
- Workspace-scoped filesystem abstraction
- Persistent interactive shell sessions (REPLs, ssh/psql, watched builds) via
  `terminal(interactive=True, session_id=...)` — see `tools/terminal/interactive_session.py`
- Filesystem read/write operations
- Browser navigation and page interaction
- Scoped persistent memory
- Plugin tool discovery and execution
- Task checkpoints and resumable run state

Tool calls should be selected for the current objective. No predefined skill
workflow or skill match is required.
