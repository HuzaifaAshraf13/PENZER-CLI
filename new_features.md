# Penzer — Decepticon Repository Feature Extraction Report

**Source repository:** https://github.com/BitterSecurity/Decepticon  
**Target project:** Penzer CLI  
**Date:** 27 December 2026  
**Objective:** Identify general-purpose agent architecture, execution, orchestration, context management, tooling and CLI features worth adapting into Penzer.

**Scope:** Exclude penetration-testing, offensive-security and cybersecurity-specific functionality.

---

# 1. Executive Summary

Decepticon is a security-focused autonomous agent, but its architecture contains several general-purpose engineering ideas worth studying for Penzer.

The objective is not to reproduce Decepticon. It is to identify capabilities that can improve Penzer as a general-purpose, context-engine-driven CLI agent.

The most valuable areas are:

1. Objective-based task orchestration.
2. Specialist subagents.
3. Fresh-context execution.
4. Persistent task state and checkpoints.
5. Pause, resume and interruption management.
6. Message queuing during execution.
7. Immutable workflow snapshots.
8. Background execution.
9. Persistent terminal sessions.
10. Middleware architecture.
11. Model routing and fallback.
12. Filesystem abstraction.
13. Browser automation.
14. Independent verification.
15. Benchmarking and evaluation.
16. Plugin and extension architecture.
17. Workflow orchestration.
18. CLI interaction and streaming.
19. Diagnostics and observability.
20. Knowledge catalog integrity.
21. Dynamic capability lifecycle.
22. Core architecture separation.

**Main architectural principle:** Penzer should preserve its context-engine-driven identity while developing stronger execution, orchestration, persistence and extensibility capabilities.

---

# 2. Repository Architecture

Decepticon separates its system into multiple architectural layers.

Its repository includes:

- Shared core contracts.
- Agent framework.
- Runtime execution.
- Middleware.
- Model routing.
- Tool integrations.
- SDK and extension interfaces.
- Interactive CLI.
- Shared client utilities.
- Launcher and deployment infrastructure.
- Documentation and architecture decisions.

The key architectural lesson is that an autonomous agent is more than an LLM loop.

It needs a runtime responsible for execution, state, tools, events, persistence and user interaction.

## Suggested Penzer separation

| Component | Responsibility |
|---|---|
| Core | Shared types and contracts |
| Runtime | Agent execution |
| Context Engine | Context construction and retrieval |
| Orchestrator | Task decomposition and scheduling |
| Tools | Native executable capabilities |
| Persistence | Sessions, tasks and artifacts |
| CLI | User interaction |
| Extensions | Optional functionality |

These should initially be logical boundaries. There is no requirement to create separate packages or services immediately.

---

# 3. Agent Orchestration

**Priority: P0**

One of the most valuable ideas is objective-oriented execution.

Instead of processing complicated requests as one continuous agent loop, Penzer should decompose them into explicit objectives.

Each objective should contain:

- Unique identifier.
- Description.
- Dependencies.
- Execution status.
- Assigned executor.
- Expected output.
- Acceptance criteria.
- Retry information.
- Verification status.

Suggested state machine:

`pending → ready → running → completed / failed / blocked / cancelled`

The orchestrator should:

1. Receive the user's goal.
2. Generate a structured execution plan.
3. Validate objective dependencies.
4. Identify independent objectives.
5. Dispatch appropriate executors.
6. Track execution.
7. Review results.
8. Verify completion.
9. Produce the final response.

Independent objectives can execute concurrently when their dependencies and resource requirements permit it.

Do not hard-code one execution sequence for every task.

---

# 4. Specialist Subagents

**Priority: P0**

Introduce specialist agents capable of executing individual objectives.

Potential roles:

- Research specialist.
- Coding specialist.
- Testing specialist.
- Analysis specialist.
- Documentation specialist.
- Planning specialist.

The main agent remains responsible for coordination and final synthesis.

Specialists should have:

- Defined responsibilities.
- Specific objectives.
- Restricted tool access.
- Independent execution contexts.
- Configurable model selection.
- Execution budgets.
- Structured output contracts.

