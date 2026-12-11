import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent.llm import LLM


class LLMToolProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def parse_response(self, raw):
        llm = LLM.__new__(LLM)
        llm.model = SimpleNamespace(last_usage=None)
        llm.call_count = 0
        llm.token_estimate = 0
        llm._call_with_backoff = AsyncMock(return_value=raw)
        return await llm.chat("system", [])

    async def test_multiple_plain_tool_calls_with_arg_key_value_are_dispatched(self):
        command = "ip -4 addr 2>/dev/null; echo '---ROUTES---'; ip route 2>/dev/null"
        response = await self.parse_response(
            "I'll inspect the router context."
            "<tool_call>terminal"
            "<arg_key>command</arg_key>"
            f"<arg_value>{command}</arg_value>"
            "</tool_call>"
            "<tool_call>memory"
            "<arg_key>action</arg_key><arg_value>list</arg_value>"
            "</tool_call>"
        )

        self.assertEqual(len(response["tool_calls"]), 2)
        self.assertEqual(response["tool_calls"][0]["name"], "terminal")
        self.assertEqual(response["tool_calls"][0]["arguments"], {"command": command})
        self.assertEqual(response["tool_calls"][1]["name"], "memory")
        self.assertEqual(response["tool_calls"][1]["arguments"], {"action": "list"})
        self.assertEqual(response["content"], "I'll inspect the router context.")

    async def test_existing_function_parameter_xml_remains_supported(self):
        response = await self.parse_response(
            "<tool_call><function=terminal>"
            "<parameter=command>ip route"
            "</tool_call>"
        )

        self.assertEqual(len(response["tool_calls"]), 1)
        self.assertEqual(response["tool_calls"][0]["name"], "terminal")
        self.assertEqual(response["tool_calls"][0]["arguments"], {"command": "ip route"})


if __name__ == "__main__":
    unittest.main()
