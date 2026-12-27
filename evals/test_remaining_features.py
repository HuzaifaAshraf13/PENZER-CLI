import asyncio
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from agent.middleware import build_default_pipeline
from agent.provider_profiles import classify_failure, load_provider_profiles, should_fallback
from agent.workflows import BUILTIN_WORKFLOWS, execute_workflow, get_workflow, save_workflow
from agent.knowledge_catalog import register_source, list_sources, audit_retrieval, retrieval_audit
from agent.capability_lifecycle import CapabilityLifecycle
from session.export import attach_file, list_attachments, export_session
from session import memory_storage
from session.task_store import load_task
from evals.benchmark_store import save_benchmark, list_benchmarks
from tools.plugins.sdk import scaffold_plugin


class RemainingFeatureTests(unittest.TestCase):
    def test_middleware_order_and_context_engine_separation(self):
        pipeline = build_default_pipeline()
        self.assertEqual(
            pipeline.names(),
            ["input-normalization", "trust-boundary", "budget", "logging", "checkpoint"],
        )

        class Agent:
            _max_iter = 12
            _run_id = "run-1"

        context = asyncio.run(pipeline.run(Agent(), "  one   two  "))
        self.assertEqual(context.goal, "one two")
        self.assertTrue(context.metadata["untrusted_content"])

    def test_provider_failure_classification_and_profiles(self):
        request = httpx.Request("POST", "https://example.test/v1/chat/completions")
        response = httpx.Response(429, request=request)
        exc = httpx.HTTPStatusError("limited", request=request, response=response)
        self.assertEqual(classify_failure(exc), "rate_limit")
        self.assertTrue(should_fallback("rate_limit"))
        with patch.dict("os.environ", {"PENZER_FALLBACK_MODELS": "model-a,model-b"}):
            profiles = load_provider_profiles()
        self.assertIn("model-a", [profile.model for profile in profiles])
        self.assertIn("model-b", [profile.model for profile in profiles])

    def test_fallback_does_not_swallow_cancellation(self):
        from agent.llm import LLM
        llm = object.__new__(LLM)
        llm.model_name = "primary"
        llm.provider = "openai"
        llm.call_count = 0
        llm.token_estimate = 0
        llm.model = type("Transport", (), {
            "last_usage": None,
            "create_chat_completion": lambda *args, **kwargs: asyncio.sleep(0),
        })()
        llm._tier_models = {"low": None, "mid": None}
        async def cancelled(*args, **kwargs):
            raise asyncio.CancelledError()
        llm._call_with_backoff = cancelled
        with patch.dict("os.environ", {"PENZER_FALLBACK_MODELS": "fallback-model"}):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(llm.chat("system", []))

    def test_workflow_round_trip_and_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workflow_dir = root / "workflows"
            workflow_dir.mkdir()
            workflow = {
                "workflow_id": "custom-test",
                "workflow_version": "2",
                "description": "Custom test workflow",
                "objectives": [
                    {"id": "one", "description": "First"},
                    {"id": "two", "description": "Second", "dependencies": ["one"]},
                ],
            }
            with (
                patch.object(memory_storage, "STORAGE_DIR", root / ".penzer"),
                patch("agent.workflows.workflow_root", return_value=workflow_dir),
            ):
                task = execute_workflow("Fix the unit failure", "debug")
                self.assertEqual(task["workflow_snapshot"]["workflow_id"], "debug")
                self.assertEqual(task["objectives"][0]["id"], "reproduce")
                saved = save_workflow(workflow)
                restored = get_workflow("custom-test")
                self.assertEqual(saved["workflow_id"], "custom-test")
                self.assertIsNotNone(restored)
                self.assertEqual(restored["workflow_version"], "2")
                self.assertEqual(
                    [item["id"] for item in restored["objectives"]],
                    ["one", "two"],
                )

                custom_task = execute_workflow("Run the custom workflow", "custom-test")
                persisted_task = load_task(custom_task["task_id"])
                self.assertIsNotNone(persisted_task)
                self.assertEqual(
                    persisted_task["workflow_snapshot"]["workflow_id"],
                    "custom-test",
                )
                self.assertEqual(
                    persisted_task["workflow_snapshot"]["workflow_version"],
                    "2",
                )
                self.assertEqual(
                    persisted_task["workflow_snapshot"]["definition"]["description"],
                    "Custom test workflow",
                )
                self.assertIn("code-change", BUILTIN_WORKFLOWS)
                self.assertIsNotNone(get_workflow("research"))

    def test_benchmark_persistence_errors_are_reported(self):
        report = {"mode": "replay", "passed": 1, "total": 1}
        with (
            patch("evals.agent_loop.run_evaluations", new=AsyncMock(return_value=report)),
            patch("evals.benchmark_store.save_benchmark", side_effect=OSError("disk unavailable")),
            redirect_stdout(io.StringIO()),
        ):
            from evals.agent_loop import main
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                main(["--mode", "replay"])

    def test_plugin_sdk_scaffolding(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("tools.plugins.sdk._plugin_root", return_value=Path(temp)):
                result = scaffold_plugin("example-plugin", "Example plugin")
            self.assertEqual(result["name"], "example_plugin")
            self.assertTrue(Path(result["module"]).exists())
            self.assertTrue(Path(result["manifest"]).exists())

    def test_session_attachment_export_and_log_browsing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("session.export.Path", Path):
                source = root / "source.txt"
                source.write_text("attached", encoding="utf-8")
                with patch("session.export._root", return_value=root / ".penzer"):
                    attachment = attach_file(source)
                    self.assertEqual(attachment["name"], "source.txt")
                    destination = root / "session.md"
                    exported = export_session(destination, format="markdown")
                    self.assertTrue(destination.exists())
                    self.assertGreaterEqual(exported["attachments"], 1)

    def test_knowledge_catalog_provenance_and_retrieval_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("agent.knowledge_catalog.catalog_root", return_value=Path(temp)):
                record = register_source(
                    "architecture",
                    "Penzer uses a context engine.",
                    provenance={"url": "https://example.test/architecture"},
                    role_visibility=["main", "analysis"],
                )
                self.assertEqual(record["version"], 1)
                audit_retrieval("architecture", query="context engine", role="analysis")
                audits = retrieval_audit(limit=10)
                self.assertEqual(audits[0]["source_id"], "architecture")
                self.assertEqual(len(list_sources()), 1)

    def test_benchmark_tracking(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("evals.benchmark_store.benchmark_root", return_value=Path(temp)):
                record = save_benchmark({"passed": 5, "total": 5}, benchmark_id="test-run")
                self.assertEqual(record["benchmark_id"], "test-run")
                self.assertEqual(list_benchmarks()[0]["passed"], 5)

    def test_capability_lifecycle(self):
        lifecycle = CapabilityLifecycle()
        lifecycle.register("browser")
        started = asyncio.run(lifecycle.start("browser"))
        stopped = asyncio.run(lifecycle.stop("browser"))
        self.assertEqual(started["status"], "running")
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(lifecycle.status()[0]["name"], "browser")

    def test_generated_plugin_validation_accepts_terminal_helper(self):
        from tools.plugins import validate_plugin_source
        source = (
            "import json\n"
            "def helper(**_ignored_kwargs):\n"
            "    return json.dumps({'ok': True})\n"
        )
        validate_plugin_source(source)

    def test_plugin_validation_blocks_dynamic_host_access(self):
        from tools.plugins import validate_plugin_source
        source = (
            "def helper():\n"
            "    return builtins.open('/proc/self/environ', 'rb').read()\n"
        )
        with self.assertRaises(ValueError):
            validate_plugin_source(source)

    def test_corrupt_snapshot_does_not_abort_session_export(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            memory_storage.LAST_RUN_PATH = root / "last_run.json"
            memory_storage.LAST_RUN_PATH.write_text("{bad json", encoding="utf-8")
            destination = root / "session.json"
            from session import export as export_module
            with patch.object(export_module, "LAST_RUN_PATH", memory_storage.LAST_RUN_PATH):
                result = export_module.export_session(destination)
            payload = __import__("json").loads(destination.read_text(encoding="utf-8"))
            self.assertIn("snapshot_error", payload["last_run"])
            self.assertEqual(result["format"], "json")

    def test_markdown_export_includes_all_session_sections(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            from session import export as export_module
            destination = root / "session.md"
            with patch.object(export_module, "_root", return_value=root / ".penzer"):
                result = export_module.export_session(destination, format="markdown")
            content = destination.read_text(encoding="utf-8")
            self.assertIn("## Checkpoints", content)
            self.assertIn("## Execution Events", content)
            self.assertIn("## Last Run Snapshot", content)
            self.assertIn("## Task Records", content)
            self.assertIn("## Event Records", content)
            self.assertEqual(result["format"], "markdown")

    def test_interactive_session_reuse_resolves_workdir_paths(self):
        from tools.terminal import interactive_session
        with tempfile.TemporaryDirectory() as temp:
            workdir = str(Path(temp).resolve())
            first = interactive_session.get_or_create("release-path-test", workdir)
            try:
                second = interactive_session.get_or_create("release-path-test", workdir)
                self.assertIs(first, second)
            finally:
                interactive_session.close("release-path-test")

    def test_interactive_shell_close_is_idempotent(self):
        from tools.terminal import interactive_session
        with tempfile.TemporaryDirectory() as temp:
            shell = interactive_session.get_or_create("release-close-test", temp)
            interactive_session.close("release-close-test")
            self.assertFalse(interactive_session.is_alive("release-close-test"))

    def test_attachment_metadata_preserves_original_name(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_a = root / "a" / "shared.txt"
            source_b = root / "b" / "shared.txt"
            source_a.parent.mkdir()
            source_b.parent.mkdir()
            source_a.write_text("first", encoding="utf-8")
            source_b.write_text("second", encoding="utf-8")
            from session import export as export_module
            with patch.object(export_module, "_root", return_value=root / ".penzer"):
                attachment_a = export_module.attach_file(source_a)
                attachment_b = export_module.attach_file(source_b)
                records = export_module.list_attachments()
            self.assertEqual([item["name"] for item in records], ["shared.txt", "shared.txt"])
            self.assertNotEqual(attachment_a["path"], attachment_b["path"])

    def test_workflow_agent_preserves_workflow_task(self):
        from agent import agent as agent_module
        class FakeLLM:
            model_name = "test"
            provider = "test"
            token_estimate = 0
            call_count = 0
            model = None
        from agent.agent import PenzerAgent
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(memory_storage, "STORAGE_DIR", Path(temp) / ".penzer"):
                with patch.object(agent_module, "LLM", FakeLLM):
                    agent = PenzerAgent()
                    task = agent.start_workflow("Fix this failure", "debug")
                    self.assertEqual(task["status"], "running")
                    self.assertEqual(task["workflow_snapshot"]["workflow_id"], "debug")
                    agent._reset()
                    agent._goal = "Fix this failure"
                    agent._active_task = task
                    agent._active_task_id = task["task_id"]
                    agent._bootstrap_plan("Fix this failure")
                    self.assertEqual(
                        [item["id"] for item in agent.get_plan()],
                        ["reproduce", "diagnose", "fix", "verify"],
                    )


if __name__ == "__main__":
    unittest.main()