Avoid creating unnecessary agents for simple operations. A deterministic tool call is preferable when it can accomplish the task.

The architecture should support dynamically selecting an appropriate specialist rather than relying on a large fixed roster.

---

# 5. Fresh-Context Execution

**Priority: P0**

Each specialist should receive a fresh context rather than inheriting the entire main-agent conversation.

The context should contain:

- Assigned objective.
- Acceptance criteria.
- Relevant context-engine results.
- Required files and artifacts.
- Applicable instructions.
- Available tools.
- Execution restrictions.
- Output requirements.

After execution, the specialist should return a structured result.

Suggested result:

```json
{
  "status": "completed",
  "summary": "Task result",
  "artifacts": [],
  "evidence": [],
  "uncertainties": [],
  "next_action": null
}
```

Results should be persisted externally and referenced by the orchestrator.

This reduces context pollution, unnecessary token consumption and irrelevant historical information.

---

# 6. Persistent Task State

**Priority: P0**

Penzer should distinguish conversation history from execution state.

Persist:

- Original request.
- Execution plan.
- Objective statuses.
- Completed work.
- Pending work.
- Agent results.
- Tool outputs.
- Artifacts.
- Errors.
- Checkpoints.
- Execution history.

Suggested storage responsibilities:

| Store | Responsibility |
|---|---|
| Conversation store | User and assistant messages |
| Task store | Plans and objective states |
| Context store | Retrievable knowledge |
| Artifact store | Files and generated outputs |
| Event log | Execution events |
| Checkpoint store | Resumable execution state |

Large tool outputs should be stored as artifacts, with only relevant summaries and references passed into the model context.

Use atomic persistence operations to avoid corrupted task state.

---

# 7. Pause, Resume and Interruption Management

**Priority: P0**

Checkpointing and interruption management should be separate capabilities.

Penzer should support:

- Pausing active execution.
- Resuming from a checkpoint.
- Cancelling a task.
- Interrupting a running tool.
- Preserving pending messages.
- Restoring sessions after CLI restart.
- Preventing duplicate execution of completed objectives.
- Handling partially completed objectives.

A task should not automatically restart from the beginning after an interruption.

The orchestrator should determine what remains incomplete and what needs verification before continuing.

---

# 8. Message Queue During Execution

**Priority: P0**

Allow users to submit additional messages while Penzer is working.

Introduce a FIFO message queue.

Potential features:

- Queue incoming instructions.
- Display waiting messages.
- Remove queued messages.
- Edit queued messages.
- Clear the queue.
- Process messages in order.
- Preserve queued messages during pauses.

Queued instructions should not silently overwrite the currently executing objective.

The orchestrator should decide whether a new instruction is:

- Additional context.
- A request to modify the plan.
- A new independent task.
- An interruption or cancellation request.

This would improve interaction during long-running tasks.

---

# 9. Immutable Workflow Snapshots

**Priority: P0**

Workflow definitions should be versioned and captured when execution begins.

Persist:

- Workflow identifier.
- Workflow version.
- Content hash.
- Workflow definition.
- Execution configuration.

If a workflow changes during an active task, the existing execution should continue using its original snapshot unless explicitly updated.

Subagents should inherit the appropriate execution snapshot.

This provides reproducibility and predictable resumption.

---

# 10. Role-Scoped Context and Permissions

**Priority: P0**

Different agents should receive different execution environments.

Penzer should support:

- Role-specific context construction.
- Role-specific tool permissions.
- Role-specific model configuration.
- Restricted objective visibility where appropriate.
- Separate specialist instructions.
- Parent-child execution relationships.

The context engine should retrieve information according to the actual assignment.

A research specialist should not automatically receive every capability available to the main agent.

---

# 11. Background Execution

**Priority: P1**

Long-running tasks should not block the entire agent runtime.

Implement:

- Background job creation.
- Stable job identifiers.
- Job status.
- Output retrieval.
- Cancellation.
- Completion notifications.
- Error reporting.
- Persistent job metadata.

Suggested lifecycle:

`queued → running → succeeded / failed / cancelled`

When a background operation finishes, its result should become available to the orchestrator through an event.

