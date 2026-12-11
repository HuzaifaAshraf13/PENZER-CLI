# Agent capabilities

Penzer's model decides how to solve tasks. The runtime exposes these native
capabilities directly:

- Shell execution and background process management
- Filesystem read/write operations
- Browser navigation and page interaction
- Scoped persistent memory
- Plugin tool discovery and execution
- Task checkpoints and resumable run state

Tool calls should be selected for the current objective. No predefined skill
workflow or skill match is required.
