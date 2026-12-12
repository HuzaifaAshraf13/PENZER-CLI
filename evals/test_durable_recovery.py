import asyncio
from contextlib import ExitStack, contextmanager
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent.agent import PenzerAgent
import agent.agent as agent_module
from agent.penzermodule import execution, loop
from agent.penzermodule.context import ContextState
from session import events
from session import memory_storage
from session.memory import append_observation


class _FakeLLM:
    model_name = "gpt-4o"
    provider = "openai"
    token_estimate = 0
    call_count = 0
    model = SimpleNamespace(last_usage=None, close=AsyncMock())


class DurableRecoveryTests(unittest.TestCase):
    def _agent(self):
        with (
            patch.object(agent_module, "LLM", _FakeLLM),
            patch.object(agent_module, "load_history", return_value=[]),
        ):
            return PenzerAgent()

    @staticmethod
    def _snapshot(status="in_progress"):
        goal = "Inspect the service config, diagnose the failure, and verify the fix"
        state = ContextState(
            objective=goal,
            status=status,
            completed_actions=["Read service config"],
            pending_actions=["Run the corrected diagnostic"],
            errors=["Initial test failed: missing optional module"],
            important_observations=["file_editor: service config uses the local profile"],
            last_execution_state={
                "current_step": "Read service config",
                "next_action": "Run the corrected diagnostic",
                "completed_steps": ["Read service config"],
                "blocked_steps": [],
            },
        )
        return {
            "goal": goal,
            "run_id": "durable-recovery-test",
            "iteration": 2,
            "history": [{"role": "user", "content": goal}],
            "trace": [],
            "resume_state": state.last_execution_state,
            "context_state": state.checkpoint(),
            "done": False,
            "failed": status == "failed",
            "status": status,
        }

    @contextmanager
    def _isolated_storage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / ".penzer"
            memory_dir = root / "memory"
            shared_dir = Path(temp_dir) / "shared"
            values = {
                "STORAGE_DIR": root,
                "STORAGE_FILE": root / "session.json",
                "MEMORY_DIR": memory_dir,
                "MEMORY_FILES": {
                    section: memory_dir / f"{section}.json"
                    for section in memory_storage._fresh()
                },
                "OBSERVATION_LOG_PATH": memory_dir / "observations.jsonl",
                "LAST_RUN_PATH": root / "last_run.json",
                "_LOCK_FILE_PATH": root / ".memory.lock",
                "SHARED_STORAGE_DIR": shared_dir,
                "SHARED_MEMORY_DIR": shared_dir / "memory",
                "SHARED_LOCK_FILE_PATH": shared_dir / ".shared-memory.lock",
                "_cache_state": {"data": None, "mtime": None},
            }
            with ExitStack() as stack:
                for name, value in values.items():
                    stack.enter_context(patch.object(memory_storage, name, value))
                stack.enter_context(patch.object(events, "EVENTS_PATH", root / "events.jsonl"))
                yield

    def test_task_status_query_reads_durable_progress_without_running_tools(self):
        agent = self._agent()
        snapshot = self._snapshot()
        with (
            patch.object(agent_module, "load_last_run", return_value=snapshot),
            patch.object(agent_module, "save_history"),
        ):
            answer = asyncio.run(agent.run("What were we working on?"))

        self.assertIn(snapshot["goal"], answer)
        self.assertIn("Status: interrupted", answer)
        self.assertIn("Read service config", answer)
        self.assertIn("Run the corrected diagnostic", answer)
        self.assertEqual(agent._trace, [])
        self.assertEqual(agent.llm.call_count, 0)

    def test_corrupt_snapshot_recovers_from_checkpoint_and_history(self):
        agent = self._agent()
        checkpoint = {
            "goal": "Inspect the service config, diagnose the failure, and verify the fix",
            "run_id": "durable-recovery-test",
            "iteration": 2,
            "status": "interrupted",
            "context_state": self._snapshot()["context_state"],
        }
        history = [
            {"role": "user", "content": checkpoint["goal"]},
            {"role": "tool", "content": "The original diagnostic failed because a module was missing."},
        ]
        with (
            patch.object(agent_module, "load_last_run", return_value=None),
            patch.object(agent_module, "load_checkpoints", return_value=[checkpoint]),
            patch.object(agent_module, "load_history", return_value=history),
            patch.object(agent_module, "get_observations", return_value=[]),
            patch.object(agent_module, "completed_tool_calls", return_value=[]),
            patch.object(agent_module, "pending_tool_calls", return_value=[]),
            patch.object(agent_module, "set_execution_state"),
        ):
            agent._resume_restored_task = AsyncMock(return_value="resumed")
            answer = asyncio.run(agent.resume_last_task("continue the previous task"))

        self.assertEqual(answer, "resumed")
        self.assertEqual(agent._goal, checkpoint["goal"])
        self.assertEqual(agent._context_state.completed_actions, ["Read service config"])
        self.assertEqual(agent._context_state.pending_actions, ["Run the corrected diagnostic"])
        self.assertEqual(agent.history[-1]["content"], "continue the previous task")

    def test_persisted_task_and_tool_result_survive_agent_recreation(self):
        with self._isolated_storage(), patch.object(agent_module, "LLM", _FakeLLM):
            first = PenzerAgent()
            first._goal = "Inspect the service config and verify the diagnostic"
            first._run_id = "restart-round-trip"
            first._history_version = 3
            first.history = [
                {"role": "user", "content": first._goal},
                {"role": "assistant", "content": "Read the service config before testing."},
            ]
            first._resume_state = {
                "current_step": "Read service config",
                "next_action": "Run the corrected diagnostic",
                "completed_steps": ["Read service config"],
                "blocked_steps": [],
            }
            first._context_state = ContextState(
                objective=first._goal,
                completed_actions=["Read service config"],
                pending_actions=["Run the corrected diagnostic"],
            )
            first._flush_steps = Mock()
            first._persist_all()

            call_args = {"command": "printf diagnostic"}
            execution_id = "restart-round-trip:1:0:terminal-1"
            fingerprint = events.tool_call_fingerprint("terminal", call_args)
            events.append_event("tool_started", "restart-round-trip", {
                "idempotency_key": "1:0:terminal-1",
                "tool_name": "terminal",
                "tool_input": call_args,
                "tool_fingerprint": fingerprint,
            })
            append_observation(
                run_id="restart-round-trip",
                execution_id=execution_id,
                tool_name="terminal",
                status="ok",
                result='{"status":"success","data":{"stdout":"diagnostic"}}',
                args=call_args,
                task=first._goal,
            )
            self.assertNotEqual(
                first.get_latest_task_record()["status"],
                "awaiting_user_input",
            )
            events.append_event("tool_finished", "restart-round-trip", {
                "idempotency_key": "1:0:terminal-1",
                "tool_name": "terminal",
            })

            second = PenzerAgent()
            second._resume_restored_task = AsyncMock(return_value="continued")
            answer = asyncio.run(second.resume_last_task("continue the previous task"))

        self.assertEqual(answer, "continued")
        self.assertEqual(second._goal, first._goal)
        self.assertEqual(second.history[0]["content"], first._goal)
        self.assertIn("Read service config", second._context_state.completed_actions)
        self.assertTrue(any(
            "printf diagnostic" in action
            for action in second._context_state.completed_actions
        ))
        self.assertIn(fingerprint, second._recovered_tool_calls)
        self.assertEqual(second._recovered_tool_results[fingerprint]["result"],
                         '{"status":"success","data":{"stdout":"diagnostic"}}')

    def test_uncertain_started_tool_pauses_recovery_instead_of_replaying(self):
        agent = self._agent()
        snapshot = self._snapshot()
        pending = [{
            "idempotency_key": "2:0:terminal-1",
            "tool_name": "terminal",
            "tool_input": {"command": "run diagnostic"},
        }]
        with (
            patch.object(agent_module, "load_last_run", return_value=snapshot),
            patch.object(agent_module, "get_observations", return_value=[]),
            patch.object(agent_module, "completed_tool_calls", return_value=[]),
            patch.object(agent_module, "pending_tool_calls", return_value=pending),
            patch.object(agent_module, "set_execution_state"),
        ):
            agent._persist_all = Mock()
            agent._resume_restored_task = AsyncMock(return_value="should not run")
            answer = asyncio.run(agent.resume_last_task("continue the previous task"))

        self.assertIn("I did not repeat it (terminal)", answer)
        self.assertEqual(agent._context_state.status, "awaiting_user_input")
        agent._persist_all.assert_called_once()
        agent._resume_restored_task.assert_not_awaited()

    def test_recovered_completed_tool_call_is_not_dispatched_again(self):
        agent = self._agent()
        fingerprint = events.tool_call_fingerprint(
            "terminal", {"command": "run diagnostic"}
        )
        agent._goal = "Continue the diagnostic task"
        agent._tools_allowed = True
        agent._recovered_tool_calls = {fingerprint}
        agent._recovered_tool_results = {
            fingerprint: {
                "tool_name": "terminal",
                "args": {"command": "run diagnostic"},
                "status": "ok",
                "result": "diagnostic passed",
            }
        }
        agent._check_stop_conditions = lambda _iteration: None
        agent._pre_iteration_tasks = AsyncMock()
        agent._llm_with_retry = AsyncMock(side_effect=[
            {"content": "", "tool_calls": [{
                "id": "terminal-1",
                "name": "terminal",
                "arguments": {"command": "run diagnostic"},
            }]},
            {"content": "The diagnostic already passed.", "tool_calls": []},
        ])
        with patch.object(execution, "run_speculative", new=AsyncMock()) as run_tools:
            answer = asyncio.run(loop.run_loop(agent))

        self.assertEqual(answer, "The diagnostic already passed.")
        run_tools.assert_not_awaited()
        self.assertIn(
            "Recovered the prior terminal result",
            "\n".join(str(item["content"]) for item in agent.history),
        )

    def test_completed_checkpoint_is_reported_and_not_resumed(self):
        agent = self._agent()
        checkpoint = {
            **self._snapshot(status="completed"),
            "status": "completed",
        }
        with (
            patch.object(agent_module, "load_last_run", return_value=None),
            patch.object(agent_module, "load_checkpoints", return_value=[checkpoint]),
        ):
            self.assertIn("Status: completed", agent.get_task_recovery_summary())
            self.assertEqual(
                asyncio.run(agent.resume_last_task()),
                "No interrupted task to resume.",
            )

    def test_explicit_resume_retries_failed_task_without_losing_failure_history(self):
        agent = self._agent()
        snapshot = self._snapshot(status="failed")

        async def verify_resume_state():
            self.assertFalse(agent._failed)
            self.assertEqual(agent._context_state.status, "in_progress")
            self.assertEqual(agent._belief["goal_progress"], "in_progress")
            return "resumed"

        with (
            patch.object(agent_module, "load_last_run", return_value=snapshot),
            patch.object(agent_module, "get_observations", return_value=[]),
            patch.object(agent_module, "completed_tool_calls", return_value=[]),
            patch.object(agent_module, "pending_tool_calls", return_value=[]),
            patch.object(agent_module, "set_execution_state"),
        ):
            agent._resume_restored_task = AsyncMock(side_effect=verify_resume_state)
            answer = asyncio.run(agent.resume_last_task("continue the previous task"))

        self.assertEqual(answer, "resumed")
        self.assertIn("Initial test failed: missing optional module", agent._context_state.errors)

    def test_each_persist_transition_saves_history_checkpoint_and_snapshot_status(self):
        agent = self._agent()
        agent._goal = "Persist a recoverable task"
        agent.history = [{"role": "user", "content": agent._goal}]
        agent._done = True
        with (
            patch.object(agent_module, "save_history") as save_history,
            patch.object(agent_module, "add_checkpoint") as add_checkpoint,
            patch.object(agent_module, "save_last_run") as save_last_run,
            patch.object(agent_module, "set_execution_state"),
        ):
            agent._flush_steps = Mock()
            agent._persist_all()

        save_history.assert_called_once_with(agent.history)
        self.assertEqual(add_checkpoint.call_args.args[0]["status"], "completed")
        self.assertEqual(save_last_run.call_args.args[0]["status"], "completed")
        self.assertIn("history_reference", add_checkpoint.call_args.args[0])

    def test_event_journal_distinguishes_completed_and_uncertain_calls(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "events.jsonl"
            with patch.object(events, "EVENTS_PATH", path):
                events.append_event("tool_started", "run-1", {
                    "idempotency_key": "1:0:call-1",
                    "tool_name": "terminal",
                    "tool_input": {"command": "first"},
                })
                events.append_event("tool_finished", "run-1", {
                    "idempotency_key": "1:0:call-1",
                    "tool_name": "terminal",
                })
                events.append_event("tool_started", "run-1", {
                    "idempotency_key": "2:0:call-2",
                    "tool_name": "file_editor",
                    "tool_input": {"action": "write", "filepath": "x"},
                })

                completed = events.completed_tool_calls("run-1")
                pending = events.pending_tool_calls("run-1")

        self.assertEqual(completed[0]["tool_input"]["command"], "first")
        self.assertEqual(pending[0]["tool_name"], "file_editor")


if __name__ == "__main__":
    unittest.main()
