import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agent.agent import PenzerAgent
import agent.agent as agent_module
from agent.penzermodule import execution, intent, loop
from agent.penzermodule.context import ContextState, build_messages


class _FakeLLM:
    model_name = "gpt-4o"
    provider = "openai"
    token_estimate = 0
    call_count = 0
    model = SimpleNamespace(last_usage=None, close=AsyncMock())


class AgentIntentTests(unittest.TestCase):
    def _agent(self):
        with (
            patch.object(agent_module, "LLM", _FakeLLM),
            patch.object(agent_module, "load_history", return_value=[]),
        ):
            return PenzerAgent()

    def test_greeting_and_acknowledgement_are_answered_without_tools_or_llm(self):
        for text, expected in (("hi", "Hi! How can I help?"), ("thanks", "You're welcome!")):
            with patch.object(agent_module, "save_history"):
                agent = self._agent()
                answer = asyncio.run(agent.run(text))
            self.assertEqual(answer, expected)
            self.assertEqual(agent._trace, [])
            self.assertEqual(agent.llm.call_count, 0)
            self.assertEqual(agent.history[-2]["content"], text)
            asyncio.run(agent.llm.model.close())

    def test_intent_gate_allows_explicit_network_scan_and_blocks_context_question(self):
        self.assertTrue(intent.allows_tool_execution("scan my local network"))
        self.assertTrue(intent.allows_tool_execution("Use the terminal tool to inspect the diagnostic"))
        self.assertFalse(intent.allows_tool_execution("what did we discuss earlier?"))
        self.assertFalse(intent.allows_tool_execution("thanks"))

    def test_model_proposed_tool_is_not_dispatched_for_context_question(self):
        agent = self._agent()
        agent._goal = "what did we discuss earlier?"
        agent._tools_allowed = False
        agent._check_stop_conditions = lambda _iteration: None
        agent._pre_iteration_tasks = AsyncMock()
        agent._llm_with_retry = AsyncMock(side_effect=[
            {"content": "", "tool_calls": [{
                "id": "unexpected", "name": "terminal",
                "arguments": {"command": "nmap -sn 192.168.1.0/24"},
            }]},
            {"content": "We compared deployment options.", "tool_calls": []},
        ])
        with patch.object(execution, "run_speculative", new=AsyncMock()) as run_tools:
            answer = asyncio.run(loop.run_loop(agent))

        self.assertEqual(answer, "We compared deployment options.")
        run_tools.assert_not_awaited()
        self.assertEqual(agent._trace, [])

    def test_history_question_compiles_recent_assistant_and_tool_context(self):
        task_state = ContextState(objective="what did we discuss earlier?")

        class Agent:
            _goal = "what did we discuss earlier?"
            _system_prompt = "Answer conversationally."
            _resume_state = {}
            _context_state = task_state
            _context_memory_cache = {}
            llm = SimpleNamespace(provider="openai", model_name="gpt-4o", model=None)
            history = [
                {"role": "user", "content": "Compare the two deployment options"},
                {"role": "assistant", "content": "I will inspect the deployment config."},
                {"role": "tool", "content": "Option A uses a managed service."},
                {"role": "assistant", "content": "Option A is simpler; Option B offers more control."},
                {"role": "user", "content": _goal},
            ]

            def _get_context_memory(self):
                return ""

        compiled = "\n".join(message["content"] for message in build_messages(Agent(), 0))
        self.assertIn("Compare the two deployment options", compiled)
        self.assertIn("Option A uses a managed service", compiled)
        self.assertIn("Option B offers more control", compiled)

    def test_continue_request_restores_the_interrupted_task(self):
        agent = self._agent()
        snapshot = {
            "goal": "Inspect the config and verify the diagnostic",
            "run_id": "resume-intent-test",
            "iteration": 2,
            "history": [{"role": "user", "content": "Inspect the config and verify the diagnostic"}],
            "trace": [],
            "resume_state": {"next_action": "verify the diagnostic"},
            "context_state": ContextState(
                objective="Inspect the config and verify the diagnostic",
                pending_actions=["verify the diagnostic"],
            ).checkpoint(),
            "done": False,
        }
        with (
            patch.object(agent_module, "load_last_run", return_value=snapshot),
            patch.object(agent_module, "get_observations", return_value=[]),
            patch.object(agent_module, "set_execution_state"),
            patch.object(agent_module, "save_history"),
        ):
            agent._resume_restored_task = AsyncMock(return_value="continued")
            answer = asyncio.run(agent.run("continue the previous task"))

        self.assertEqual(answer, "continued")
        self.assertEqual(agent._goal, snapshot["goal"])
        self.assertTrue(agent._tools_allowed)
        self.assertEqual(agent.history[-1]["content"], "continue the previous task")
        agent.llm.model.close.assert_not_awaited()

    def test_continue_without_snapshot_uses_history_without_enabling_tools(self):
        agent = self._agent()
        agent.resume_last_task = AsyncMock(return_value="No interrupted task to resume.")
        run_with_context = AsyncMock(return_value="The previous task appears complete.")
        agent._run_with_memory_scope = run_with_context
        with patch.object(agent_module, "save_history"):
            answer = asyncio.run(agent.run("continue"))

        self.assertEqual(answer, "The previous task appears complete.")
        self.assertFalse(agent._tools_allowed)
        run_with_context.assert_awaited_once_with("continue")

    def test_context_memory_failure_falls_back_to_no_retrieved_memory(self):
        agent = self._agent()
        agent._goal = "summarize the prior deployment discussion"
        with patch.object(
            agent_module.MemoryManager,
            "get_context",
            side_effect=RuntimeError("memory store unavailable"),
        ):
            self.assertEqual(agent._get_context_memory(), "")

    def test_context_compiler_survives_memory_getter_failure(self):
        class Agent:
            _goal = "answer from recent context"
            _system_prompt = "Answer conversationally."
            _resume_state = {}
            _context_state = ContextState(objective=_goal)
            llm = SimpleNamespace(provider="openai", model_name="gpt-4o", model=None)
            history = [{"role": "user", "content": _goal}]

            def _get_context_memory(self):
                raise RuntimeError("memory engine offline")

        self.assertTrue(build_messages(Agent(), 0))


if __name__ == "__main__":
    unittest.main()
