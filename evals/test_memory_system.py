import os
import tempfile
import unittest
from pathlib import Path

from session import memory_storage
from session.memory import (
    MemoryManager,
    append_observation,
    get_observation,
    get_graph_context,
    get_relevant_memories,
    kv_get,
    kv_store,
    make_scope,
    remember_episodic,
    remember_user_facts,
    remember_semantic,
    store_insight,
    remember_triple,
    reset_memory_scope,
    semantic_search,
    set_memory_scope,
)


class MemorySystemTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.originals = {
            "MEMORY_DIR": memory_storage.MEMORY_DIR,
            "STORAGE_DIR": memory_storage.STORAGE_DIR,
            "STORAGE_FILE": memory_storage.STORAGE_FILE,
            "MEMORY_FILES": memory_storage.MEMORY_FILES,
            "SHARED_STORAGE_DIR": memory_storage.SHARED_STORAGE_DIR,
            "SHARED_MEMORY_DIR": memory_storage.SHARED_MEMORY_DIR,
            "SHARED_LOCK_FILE_PATH": memory_storage.SHARED_LOCK_FILE_PATH,
            "LAST_RUN_PATH": memory_storage.LAST_RUN_PATH,
            "_LOCK_FILE_PATH": memory_storage._LOCK_FILE_PATH,
            "_cache_state": memory_storage._cache_state,
        }
        root = Path(self.temp_dir.name)
        memory_storage.SHARED_STORAGE_DIR = root / "shared"
        memory_storage.SHARED_MEMORY_DIR = memory_storage.SHARED_STORAGE_DIR / "memory"
        memory_storage.SHARED_LOCK_FILE_PATH = memory_storage.SHARED_STORAGE_DIR / ".shared-memory.lock"
        memory_storage._cache_state = {"data": None, "mtime": None}
        self.use_project_store("project-a")

    def tearDown(self):
        for name, value in self.originals.items():
            setattr(memory_storage, name, value)
        self.temp_dir.cleanup()

    @staticmethod
    def scope(project="project-a", task="task-a", level="project", session="session-a"):
        scope = make_scope(task=task, session_id=session)
        scope.update({
            "level": level,
            "user_id": "test-user",
            "project_id": project,
            "task_id": task,
            "session_id": session,
            "project_label": project,
        })
        return scope

    def activate(self, scope):
        return set_memory_scope(scope)

    def use_project_store(self, name):
        root = Path(self.temp_dir.name) / name
        memory_storage.MEMORY_DIR = root / "memory"
        memory_storage.STORAGE_DIR = root
        memory_storage.STORAGE_FILE = root / "session.json"
        memory_storage.LAST_RUN_PATH = root / "last_run.json"
        memory_storage._LOCK_FILE_PATH = root / ".memory.lock"
        memory_storage.MEMORY_FILES = {
            section: memory_storage.MEMORY_DIR / f"{section}.json"
            for section in memory_storage._fresh()
        }
        memory_storage._cache_state = {"data": None, "mtime": None}

    def test_project_and_task_scope_isolation(self):
        token = self.activate(self.scope(level="task"))
        try:
            remember_semantic("private task alpha token", confidence=0.9)
        finally:
            reset_memory_scope(token)

        token = self.activate(self.scope(task="task-b", level="task"))
        try:
            self.assertNotIn("private task alpha", get_relevant_memories(
                "private task alpha token", n=5, deep=True
            ))
        finally:
            reset_memory_scope(token)

        token = self.activate(self.scope(project="project-b", task="task-a", level="task"))
        try:
            self.assertNotIn("private task alpha", get_relevant_memories(
                "private task alpha token", n=5, deep=True
            ))
        finally:
            reset_memory_scope(token)

    def test_user_fact_scope_and_persistence(self):
        token = self.activate(self.scope(project="project-a"))
        try:
            kv_store("selected_runtime", "user-runtime", scope_level="user")
            kv_store("favorite_editor", "Vim", scope_level="user")
            kv_store("favorite_editor", "Emacs", scope_level="user")
            kv_store("selected_runtime", "project-runtime", scope_level="project")
            kv_store("global_flag", "shared globally", scope_level="global")
            self.assertEqual(kv_get("selected_runtime"), "project-runtime")
            editor_entry = next(
                entry for stored_key, entry in memory_storage._load()["kv"].items()
                if stored_key.endswith("__favorite_editor")
            )
            self.assertEqual(editor_entry["history"][-1]["value"], "Vim")
        finally:
            reset_memory_scope(token)

        self.use_project_store("project-b")
        token = self.activate(self.scope(project="project-b"))
        try:
            self.assertEqual(kv_get("favorite_editor"), "Emacs")
            self.assertEqual(kv_get("selected_runtime"), "user-runtime")
            self.assertEqual(kv_get("global_flag"), "shared globally")
        finally:
            reset_memory_scope(token)

        other_user = self.scope(project="project-c")
        other_user["user_id"] = "different-user"
        token = self.activate(other_user)
        try:
            self.assertIn("No value stored", kv_get("favorite_editor"))
            self.assertEqual(kv_get("global_flag"), "shared globally")
        finally:
            reset_memory_scope(token)

    def test_session_scope_is_shared_only_within_the_active_session(self):
        token = self.activate(self.scope(level="session"))
        try:
            remember_semantic("session-only temporary decision", confidence=0.9)
        finally:
            reset_memory_scope(token)

        token = self.activate(self.scope(session="session-a", level="session"))
        try:
            self.assertIn("session-only temporary decision", get_relevant_memories(
                "session-only temporary decision", n=3, deep=True
            ))
        finally:
            reset_memory_scope(token)

        token = self.activate(self.scope(session="session-b", level="session"))
        try:
            self.assertNotIn("session-only temporary decision", get_relevant_memories(
                "session-only temporary decision", n=3, deep=True
            ))
        finally:
            reset_memory_scope(token)

    def test_observation_persistence_preserves_original_output(self):
        record = append_observation(
            run_id="run-1",
            execution_id="exec-1",
            tool_name="terminal",
            status="failed",
            result={"exit_code": 2, "stderr": "important technical detail"},
            args={"command": "false"},
            task="test interrupted task",
        )
        restored = get_observation("exec-1")
        self.assertEqual(restored["id"], record["id"])
        self.assertEqual(restored["result"]["exit_code"], 2)
        self.assertEqual(restored["status"], "failed")
        if os.name == "posix":
            observation_log = memory_storage.MEMORY_DIR / "observations.jsonl"
            self.assertEqual(observation_log.stat().st_mode & 0o777, 0o600)

    def test_context_does_not_inject_the_same_insight_twice(self):
        token = self.activate(self.scope())
        try:
            store_insight(
                "Use the stable compiler flag for diagnostic builds",
                ["diagnostic build"],
                confidence=0.9,
            )
            context = MemoryManager().get_context(
                "diagnostic compiler build", deep=False
            )
            self.assertEqual(
                context.count("Use the stable compiler flag for diagnostic builds"),
                1,
            )
        finally:
            reset_memory_scope(token)

    def test_context_assembly_includes_relevant_past_experience(self):
        token = self.activate(self.scope())
        try:
            remember_episodic(
                "Build Docker image with the project Dockerfile",
                "success",
                importance=0.9,
                task_type="container build",
            )
            context = MemoryManager().get_context("Docker image build", deep=False)
            self.assertIn("Build Docker image", context)
            self.assertIn("Active Memory Scope", context)
        finally:
            reset_memory_scope(token)

    def test_graph_retrieval_traverses_two_hops_and_is_project_scoped(self):
        token = self.activate(self.scope())
        try:
            remember_triple("Penzer", "uses", "Python")
            remember_triple("Python", "runs_on", "CPython")
            context = get_graph_context("Penzer", n=5)
            self.assertIn("Penzer --[uses]--> Python", context)
            self.assertIn("Python --[runs_on]--> CPython", context)
        finally:
            reset_memory_scope(token)

    def test_automatic_graph_facts_use_project_or_user_scope_appropriately(self):
        token = self.activate(self.scope(project="project-a"))
        try:
            remember_user_facts("Penzer uses Python. I live in Lahore.")
        finally:
            reset_memory_scope(token)

        token = self.activate(self.scope(project="project-b"))
        try:
            self.assertEqual(get_graph_context("Penzer", n=5), "")
            self.assertIn("lives_in", get_graph_context("user", n=5))
        finally:
            reset_memory_scope(token)

    def test_conflicts_remain_auditable_and_retrieval_is_bounded(self):
        token = self.activate(self.scope())
        try:
            remember_semantic("Always use SQLite for graph storage", confidence=0.7)
            remember_semantic("Never use SQLite for graph storage", confidence=0.9)
            remember_semantic("Quartz oscillator drift remains stable", confidence=1.0)
            data = memory_storage._load()
            old = next(item for item in data["semantic"]
                       if item["pattern"].startswith("Always use"))
            self.assertEqual(old["status"], "superseded")
            self.assertTrue(old["superseded_by"])

            kv_store("build_config", "Relevant project configuration")
            for index in range(12):
                kv_store(f"unrelated_{index}", "x" * 100)
            context = MemoryManager().get_context(
                "build config", max_chars=500
            )
            self.assertLessEqual(len(context), 500)
            self.assertIn("Relevant project configuration", context)
            self.assertNotIn("unrelated_0", context)
            hits = semantic_search("SQLite graph storage", n=5)
            self.assertTrue(hits)
            self.assertIn("SQLite", hits[0].get("pattern", ""))
            self.assertNotIn(
                "Quartz oscillator drift remains stable",
                [item.get("pattern") for item in hits],
            )
        finally:
            reset_memory_scope(token)


if __name__ == "__main__":
    unittest.main()