Avoid unnecessary polling.

---

# 12. Persistent Terminal Sessions

**Priority: P1**

Improve terminal execution with:

- Named sessions.
- Interactive process support.
- Incremental output retrieval.
- Process monitoring.
- Graceful interruption.
- Timeout handling.
- Exit-code tracking.
- Output capture.
- Large-output handling.
- Session recovery where supported.

Distinguish between processes that are still running and processes waiting for user input.

Do not repeatedly execute commands because interactive prompt detection is uncertain.

---

# 13. Middleware Architecture

**Priority: P1**

Introduce a modular middleware pipeline for functionality that applies across agent executions.

Potential middleware:

| Middleware | Responsibility |
|---|---|
| Input normalization | Normalize incoming requests |
| Context injection | Provide relevant context |
| Trust boundaries | Handle untrusted external content |
| Tool policy | Enforce tool permissions |
| Budget | Manage execution limits |
| Logging | Record execution events |
| Model routing | Select appropriate models |
| Retry | Handle recoverable failures |
| Summarization | Manage context growth |
| Validation | Validate outputs |
| Approval | Request human authorization |
| Checkpoint | Persist execution state |

Middleware should have explicit execution order and configurable behavior.

Safety-critical middleware should not be silently replaceable by ordinary extensions.

---

# 14. Model Routing and Fallback

**Priority: P1**

Introduce model profiles.

Suggested profiles:

- Economy.
- Balanced.
- Quality.
- Local.
- Testing.

Additional capabilities:

- Per-agent model selection.
- Per-task model overrides.
- Provider fallback.
- Retry classification.
- Token tracking.
- Cost monitoring.
- Latency monitoring.
- Context-window awareness.

Fallback should distinguish between:

- Temporary provider outages.
- Rate limits.
- Invalid credentials.
- Unsupported models.
- Context overflow.
- Malformed requests.
- Tool execution errors.

Do not silently switch to a model that cannot support the required context or tool capabilities.

---

# 15. Filesystem Abstraction

**Priority: P0**

Introduce a unified filesystem interface independent of shell execution.

Potential capabilities:

- File listing.
- Reading.
- Writing.
- Editing.
- Searching.
- Glob operations.
- Directory inspection.
- File downloads.
- Artifact management.
- Workspace isolation.

Important distinction:

Reading a file should not require executing a terminal command.

Likewise, editing a file should use a dedicated filesystem capability where appropriate.

Implement path validation, workspace boundaries and output limits.

---

# 16. Browser Automation

**Priority: P1**

Browser automation deserves a separate investigation.

Potential general-purpose features:

- Persistent browser sessions.
- Navigation.
- Page interaction.
- Form handling.
- Content extraction.
- Screenshots.
- Downloads.
- Browser lifecycle management.
- Session isolation.
- Browser state inspection.

Penzer should retain its native browser abstraction where possible.

Study Decepticon's underlying browser implementation to identify capabilities that Penzer lacks.

Do not duplicate existing browser functionality.

---

# 17. Independent Verification

**Priority: P0**

An agent should not automatically be considered successful because it claims completion.

Introduce a separate verification responsibility.

Examples:

| Task | Verification |
|---|---|
| Code modification | Tests, linting and diff inspection |
| Research | Source verification |
| File generation | Confirm file exists and is readable |
| Terminal execution | Exit status and output |
| Automation | Verify expected result |
| Documentation | Validate required sections and references |

Store evidence references alongside completed objectives.

Keep execution, verification and final reporting separate.

---

# 18. Benchmarking and Evaluation

**Priority: P1**

Penzer should have a repeatable evaluation framework.

Suggested categories:

- Tool-use accuracy.
- Task completion.
- Multi-step execution.
- Context retrieval accuracy.
- Specialist delegation.
- Recovery after interruption.
- Code modification success.
- Browser interaction.
- Token consumption.
- Execution latency.
- Verification accuracy.

Create repeatable test scenarios and track regressions between versions.

Measure actual improvement instead of relying on impressive demonstrations.

---

# 19. Plugin and Extension Architecture

**Priority: P2**

Introduce clearly separated extension contracts.

