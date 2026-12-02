from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx

from .db import ArchiveDb
from .errors import classify_error
from .media import MediaCandidate, build_object_local_path, extension_from_url
from .progress import ProgressTracker


class MediaDownloader:
    def __init__(
        self,
        db: ArchiveDb,
        download_dir: Path,
        concurrency: int = 6,
        timeout_seconds: int = 60,
        progress: ProgressTracker | None = None,
    ):
        self.db = db
        self.download_dir = download_dir
        self.semaphore = asyncio.Semaphore(max(1, concurrency))
        self.timeout = httpx.Timeout(timeout_seconds, connect=20)
        self.progress = progress

    async def download_all(self, items: list[MediaCandidate]) -> tuple[int, int, int]:
        if self.progress:
            self.progress.set_queue(items)
        if not items:
            return 0, 0, 0

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        }
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers=headers) as client:
            results = await asyncio.gather(*(self._download_one(client, item) for item in items))

        done = sum(1 for result in results if result == "done")
        skipped = sum(1 for result in results if result == "skipped")
        failed = sum(1 for result in results if result == "failed")
        return done, skipped, failed

    async def _download_one(self, client: httpx.AsyncClient, item: MediaCandidate) -> str:
        if self.db.media_exists_done(item.tweet_id, item.media_index):
            if self.progress:
                self.progress.item_finished(item, "skipped")
            return "skipped"

        self.db.add_pending_media(item)
        final_path = build_object_local_path(self.download_dir, item)
        target_dir = final_path.parent
        target_dir.mkdir(parents=True, exist_ok=True)
        part_path = final_path.with_suffix(final_path.suffix + ".part")

        if final_path.exists() and final_path.stat().st_size > 0:
            self.db.mark_done(
                item,
                final_path,
                content_length=final_path.stat().st_size,
                file_ext=final_path.suffix.lower(),
            )
            if self.progress:
                self.progress.item_finished(item, "skipped")
            return "skipped"

        async with self.semaphore:
            http_status: int | None = None
            try:
                if self.progress:
                    self.progress.item_started(item)
                async with client.stream("GET", item.download_url) as response:
                    http_status = response.status_code
                    if response.status_code in {401, 403, 429}:
                        raise RuntimeError(f"hard HTTP failure {response.status_code}")
                    response.raise_for_status()

                    hasher = hashlib.sha256()
                    content_length = 0
                    with part_path.open("wb") as file:
                        async for chunk in response.aiter_bytes():
                            if chunk:
                                hasher.update(chunk)
                                content_length += len(chunk)
                                file.write(chunk)

                if not part_path.exists() or part_path.stat().st_size == 0:
                    raise RuntimeError("downloaded file is empty")

                part_path.replace(final_path)
                self.db.mark_done(
                    item,
                    final_path,
                    content_length=content_length,
                    content_type=response.headers.get("content-type"),
                    sha256=hasher.hexdigest(),
                    file_ext=extension_from_url(item.download_url, item.media_type),
                )
                if self.progress:
                    self.progress.item_finished(item, "done")
                return "done"
            except Exception as exc:
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                error = f"{exc.__class__.__name__}: {exc}"
                error_type = classify_error(error, http_status)
                self.db.mark_failed(
                    item,
                    error,
                    error_type=error_type,
                    http_status=http_status,
                )
                if self.progress:
                    self.progress.item_finished(item, "skipped" if error_type == "x_not_found" else "failed")
                return "skipped" if error_type == "x_not_found" else "failed"
