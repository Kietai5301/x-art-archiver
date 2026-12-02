from __future__ import annotations

import asyncio
import inspect
import logging
import queue
import threading
from dataclasses import dataclass
from typing import Any, Callable

from .db import ArchiveDb
from .progress import ProgressManager, ProgressTracker


logger = logging.getLogger(__name__)
JobCallable = Callable[[ProgressTracker], Any]


@dataclass(frozen=True)
class JobOutcome:
    result: Any
    status: str = "success"
    message: str | None = None


class BackgroundJobManager:
    """Persisted, serial background jobs for long-running API operations."""

    def __init__(self, db: ArchiveDb, progress: ProgressManager) -> None:
        self.db = db
        self.progress = progress
        self._queue: queue.Queue[tuple[ProgressTracker, JobCallable]] = queue.Queue()
        self._worker = threading.Thread(target=self._run, name="x-art-jobs", daemon=True)
        self._worker.start()

    def submit(
        self,
        *,
        operation: str,
        label: str,
        message: str,
        dedupe_key: str,
        job: JobCallable,
    ) -> dict[str, Any]:
        existing = self.progress.find_active(dedupe_key)
        if existing is not None:
            return {
                "accepted": True,
                "task_id": existing.task_id,
                "duplicate": True,
            }

        tracker = self.progress.start(
            operation,
            label,
            message=message,
            dedupe_key=dedupe_key,
        )
        tracker.set_phase("queued", message=message)
        self._persist(tracker)
        self._queue.put((tracker, job))
        return {"accepted": True, "task_id": tracker.task_id, "duplicate": False}

    def _run(self) -> None:
        while True:
            tracker, job = self._queue.get()
            stop_flush = threading.Event()
            outcome: JobOutcome | None = None
            failure: str | None = None
            flusher = threading.Thread(
                target=self._flush_until_stopped,
                args=(tracker, stop_flush),
                name=f"x-art-job-flush-{tracker.task_id}",
                daemon=True,
            )
            try:
                tracker.set_phase("running")
                self._persist(tracker)
                flusher.start()
                value = job(tracker)
                if inspect.isawaitable(value):
                    value = asyncio.run(value)
                outcome = value if isinstance(value, JobOutcome) else JobOutcome(value)
            except Exception as exc:
                failure = f"{exc.__class__.__name__}: {exc}"
                logger.exception("Background task failed: task_id=%s", tracker.task_id)
            finally:
                stop_flush.set()
                if flusher.is_alive():
                    flusher.join(timeout=2)
                # Keep the tracker locked until its final snapshot is durable.
                # Pollers cannot observe active=False while SQLite still has the
                # previous running state.
                with tracker._lock:
                    if failure is not None:
                        tracker.finish("failed", message="任务执行失败", error=failure)
                    elif outcome is not None:
                        tracker.finish(
                            outcome.status,
                            message=outcome.message,
                            result=outcome.result,
                        )
                    self._persist(tracker)
                    self.db.prune_background_tasks()
                self._queue.task_done()

    def _flush_until_stopped(self, tracker: ProgressTracker, stop: threading.Event) -> None:
        while not stop.wait(1.0):
            self._persist(tracker)

    def _persist(self, tracker: ProgressTracker) -> None:
        try:
            self.db.save_background_task(tracker.snapshot())
        except Exception:
            logger.exception("Failed to persist background task: task_id=%s", tracker.task_id)