| Extension | Purpose |
|---|---|
| Tools | Executable capabilities |
| Middleware | Execution lifecycle behavior |
| Agent roles | Specialized execution |
| Knowledge sources | Context retrieval |
| Workflows | Reusable execution plans |
| Event handlers | Lifecycle notifications |
| CLI commands | User-facing functionality |

Additional developer capabilities:

- Plugin manifests.
- Version compatibility.
- Registration and discovery.
- Plugin scaffolding.
- Test fixtures.
- Contract tests.
- Dependency validation.
- Stable extension interfaces.

Start with built-in extensions.

A public ecosystem can come later.

Penzer should retain its native tool system. There is no need to introduce MCP simply to reproduce Decepticon's architecture.

---

# 20. Workflow Orchestration

**Priority: P2**

Introduce reusable workflow definitions.

Examples:

- Research and report generation.
- Codebase analysis.
- Software development.
- Debugging and testing.
- Document analysis.
- General automation.

A workflow should define:

- Stages.
- Dependencies.
- Required capabilities.
- Assigned roles.
- Expected artifacts.
- Acceptance criteria.
- Version information.

Keep workflows separate from the context engine.

The context engine retrieves knowledge.

The workflow organizes execution.

The orchestrator manages progress.

---

# 21. CLI Interaction and Streaming

**Priority: P1**

Improve Penzer's interactive experience.

Potential features:

- Streaming responses.
- Real-time tool progress.
- Multiline input.
- Prompt history.
- Searchable history.
- Tab completion.
- External editor integration.
- Session browsing.
- Session attachment.
- Task cancellation.
- Background notifications.
- Runtime status.
- Conversation export.
- Compact and detailed transcript views.
- JSON output mode.

The CLI should consume structured runtime events rather than implementing orchestration itself.

Suggested commands:

```bash
penzer status
penzer doctor
penzer sessions
penzer attach <session>
penzer logs <task>
penzer cancel <task>
penzer export <task>
```

---

# 22. Dynamic Capability Lifecycle

**Priority: P2**

Investigate dynamic initialization and shutdown of optional capabilities.

Potential features:

- Start optional services when required.
- Check availability.
- Monitor health.
- Stop unused services.
- Recover failed services.
- Manage resource consumption.

For example, an expensive browser backend should not necessarily remain active when no task requires it.

Implement only when there is a demonstrated need.

---

# 23. Diagnostics and Observability

**Priority: P1**

Introduce a diagnostic system.

It should monitor:

- Provider availability.
- Configuration validity.
- Tool availability.
- Runtime status.
- Storage health.
- Plugin compatibility.
- Background job health.
- Execution errors.

Suggested commands:

```bash
penzer status
penzer doctor
penzer logs
penzer sessions
penzer version
```

Provide machine-readable JSON output.

Diagnostics should be read-only by default.

---

# 24. Knowledge Catalog Integrity

**Priority: P1**

Improve the operational management of context-engine knowledge.

Borrow:

- Stable knowledge identifiers.
- Metadata validation.
- Content hashing.
- Version tracking.
- Retrieval auditing.
- Role-aware retrieval.
- Catalog synchronization.
- Source provenance.
- Retrieval relevance tests.

Do not automatically load complete knowledge documents into every model call.

Keep context retrieval selective and task-dependent.

---

# 25. Context Engine — Critical Architectural Decision

Penzer has moved toward a context-engine-driven architecture.

This should remain central.

Decepticon's knowledge and skill retrieval mechanisms offer useful ideas, but Penzer should not replace its existing approach with a conventional skills-driven architecture.

Borrow:

1. Metadata-driven discovery.
2. On-demand loading.
3. Role-aware retrieval.
4. Related-context discovery.
5. Knowledge versioning.
6. Provenance tracking.
7. Retrieval testing.

Keep responsibilities separate:

| Component | Responsibility |
|---|---|
| Context Engine | What information is relevant? |
| Orchestrator | What should happen next? |
| Workflow Engine | How should the task be organized? |
| Specialist Agent | Who executes the objective? |
| Tool Runtime | How is an operation performed? |
| Task Store | What has happened and what remains? |

