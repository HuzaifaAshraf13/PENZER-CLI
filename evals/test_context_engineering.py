import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agent.agent import PenzerAgent
import agent.agent as agent_module
from agent.penzermodule.context import (
    ContextBudgetExceeded,
    ContextState,
    build_messages,
    estimate_tokens,
    get_context_window,
    reconstruct_context,
    trim_history,
)
from agent.penzermodule import execution
from session.memory import append_observation, get_observation


class ContextEngineeringTests(unittest.TestCase):
    def test_model_context_limits_and_fallback_tokens(self):
        self.assertGreater(get_context_window("claude-sonnet"), 128_000)
        self.assertEqual(get_context_window("unknown-model"), 128_000)
        self.assertGreater(estimate_tokens("one two three"), 0)
        self.assertEqual(get_context_window("gemini-pro"), 128_000)
        with patch.dict(os.environ, {"PENZER_CONTEXT_WINDOW": "9999999"}):
            self.assertEqual(get_context_window("gpt-4o"), 128_000)
            self.assertEqual(get_context_window("custom-local-model"), 9_999_999)

    def test_unknown_model_uses_default_window_for_simple_request(self):
        class Agent:
            _goal = "what is my ip"
            _system_prompt = "Use available tools and answer from observed results."
            _resume_state = {}
            _context_state = ContextState(objective=_goal)
            _context_memory_cache = {}
            _context_retrieval_count = 0
            _context_cached_memory_retrievals = 0
            llm = SimpleNamespace(provider="openai_compatible", model_name="custom-model", model=None)
            history = [{"role": "user", "content": _goal}]

            def _get_context_memory(self):
                return ""

        agent = Agent()
        messages = build_messages(agent, 0)
        self.assertTrue(messages)
        self.assertEqual(agent._context_metrics["context_window"], 128_000)

    def test_public_ip_request_uses_browser_lookup_and_skips_ambiguous_model_answer(self):
        class FakeLLM:
            model_name = "gpt-4o"
            provider = "openai"
            token_estimate = 0

        with (
            patch.object(agent_module, "LLM", FakeLLM),
            patch.object(agent_module, "remember_user_facts"),
            patch.object(agent_module, "set_execution_state"),
        ):
            agent = PenzerAgent()
        agent._goal = "what is my ip"
        agent._context_state.objective = agent._goal
        agent._get_context_memory = lambda: ""
        agent._persist_resume_snapshot = lambda: None
        agent._persist_all = lambda: None
        agent._flush_steps = lambda: None
        agent._record_step = lambda *_args, **_kwargs: None
        agent._update_working_memory = lambda *_args, **_kwargs: None
        agent._finalize = AsyncMock(side_effect=lambda _goal, result: result)
        browser_result = '{"status":"success","data":{"text":"8.8.8.8"}}'

        with (
            patch.object(
                execution,
                "run_speculative",
                new=AsyncMock(return_value=[(browser_result, 0.01)]),
            ),
            patch.object(agent_module, "append_event"),
            patch.object(
                agent_module,
                "append_observation",
                return_value={"timestamp": "now", "id": "public-ip-lookup"},
            ),
        ):
            result = asyncio.run(agent._run_with_memory_scope("what is my ip"))

        self.assertEqual(result, "Your public IP address is 8.8.8.8.")
        self.assertEqual(agent._trace[0]["tool"], "browser")
        self.assertEqual(agent._trace[0]["args"]["url"], "https://api.ipify.org")
        agent._finalize.assert_awaited_once()

    def test_generic_done_after_tools_is_not_accepted_as_final_answer(self):
        class FakeLLM:
            model_name = "gpt-4o"
            provider = "openai"
            token_estimate = 0

        with patch.object(agent_module, "LLM", FakeLLM):
            agent = PenzerAgent()
        agent._goal = "what is my ip"
        agent._trace = [{"tool": "browser", "success": True}]

        result, empty = agent._handle_empty_calls("Done.", 0)

        self.assertIsNone(result)
        self.assertEqual(empty, 1)
        self.assertIn("not a user-facing answer", agent.history[-1]["content"])

    def test_ip_extraction_rejects_private_and_invalid_addresses(self):
        class FakeLLM:
            model_name = "gpt-4o"
            provider = "openai"
            token_estimate = 0

        with patch.object(agent_module, "LLM", FakeLLM):
            agent = PenzerAgent()

        self.assertIsNone(agent._extract_ip_answer("what is my ip", "192.168.1.10"))
        self.assertIsNone(agent._extract_ip_answer("what is my ip", "999.999.999.999"))

    def test_build_messages_preserves_goal_and_recent_messages(self):
        class Agent:
            _goal = "Original objective"
            _system_prompt = "Stable system instructions."
            _resume_state = {"next_action": "Inspect the result"}
            _context_state = ContextState(objective=_goal)
            _context_memory_cache = {}
            _context_retrieval_count = 0
            _context_cached_memory_retrievals = 0
            llm = SimpleNamespace(provider="unknown", model_name="gpt-4o", model=None)

            def _get_context_memory(self):
                return ""

            history = [
                {"role": "user", "content": "Original objective"},
                {"role": "assistant", "content": "Old analysis"},
                {"role": "tool", "content": "recent tool observation"},
            ]

        messages = build_messages(Agent(), 3)
        self.assertTrue(messages)
        self.assertEqual(messages[0]["content"], "Original objective")
        self.assertIn("recent tool observation", [item["content"] for item in messages])

    def test_context_state_round_trips_checkpoint(self):
        state = ContextState(
            objective="Complete refactor",
            status="in_progress",
            completed_actions=["removed skill matcher"],
            observations=["tool registry available"],
            decisions=["use direct tools"],
            unresolved=["add recovery tests"],
            pending_actions=["run test suite"],
            relevant_files=["agent/agent.py"],
        )
        restored = ContextState.from_checkpoint(state.checkpoint())
        self.assertEqual(restored.objective, "Complete refactor")
        self.assertEqual(restored.completed_actions, ["removed skill matcher"])
        self.assertEqual(restored.relevant_files, ["agent/agent.py"])

    def test_checkpoint_retains_constraints_decisions_and_errors(self):
        state = ContextState(
            objective="Recover task",
            constraints=["Do not modify generated files"],
            decisions=["Keep the tool protocol unchanged"],
            errors=["Unit check failed: missing module"],
            pending_actions=["Retry with the project environment"],
            observation_records=[{"execution_id": "run-1:tool-2", "tool": "terminal"}],
        )
        restored = ContextState.from_checkpoint(state.checkpoint())
        self.assertEqual(restored.constraints, state.constraints)
        self.assertEqual(restored.decisions, state.decisions)
        self.assertEqual(restored.errors, state.errors)
        self.assertEqual(restored.pending_actions, state.pending_actions)
        self.assertEqual(restored.observation_records, state.observation_records)

    def test_checkpoint_preserves_early_and_recent_critical_decisions(self):
        state = ContextState(
            objective="Complete the migration",
            decisions=[f"Decision {index}" for index in range(40)],
        )
        restored = ContextState.from_checkpoint(state.checkpoint())
        self.assertIn("Decision 0", restored.decisions)
        self.assertIn("Decision 39", restored.decisions)
        self.assertNotIn("Decision 10", restored.decisions)

    def test_relevance_selection_keeps_old_decision_and_excludes_irrelevant_messages(self):
        state = ContextState(
            objective="Update context compiler",
            decisions=["Decision: keep original objective and preserve failed test details."],
        )

        class Agent:
            _goal = "Update context compiler"
            _system_prompt = "A stable short constitution."
            _resume_state = {"next_action": "validate context compiler"}
            _context_state = state
            llm = SimpleNamespace(provider="unknown", model_name="gpt-4o", model=None)
            history = [
                {"role": "user", "content": _goal},
                {"role": "assistant", "content": "Decision: preserve failed test details while updating context compiler."},
                *[
                    {"role": "assistant", "content": f"Unrelated chatter {i}: " + ("z" * 100)}
                    for i in range(60)
                ],
            ]

            def _get_context_memory(self):
                return ""

        with patch.dict(os.environ, {"PENZER_CONTEXT_WINDOW": "2048", "PENZER_OUTPUT_RESERVE": "512"}):
            agent = Agent()
            messages = build_messages(agent, 5)
        content = "\n".join(item["content"] for item in messages)
        self.assertIn("Decision: keep original objective", content)
        self.assertNotIn("Unrelated chatter 0:", content)
        self.assertLessEqual(
            agent._context_metrics["projected_occupancy"],
            agent._context_metrics["context_window"],
        )

    def test_large_tool_observation_is_excerpted_and_has_retrieval_reference(self):
        state = ContextState(
            objective="Find the compiler error",
            observation_records=[{
                "execution_id": "run-1:compile",
                "tool": "terminal",
                "status": "failed",
                "persistence_id": "run-1:compile",
            }],
            errors=["terminal: ModuleNotFoundError: " + ("details " * 20)],
        )

        class Agent:
            _goal = "Find the compiler error"
            _system_prompt = "Short system prompt."
            _resume_state = {"next_action": "inspect compiler failure"}
            _context_state = state
            llm = SimpleNamespace(provider="unknown", model_name="gpt-4o", model=None)
            history = [
                {"role": "user", "content": _goal},
                {"role": "assistant", "content": '{"tools":[{"tool":"terminal","args":{"command":"compile"}}]}'},
                {"role": "tool", "content": "ModuleNotFoundError: " + ("technical detail " * 500)},
            ]

            def _get_context_memory(self):
                return ""

        with patch.dict(os.environ, {"PENZER_CONTEXT_WINDOW": "2048", "PENZER_OUTPUT_RESERVE": "512"}):
            agent = Agent()
            messages = build_messages(agent, 2)
        content = "\n".join(item["content"] for item in messages)
        self.assertIn("observation excerpt", content)
        self.assertIn("run-1:compile", content)
        self.assertGreater(agent._context_metrics["truncation_events"], 0)
        self.assertLessEqual(
            agent._context_metrics["projected_occupancy"],
            agent._context_metrics["context_window"],
        )

    def test_compaction_fallback_retains_decisions_errors_and_recent_history(self):
        class FakeLLM:
            model_name = "gpt-4o"
            provider = "unknown"

            async def chat(self, **_kwargs):
                raise RuntimeError("offline summarizer")

        objective = "Finish the diagnostic and retain recovery context"

        class Agent:
            _goal = objective
            _history_version = 0
            _trimming = False
            _trim_failures = 0
            _context_compaction_count = 0
            _context_state = ContextState(
                objective=objective,
                decisions=["Decision: keep the original tool protocol"],
                errors=["terminal: ModuleNotFoundError in the first check"],
                pending_actions=["Run the corrected diagnostic"],
            )
            llm = FakeLLM()
            history = [
                {"role": "user", "content": objective},
                {"role": "assistant", "content": "Decision: keep the original tool protocol"},
                {"role": "assistant", "content": "Error: first check raised ModuleNotFoundError"},
                *[
                    {"role": "assistant", "content": f"Unrelated detail {index}: " + ("x" * 1000)}
                    for index in range(60)
                ],
            ]

            def _record_step(self, *_args, **_kwargs):
                pass

        with patch.dict(os.environ, {"PENZER_CONTEXT_WINDOW": "2048"}):
            agent = Agent()
            asyncio.run(trim_history(agent))
        compacted = "\n".join(str(message["content"]) for message in agent.history)
        self.assertIn("Decision: keep the original tool protocol", compacted)
        self.assertIn("ModuleNotFoundError", compacted)
        self.assertIn("Unrelated detail 59", compacted)
        self.assertEqual(agent._context_compaction_count, 1)

    def test_oversized_fixed_prompt_fails_before_request(self):
        class Agent:
            _goal = "task"
            _system_prompt = "x" * 1800
            _resume_state = {}
            _context_state = ContextState(objective="task")
            llm = SimpleNamespace(provider="unknown", model_name="gpt-4o", model=None)
            history = [{"role": "user", "content": "task"}]

            def _get_context_memory(self):
                return ""

        with patch.dict(os.environ, {"PENZER_CONTEXT_WINDOW": "2048", "PENZER_OUTPUT_RESERVE": "1024"}):
            with self.assertRaises(ContextBudgetExceeded):
                build_messages(Agent(), 0)

    def test_agent_snapshot_reconstructs_long_running_task_context(self):
        class FakeLLM:
            model_name = "gpt-4o"
            provider = "unknown"
            token_estimate = 0

        checkpoint = ContextState(
            objective="Inspect files, fix the diagnostic, and verify it",
            constraints=["Do not change public tool interfaces"],
            completed_actions=["Read config.py", "Read agent/config.py"],
            decisions=["Keep the existing tool protocol"],
            important_observations=["terminal: first check exposed a missing module"],
            errors=["ModuleNotFoundError in the first test run"],
            pending_actions=["Retry with the project environment", "Verify the replay result"],
            relevant_files=["config.py", "agent/config.py"],
            last_execution_state={"next_action": "retry the test"},
        ).checkpoint()
        snapshot = {
            "goal": checkpoint["objective"],
            "run_id": "resume-test",
            "iteration": 12,
            "history": [{"role": "user", "content": checkpoint["objective"]}],
            "trace": [],
            "resume_state": checkpoint["last_execution_state"],
            "context_state": checkpoint,
        }
        with patch.object(agent_module, "LLM", FakeLLM), patch.object(
            agent_module, "set_execution_state"
        ):
            agent = PenzerAgent()
        agent._restore_snapshot(snapshot)
        agent._get_context_memory = lambda: ""
        messages = build_messages(agent, 13)
        compiled = "\n".join(message["content"] for message in messages)
        for expected in (
            "Do not change public tool interfaces",
            "Read config.py",
            "Keep the existing tool protocol",
            "ModuleNotFoundError",
            "Retry with the project environment",
            "agent/config.py",
        ):
            self.assertIn(expected, compiled)
        self.assertEqual(agent._context_state.objective, checkpoint["objective"])

    def test_resume_uses_checkpoint_after_malformed_snapshot_and_deduplicates_observations(self):
        class FakeLLM:
            model_name = "gpt-4o"
            provider = "unknown"
            token_estimate = 0

        context_state = ContextState(
            objective="Inspect files, fix the diagnostic, then verify",
            constraints=["Keep the tool protocol unchanged"],
            decisions=["Retry only after reading the budget"],
            errors=["terminal: MISSING_DEPENDENCY: ModuleNotFoundError: optional module missing"],
            important_observations=["file_editor: config showed the configured context window"],
            pending_actions=["Run the corrected diagnostic"],
            last_execution_state={"next_action": "run the corrected diagnostic"},
        ).checkpoint()
        checkpoint = {
            "status": "in_progress",
            "run_id": "interrupted-run",
            "goal": context_state["objective"],
            "iteration": 8,
            "context_state": context_state,
        }
        observations = [{
            "execution_id": "interrupted-run:terminal-1",
            "tool_name": "terminal",
            "status": "failed",
            "result": "ModuleNotFoundError: optional module missing",
        }]

        with tempfile.TemporaryDirectory() as temp_dir:
            malformed_path = os.path.join(temp_dir, "last_run.json")
            with open(malformed_path, "w", encoding="utf-8") as file:
                file.write('{"goal":"","history":[]}')
            with (
                patch.object(agent_module, "LLM", FakeLLM),
                patch.object(agent_module, "LAST_RUN_PATH", Path(malformed_path)),
                patch.object(agent_module, "load_last_run", return_value={"goal": "", "history": []}),
                patch.object(agent_module, "load_checkpoints", return_value=[checkpoint]),
                patch.object(agent_module, "get_observations", return_value=observations),
                patch.object(agent_module, "set_execution_state"),
            ):
                agent = PenzerAgent()
                resume = AsyncMock(return_value="resumed")
                agent._resume_restored_task = resume
                result = asyncio.run(agent.resume_last_task())

        self.assertEqual(result, "resumed")
        resume.assert_awaited_once()
        self.assertEqual(agent._goal, checkpoint["goal"])
        self.assertEqual(agent._context_state.constraints, context_state["constraints"])
        self.assertEqual(agent._context_state.pending_actions, context_state["pending_actions"])
        self.assertEqual(len(agent._context_state.errors), 1)
        self.assertIn("interrupted-run:terminal-1", {
            item["execution_id"] for item in agent._context_state.observation_records
        })

    def test_reconstruct_context_uses_agent_state_as_fallback(self):
        class Agent:
            _goal = "recover interrupted task"
            _resume_state = {"next_action": "continue"}
            _trace = [{"result": "first action succeeded"}]

        state = reconstruct_context(Agent())
        self.assertEqual(state.objective, "recover interrupted task")
        self.assertEqual(state.last_execution_state["next_action"], "continue")

    def test_corrupt_checkpoint_falls_back_to_agent_state(self):
        class Agent:
            _goal = "recover interrupted task"
            _resume_state = {"next_action": "continue"}
            _trace = [{"result": "first action succeeded"}]

        state = reconstruct_context(Agent(), "corrupt")
        self.assertEqual(state.objective, "recover interrupted task")

    def test_duplicate_history_entries_are_removed(self):
        class Agent:
            _goal = "Build the project"
            _system_prompt = "Short constitution."
            _resume_state = {}
            _context_state = ContextState(objective=_goal)
            llm = SimpleNamespace(provider="unknown", model_name="gpt-4o", model=None)
            history = [
                {"role": "user", "content": _goal},
                {"role": "assistant", "content": "Build the project"},
            ]

            def _get_context_memory(self):
                return ""

        messages = build_messages(Agent(), 2)
        contents = [item["content"] for item in messages]
        self.assertEqual(len(contents), len(set(contents)))


if __name__ == "__main__":
    unittest.main()
