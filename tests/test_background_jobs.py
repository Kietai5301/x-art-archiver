from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from x_art_archiver.db import ArchiveDb
from x_art_archiver.jobs import BackgroundJobManager, JobOutcome
from x_art_archiver.progress import ProgressManager


class BackgroundJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ArchiveDb(Path(self.tmp.name) / "app.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _wait(self, progress: ProgressManager, task_id: str, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            tracker = progress.get(task_id)
            if tracker is not None and not tracker.active:
                return tracker.snapshot()
            time.sleep(0.01)
        self.fail(f"task did not finish: {task_id}")

    def test_job_result_and_progress_are_persisted(self):
        progress = ProgressManager()
        manager = BackgroundJobManager(self.db, progress)

        accepted = manager.submit(
            operation="test",
            label="测试任务",
            message="等待执行",
            dedupe_key="test:one",
            job=lambda task: JobOutcome({"ok": True}, message="执行完成"),
        )
        snapshot = self._wait(progress, accepted["task_id"])

        self.assertEqual(snapshot["phase"], "success")
        self.assertEqual(snapshot["result"], {"ok": True})
        saved = self.db.list_background_task_snapshots()
        self.assertEqual(saved[0]["task_id"], accepted["task_id"])
        self.assertEqual(saved[0]["result"], {"ok": True})

    def test_duplicate_active_job_reuses_task_id(self):
        release = threading.Event()
        progress = ProgressManager()
        manager = BackgroundJobManager(self.db, progress)

        first = manager.submit(
            operation="test",
            label="测试任务",
            message="等待执行",
            dedupe_key="test:same",
            job=lambda task: (release.wait(2), JobOutcome({"ok": True}))[1],
        )
        second = manager.submit(
            operation="test",
            label="测试任务",
            message="等待执行",
            dedupe_key="test:same",
            job=lambda task: JobOutcome({"wrong": True}),
        )

        self.assertTrue(second["duplicate"])
        self.assertEqual(second["task_id"], first["task_id"])
        release.set()
        self._wait(progress, first["task_id"])

    def test_startup_marks_active_tasks_interrupted(self):
        progress = ProgressManager()
        tracker = progress.start("test", "测试任务", dedupe_key="test:restart")
        self.db.save_background_task(tracker.snapshot())

        self.assertEqual(self.db.mark_background_tasks_interrupted(), 1)
        snapshot = self.db.list_background_task_snapshots()[0]
        self.assertFalse(snapshot["active"])
        self.assertEqual(snapshot["phase"], "interrupted")
        self.assertIn("重启", snapshot["error"])


if __name__ == "__main__":
    unittest.main()