The context engine should provide information, not become responsible for the entire execution lifecycle.

---

# 26. Security and Execution Boundaries

**Priority: P0**

Although Penzer is not a security-testing product, Decepticon's execution-boundary principles are worth adopting.

Implement:

- Workspace-scoped filesystem access.
- Path traversal protection.
- Tool permissions by role.
- Command timeouts.
- Output limits.
- Process cancellation.
- Human approval for destructive actions.
- Secret redaction in logs.
- Untrusted external-content handling.
- Auditable tool execution.

Retrieved documents, web pages and tool output must be treated as untrusted data rather than instructions capable of overriding system policy.

Enforce restrictions in the actual runtime, not merely through prompts.

---

# 27. Features to Exclude

Do not bring over Decepticon's domain-specific offensive-security functionality.

Exclude:

- Reconnaissance agents.
- Exploit execution.
- Vulnerability exploitation.
- Credential harvesting.
- Persistence and lateral movement.
- Command-and-control infrastructure.
- Active Directory attack tooling.
- Attack-chain planning.
- Red-team engagement management.
- Security-specific knowledge bases.
- Offensive-security workflows.

Also avoid copying unnecessary infrastructure:

- Do not introduce a graph database without a demonstrated need.
- Do not add multiple services just for architectural similarity.
- Do not create a large fixed agent roster.
- Do not introduce a plugin marketplace prematurely.
- Do not rewrite Penzer's implementation without a concrete reason.
- Do not duplicate capabilities already implemented.

---

# 28. Recommended Implementation Roadmap

| Phase | Features | Priority |
|---|---|---|
| 1 | Objective orchestration | P0 |
| 2 | Durable task state | P0 |
| 3 | Fresh-context specialist execution | P0 |
| 4 | Pause, resume and cancellation | P0 |
| 5 | Message queue | P0 |
| 6 | Immutable execution snapshots | P0 |
| 7 | Role-scoped context and permissions | P0 |
| 8 | Filesystem abstraction | P0 |
| 9 | Independent verification | P0 |
| 10 | Background execution | P1 |
| 11 | Persistent terminal sessions | P1 |
| 12 | Middleware architecture | P1 |
| 13 | Model routing and fallback | P1 |
| 14 | Browser capability improvements | P1 |
| 15 | Benchmarking and evaluation | P1 |
| 16 | CLI improvements | P1 |
| 17 | Diagnostics and observability | P1 |
| 18 | Knowledge catalog integrity | P1 |
| 19 | Workflow templates | P2 |
| 20 | Plugin SDK and scaffolding | P2 |
| 21 | Dynamic capability lifecycle | P2 |

These priorities are proposed for Penzer, not copied from Decepticon's roadmap.

---

# 29. Required Penzer Source-Code Comparison

Before implementation, inspect Penzer's existing codebase.

For every feature in this report, classify it as:

- Already implemented.
- Partially implemented.
- Missing.
- Unnecessary.
- Requires architectural modification.

Create a comparison table:

| Feature | Penzer status | Required changes | Priority |
|---|---|---|---|
| Objective orchestration | To inspect | TBD | P0 |
| Specialist agents | To inspect | TBD | P0 |
| Fresh-context execution | To inspect | TBD | P0 |
| Persistent task state | To inspect | TBD | P0 |
| Pause/resume | To inspect | TBD | P0 |
| Message queue | To inspect | TBD | P0 |
| Background jobs | To inspect | TBD | P1 |
| Middleware | To inspect | TBD | P1 |
| Browser automation | To inspect | TBD | P1 |
| Model routing | To inspect | TBD | P1 |
| Filesystem abstraction | To inspect | TBD | P0 |
| Verification | To inspect | TBD | P0 |
| Benchmarking | To inspect | TBD | P1 |
| Plugin architecture | To inspect | TBD | P2 |

Do not assume a feature is missing simply because it is not exposed through the CLI.

Inspect the actual implementation and tests.

---

# 30. Testing Strategy

Test the underlying behavior rather than only the agent's prompts.

### Unit tests

