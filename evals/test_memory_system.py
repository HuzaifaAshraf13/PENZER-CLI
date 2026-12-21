import os
import errno
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_persistence_errors_surface_for_permission_and_disk_full(self):
        with patch.object(
            memory_storage,
            "_atomic_write_json",
            side_effect=PermissionError("read-only"),
        ):
            with self.assertRaises(memory_storage.PersistenceError):
                memory_storage.save_last_run({"goal": "recover me"})

        with patch.object(
            memory_storage,
            "_atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "disk full"),
        ):
            with self.assertRaises(memory_storage.PersistenceError):
                memory_storage.save_history([{"role": "user", "content": "task"}])

    def test_interrupted_atomic_snapshot_write_preserves_previous_snapshot(self):
        path = memory_storage.LAST_RUN_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"goal": "old"}), encoding="utf-8")
        previous = path.read_text(encoding="utf-8")

        with patch.object(
            memory_storage.os,
            "replace",
            side_effect=InterruptedError("interrupted"),
        ):
            with self.assertRaises(memory_storage.PersistenceError):
                memory_storage.save_last_run({"goal": "new"})

        self.assertEqual(path.read_text(encoding="utf-8"), previous)
        self.assertEqual(list(path.parent.glob(".last_run.json.*.tmp")), [])

    def test_multi_file_save_rolls_back_after_a_reported_replace_failure(self):
        history_path = memory_storage.MEMORY_FILES["history"]
        checkpoints_path = memory_storage.MEMORY_FILES["checkpoints"]
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text('[{"role":"user","content":"old"}]', encoding="utf-8")
        checkpoints_path.write_text('[{"goal":"old"}]', encoding="utf-8")
        previous = {
            history_path: history_path.read_text(encoding="utf-8"),
            checkpoints_path: checkpoints_path.read_text(encoding="utf-8"),
        }
        data = memory_storage._fresh()
        data["history"] = [{"role": "user", "content": "new"}]
        data["checkpoints"] = [{"goal": "new"}]
        real_replace = memory_storage.os.replace
        fail_once = True

        def fail_checkpoint_once(source, destination):
            nonlocal fail_once
            if Path(destination) == checkpoints_path and fail_once:
                fail_once = False
                raise OSError("injected replace failure")
            return real_replace(source, destination)

        with patch.object(memory_storage.os, "replace", side_effect=fail_checkpoint_once):
            with self.assertRaises(memory_storage.PersistenceError):
                memory_storage._save(
                    data, sections=("history", "checkpoints"), write_legacy=False
                )

        self.assertEqual(
            {path: path.read_text(encoding="utf-8") for path in previous},
            previous,
        )
        self.assertFalse(memory_storage._transaction_journal_path().exists())
        self.assertEqual(list(history_path.parent.glob(".*.txn-*.tmp")), [])

    def test_interrupted_multi_file_save_rolls_back_on_next_load(self):
        history_path = memory_storage.MEMORY_FILES["history"]
        checkpoints_path = memory_storage.MEMORY_FILES["checkpoints"]
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text('[{"role":"user","content":"old"}]', encoding="utf-8")
        checkpoints_path.write_text('[{"goal":"old"}]', encoding="utf-8")
        previous = {
            history_path: history_path.read_text(encoding="utf-8"),
            checkpoints_path: checkpoints_path.read_text(encoding="utf-8"),
        }
        data = memory_storage._fresh()
        data["history"] = [{"role": "user", "content": "new"}]
        data["checkpoints"] = [{"goal": "new"}]
        real_replace = memory_storage.os.replace

        def interrupt_at_checkpoint(source, destination):
            if Path(destination) == checkpoints_path:
                raise SystemExit("simulated process interruption")
            return real_replace(source, destination)

        with patch.object(memory_storage.os, "replace", side_effect=interrupt_at_checkpoint):
            with self.assertRaises(SystemExit):
                memory_storage._save(
                    data, sections=("history", "checkpoints"), write_legacy=False
                )

        self.assertTrue(memory_storage._transaction_journal_path().exists())
        memory_storage._load()
        self.assertEqual(
            {path: path.read_text(encoding="utf-8") for path in previous},
            previous,
        )
        self.assertFalse(memory_storage._transaction_journal_path().exists())
        self.assertEqual(list(history_path.parent.glob(".*.txn-*.tmp")), [])

    def test_each_corrupt_snapshot_is_preserved_in_unique_quarantine(self):
        path = memory_storage.LAST_RUN_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        corrupted_contents = ("{invalid one", "{invalid two")

        for contents in corrupted_contents:
            path.write_text(contents, encoding="utf-8")
            self.assertIsNone(memory_storage.load_last_run())

        quarantines = list(path.parent.glob("last_run.json.*.corrupt"))
        self.assertEqual(len(quarantines), 2)
        self.assertEqual(
            {quarantine.read_text(encoding="utf-8") for quarantine in quarantines},
            set(corrupted_contents),
        )

    def test_failed_observation_append_reports_error_and_removes_partial_data(self):
        observation_path = memory_storage.MEMORY_DIR / "observations.jsonl"
        observation_path.parent.mkdir(parents=True, exist_ok=True)
        observation_path.write_text("", encoding="utf-8")
        with patch.object(
            memory_storage.os,
            "fsync",
            side_effect=OSError(errno.ENOSPC, "disk full"),
        ):
            with self.assertRaises(memory_storage.PersistenceError):
                append_observation(
                    run_id="failed-append",
                    execution_id="failed-append:tool-1",
                    tool_name="terminal",
                    status="ok",
                    result="output",
                )
        self.assertEqual(observation_path.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
