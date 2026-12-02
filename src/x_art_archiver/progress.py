from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock, RLock
from typing import Any

from .media import MediaCandidate


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _item_payload(item: MediaCandidate, status: str | None = None) -> dict[str, Any]:
    payload = {
        "username": item.username,
        "tweet_id": item.tweet_id,
        "media_index": item.media_index,
        "media_type": item.media_type,
        "tweet_url": item.tweet_url,
        "tweet_created_at": item.tweet_created_at.isoformat(),
        "source_url": item.source_url,
    }
    if status:
        payload["status"] = status
    return payload


def _upload_payload(row, object_key: str, status: str | None = None) -> dict[str, Any]:
    payload = {
        "username": row["username"],
        "tweet_id": row["tweet_id"],
        "media_index": int(row["media_index"]),
        "media_type": row["media_type"],
        "tweet_url": row["tweet_url"],
        "tweet_created_at": row["tweet_created_at"],
        "source_url": row["source_url"],
        "object_key": object_key,
    }
    if status:
        payload["status"] = status
    return payload


@dataclass
class ProgressTracker:
    task_id: str | None = None
    active: bool = False
    operation: str | None = None
    label: str | None = None
    phase: str = "idle"
    started_at: str | None = None
    finished_at: str | None = None
    total: int = 0
    completed: int = 0
    done: int = 0
    skipped: int = 0
    failed: int = 0
    current: dict[str, Any] | None = None
    recent: list[dict[str, Any]] = field(default_factory=list)
    queue: list[dict[str, Any]] = field(default_factory=list)
    message: str | None = None
    dedupe_key: str | None = None
    result: Any = None
    error: str | None = None
    _lock: Any = field(default_factory=RLock, repr=False)

    def start(
        self,
        operation: str,
        label: str,
        *,
        message: str | None = None,
        task_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        with self._lock:
            self.task_id = task_id or self.task_id or str(uuid.uuid4())
            self.active = True
            self.operation = operation
            self.label = label
            self.phase = "discovering"
            self.started_at = _now_iso()
            self.finished_at = None
            self.total = 0
            self.completed = 0
            self.done = 0
            self.skipped = 0
            self.failed = 0
            self.current = None
            self.recent = []
            self.queue = []
            self.message = message
            self.dedupe_key = dedupe_key
            self.result = None
            self.error = None

    def set_phase(self, phase: str, *, message: str | None = None) -> None:
        with self._lock:
            self.phase = phase
            if message is not None:
                self.message = message

    def set_progress(
        self,
        *,
        total: int | None = None,
        completed: int | None = None,
        done: int | None = None,
        skipped: int | None = None,
        failed: int | None = None,
        message: str | None = None,
    ) -> None:
        with self._lock:
            if total is not None:
                self.total = total
            if completed is not None:
                self.completed = completed
            if done is not None:
                self.done = done
            if skipped is not None:
                self.skipped = skipped
            if failed is not None:
                self.failed = failed
            if message is not None:
                self.message = message

    def set_queue(self, items: list[MediaCandidate]) -> None:
        with self._lock:
            self.phase = "downloading" if items else "no_downloads"
            self.total = len(items)
            self.completed = 0
            self.done = 0
            self.skipped = 0
            self.failed = 0
            self.current = None
            self.recent = []
            self.queue = [_item_payload(item, "queued") for item in items[:100]]
            self.message = f"下载队列 {len(items)} 个媒体"

    def set_upload_queue(self, rows_and_keys, *, total: int | None = None) -> None:
        preview = list(rows_and_keys)
        with self._lock:
            queue_total = len(preview) if total is None else total
            self.phase = "uploading" if queue_total else "no_uploads"
            self.total = queue_total
            self.completed = 0
            self.done = 0
            self.skipped = 0
            self.failed = 0
            self.current = None
            self.recent = []
            self.queue = [_upload_payload(row, key, "queued") for row, key in preview[:100]]
            self.message = f"上传队列 {queue_total} 个媒体"

    def item_started(self, item: MediaCandidate) -> None:
        with self._lock:
            payload = _item_payload(item, "downloading")
            self.current = payload
            self._update_queue_status(item, "downloading")

    def item_finished(self, item: MediaCandidate, status: str) -> None:
        with self._lock:
            self.completed += 1
            if status == "done":
                self.done += 1
            elif status == "skipped":
                self.skipped += 1
            elif status == "failed":
                self.failed += 1
            payload = _item_payload(item, status)
            self.recent.insert(0, payload)
            self.recent = self.recent[:30]
            self._update_queue_status(item, status)
            if self.current and self.current.get("tweet_id") == item.tweet_id and self.current.get("media_index") == item.media_index:
                self.current = None

    def upload_started(self, row, object_key: str) -> None:
        with self._lock:
            payload = _upload_payload(row, object_key, "uploading")
            self.current = payload
            self._update_queue_status(row, "uploading")

    def upload_finished(self, row, object_key: str, status: str) -> None:
        with self._lock:
            self.completed += 1
            if status == "done":
                self.done += 1
            elif status == "skipped":
                self.skipped += 1
            elif status == "failed":
                self.failed += 1
            payload = _upload_payload(row, object_key, status)
            self.recent.insert(0, payload)
            self.recent = self.recent[:30]
            self._update_queue_status(row, status)
            if self.current and self.current.get("tweet_id") == row["tweet_id"] and self.current.get("media_index") == int(row["media_index"]):
                self.current = None

    def finish(
        self,
        status: str = "success",
        *,
        message: str | None = None,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self.active = False
            self.phase = status
            self.finished_at = _now_iso()
            if message is not None:
                self.message = message
            self.result = result
            self.error = error

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self.active,
                "task_id": self.task_id,
                "operation": self.operation,
                "label": self.label,
                "phase": self.phase,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "total": self.total,
                "completed": self.completed,
                "done": self.done,
                "skipped": self.skipped,
                "failed": self.failed,
                "current": self.current,
                "recent": list(self.recent),
                "queue": list(self.queue),
                "message": self.message,
                "dedupe_key": self.dedupe_key,
                "result": self.result,
                "error": self.error,
            }

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> "ProgressTracker":
        tracker = cls()
        for name in (
            "task_id",
            "active",
            "operation",
            "label",
            "phase",
            "started_at",
            "finished_at",
            "total",
            "completed",
            "done",
            "skipped",
            "failed",
            "current",
            "recent",
            "queue",
            "message",
            "dedupe_key",
            "result",
            "error",
        ):
            if name in snapshot:
                setattr(tracker, name, snapshot[name])
        return tracker

    def _update_queue_status(self, item, status: str) -> None:
        tweet_id = item.tweet_id if isinstance(item, MediaCandidate) else item["tweet_id"]
        media_index = item.media_index if isinstance(item, MediaCandidate) else int(item["media_index"])
        for entry in self.queue:
            if entry["tweet_id"] == tweet_id and entry["media_index"] == media_index:
                entry["status"] = status
                return


@dataclass
class ProgressManager:
    max_tasks: int = 100
    _tasks: dict[str, ProgressTracker] = field(default_factory=dict)
    _order: list[str] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, repr=False)

    def start(
        self,
        operation: str,
        label: str,
        *,
        message: str | None = None,
        dedupe_key: str | None = None,
    ) -> ProgressTracker:
        task_id = str(uuid.uuid4())
        tracker = ProgressTracker(task_id=task_id)
        tracker.start(operation, label, message=message, task_id=task_id, dedupe_key=dedupe_key)
        with self._lock:
            self._tasks[task_id] = tracker
            self._order.insert(0, task_id)
            self._trim_locked()
        return tracker

    def get(self, task_id: str) -> ProgressTracker | None:
        with self._lock:
            return self._tasks.get(task_id)

    def find_active(self, dedupe_key: str) -> ProgressTracker | None:
        with self._lock:
            for task_id in self._order:
                tracker = self._tasks.get(task_id)
                if tracker is not None and tracker.active and tracker.dedupe_key == dedupe_key:
                    return tracker
        return None

    def restore(self, snapshot: dict[str, Any]) -> ProgressTracker | None:
        task_id = snapshot.get("task_id")
        if not task_id:
            return None
        tracker = ProgressTracker.from_snapshot(snapshot)
        with self._lock:
            self._tasks[task_id] = tracker
            if task_id in self._order:
                self._order.remove(task_id)
            self._order.append(task_id)
            self._order.sort(
                key=lambda item: self._tasks[item].started_at or "",
                reverse=True,
            )
            self._trim_locked()
        return tracker

    def restore_many(self, snapshots: list[dict[str, Any]]) -> None:
        for snapshot in reversed(snapshots):
            self.restore(snapshot)

    def snapshot(self) -> dict[str, Any]:
        tasks = self.snapshots()
        active = [task for task in tasks if task["active"]]
        if active:
            return active[0]
        if tasks:
            return tasks[0]
        return ProgressTracker().snapshot()

    def snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._tasks[task_id].snapshot() for task_id in self._order if task_id in self._tasks]

    def snapshot_all(self) -> dict[str, Any]:
        tasks = self.snapshots()
        return {
            "active_count": sum(1 for task in tasks if task["active"]),
            "tasks": tasks,
        }

    def _trim_locked(self) -> None:
        inactive_ids = [task_id for task_id in self._order if not self._tasks[task_id].active]
        while len(self._order) > self.max_tasks and inactive_ids:
            task_id = inactive_ids.pop()
            if task_id in self._tasks and not self._tasks[task_id].active:
                self._tasks.pop(task_id, None)
                self._order.remove(task_id)