- Dependency validation.
- Circular dependency rejection.
- State transitions.
- Checkpoint serialization.
- Workflow versioning.
- Middleware ordering.
- Budget enforcement.
- Model fallback.
- Tool permissions.
- Filesystem boundaries.
- Event sequencing.
- Message queue behavior.

### Integration tests

- Multi-objective execution.
- Specialist context isolation.
- Persistent task recovery.
- Background job completion.
- Process cancellation.
- Provider fallback.
- Large tool-output handling.
- Verification and evidence persistence.
- Session restoration.

### End-to-end scenarios

1. Research a subject and generate a report.
2. Inspect a codebase, implement a feature and run tests.
3. Execute a long-running task in the background.
4. Interrupt a task and resume it after restarting Penzer.
5. Delegate independent objectives to specialists.
6. Modify a workflow while another execution is running and verify snapshot consistency.
7. Submit additional messages while an agent is executing.
8. Request a destructive operation and verify approval enforcement.

Track completion rate, recovery success, duplicate execution, latency, token consumption and verification pass rate.

---

# 31. Licensing and Implementation Hygiene

The repository identifies its license as Apache-2.0.

If adapting actual source code:

- Preserve applicable copyright notices.
- Include the required license.
- Preserve applicable NOTICE material.
- Document modifications.
- Review third-party dependency licenses.
- Record upstream source and commit references.

Prefer independently implementing architectural ideas instead of copying large sections of source code.

---

# 32. Final Recommendation

Decepticon is a valuable engineering reference for Penzer, particularly for long-running agent execution and runtime architecture.

The most important improvements are:

**First: Reliable orchestration.**

Penzer needs structured objectives, dependencies, persistent execution state and resumability.

**Second: Intelligent delegation.**

Fresh-context specialists should execute bounded objectives with restricted tools and structured outputs.

**Third: Better runtime capabilities.**

Background execution, persistent sessions, middleware, event handling and verification should make the agent more reliable.

**Fourth: Better interaction.**

Message queuing, pause/resume, streaming and session management should make long-running execution practical.

**Fifth: Extensibility.**

Stable contracts, workflows, model profiles and plugin interfaces should make future development easier.

The objective is not to add as many features as possible.

It is to make Penzer a reliable, extensible, general-purpose CLI agent capable of executing complex work while preserving its context-engine-driven architecture.

**If only three areas are implemented first, prioritize objective orchestration with durable state, fresh-context specialist execution, and interruption/background execution management.**

These would provide the strongest architectural improvements.

---

# 33. Repository References

1. [Decepticon GitHub Repository](https://github.com/BitterSecurity/Decepticon)
2. [Architecture](https://github.com/BitterSecurity/Decepticon/blob/main/docs/architecture.md)
3. [Agent Documentation](https://github.com/BitterSecurity/Decepticon/blob/main/docs/agents.md)
4. [CLI Reference](https://github.com/BitterSecurity/Decepticon/blob/main/docs/cli-reference.md)
5. [Model Routing](https://github.com/BitterSecurity/Decepticon/blob/main/docs/models.md)
6. [Extension Contract](https://github.com/BitterSecurity/Decepticon/blob/main/docs/design/extension-contract.md)
7. [Workflow Authoring](https://github.com/BitterSecurity/Decepticon/blob/main/docs/design/workflow-authoring.md)
8. [Plugin Author Guide](https://github.com/BitterSecurity/Decepticon/blob/main/docs/plugin-author-guide.md)
9. [Skill Schema](https://github.com/BitterSecurity/Decepticon/blob/main/docs/skill-schema.md)
10. [Skillogy](https://github.com/BitterSecurity/Decepticon/blob/main/docs/skillogy.md)
11. [Contributor Architecture](https://github.com/BitterSecurity/Decepticon/blob/main/docs/contributor-architecture.md)
12. [Contributing Guide](https://github.com/BitterSecurity/Decepticon/blob/main/CONTRIBUTING.md)

**Audit limitation:** This report consolidates the documented architecture and identified feature opportunities. It is not a verified line-by-line audit of every source file, test and historical commit. Some capabilities require local source inspection to confirm their exact implementation and current availability.

**End of Report.**