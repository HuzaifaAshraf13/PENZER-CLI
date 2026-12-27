import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.orchestration import create_default_plan, normalize_objectives
from agent.specialists import build_specialist_context, parse_specialist_result
from agent.verification import verify_file, verify_terminal, verify_objective
from tools.filesystem import validate_path
from session import memory_storage
from session.task_store import (
    create_objective,
    create_task,
    get_ready_objectives,
    load_task,
    save_task,
    transition_objective,
    enqueue_message,
    dequeue_message,
    clear_message_queue,
    set_task_status,
)


class TaskOrchestrationTests(unittest.TestCase):
    @staticmethod
    def isolated_storage():
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name) / ".penzer"
        return temp, patch.object(memory_storage, "STORAGE_DIR", root)

    def test_dependencies_validate_and_are_ready_only_when_complete(self):
        task = create_task("Build feature", [
            create_objective("Analyze", objective_id="a"),
            create_objective("Implement", dependencies=["a"], objective_id="b"),
            create_objective("Test", dependencies=["b"], objective_id="c"),
        ])

        ready = get_ready_objectives(task)
        self.assertEqual([item["id"] for item in ready], ["a"])
        transition_objective(task, "a", "running")
        transition_objective(task, "a", "completed")
        self.assertEqual([item["id"] for item in get_ready_objectives(task)], ["b"])

    def test_circular_dependencies_and_unknown_dependencies_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Circular objective dependency"):
            create_task("Cycle", [
                create_objective("A", dependencies=["b"], objective_id="a"),
                create_objective("B", dependencies=["a"], objective_id="b"),
            ])
        with self.assertRaisesRegex(ValueError, "unknown dependency"):
            create_task("Missing", [
                create_objective("A", dependencies=["missing"], objective_id="a"),
            ])

    def test_atomic_task_round_trip_and_status_control(self):
        temp, storage_patch = self.isolated_storage()
        with storage_patch:
            task = create_default_plan("Inspect and verify")
            self.assertTrue(save_task(task))
            restored = load_task(task["task_id"])
            self.assertIsNotNone(restored)
            self.assertEqual(restored["workflow_snapshot"]["content_hash"], task["workflow_snapshot"]["content_hash"])
            set_task_status(restored, "paused")
            queued = enqueue_message(restored, "Add a focused test")
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(dequeue_message(restored)["message"], "Add a focused test")
            self.assertEqual(clear_message_queue(restored), 0)
        temp.cleanup()

    def test_message_queue_fifo_edit_and_clear(self):
        task = create_default_plan("Queue work")
        enqueue_message(task, "First")
        enqueue_message(task, "Second")
        task["message_queue"][0]["message"] = "Edited first"
        self.assertEqual(dequeue_message(task)["message"], "Edited first")
        self.assertEqual(clear_message_queue(task), 1)

    def test_specialist_context_and_structured_result(self):
        objective = create_objective("Write tests", objective_id="test")
        context = build_specialist_context("testing", objective, "pytest suite")
        self.assertIn("test suite" if "test suite" in context else "pytest suite", context)
        self.assertIn("allowed_tools", context)
        parsed = parse_specialist_result('{"status":"completed","summary":"Added tests"}')
        self.assertEqual(parsed["status"], "completed")
        parsed = parse_specialist_result("not json")
        self.assertEqual(parsed["status"], "failed")

    def test_normalize_objectives_rejects_duplicate_ids(self):
        with self.assertRaisesRegex(ValueError, "Duplicate objective id"):
            normalize_objectives([
                {"id": "same", "description": "One"},
                {"id": "same", "description": "Two"},
            ])

    def test_role_policy_and_verification_evidence(self):
        from agent.agent import PenzerAgent
        agent = PenzerAgent()
        agent.set_role_tool_policy("testing")
        self.assertTrue(agent.is_tool_allowed("terminal"))
        self.assertFalse(agent.is_tool_allowed("browser"))

        evidence = [
            verify_terminal(exit_code=0, output_contains="passed", output="2 passed"),
        ]
        verdict = verify_objective({"id": "test"}, evidence)
        self.assertEqual(verdict["status"], "passed")

    def test_filesystem_boundary_rejects_parent_escape(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(PermissionError):
                validate_path(root.parent / "outside.txt", workspace=root)


if __name__ == "__main__":
    unittest.main()
