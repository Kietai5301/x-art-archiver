from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate
from x_art_archiver.services import retry_failed, retry_missing


def make_item(tweet_id: str, media_index: int = 1, username: str = "artist") -> MediaCandidate:
    return MediaCandidate(
        username=username,
        tweet_id=tweet_id,
        tweet_url=f"https://x.com/{username}/status/{tweet_id}",
        tweet_created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        media_index=media_index,
        media_type="photo",
        source_url=f"https://pbs.twimg.com/media/{tweet_id}.jpg",
        download_url=f"https://pbs.twimg.com/media/{tweet_id}?format=jpg&name=orig",
    )


class FakeDownloader:
    def __init__(self, done: bool = True):
        self.items: list[MediaCandidate] = []
        self.done = done

    async def download_all(self, items: list[MediaCandidate]):
        self.items.extend(items)
        return (len(items), 0, 0) if self.done else (0, 0, len(items))


class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = ArchiveDb(self.root / "app.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_mark_failed_records_retry_metadata(self):
        item = make_item("1")
        self.db.add_pending_media(item)
        self.db.mark_failed(item, "HTTPStatusError: 500 server", http_status=500)

        row = self.db.get_media_item("1", 1)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_type"], "cdn_http")
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["last_http_status"], 500)
        self.assertIsNotNone(row["next_retry_at"])
        self.assertIsNotNone(row["last_failed_at"])

    def test_db_connection_waits_for_short_locks(self):
        with self.db.connect() as conn:
            timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]

        self.assertGreaterEqual(timeout_ms, 30000)

    def test_not_found_media_is_marked_missing_not_retryable(self):
        item = make_item("missing")
        self.db.add_pending_media(item)
        self.db.mark_failed(item, "HTTPStatusError: 404 not found", http_status=404)

        row = self.db.get_media_item("missing", 1)
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["error_type"], "x_not_found")
        self.assertIsNone(row["next_retry_at"])
        self.assertTrue(self.db.media_exists_done("missing", 1))
        self.assertEqual(self.db.list_failed_media_rows(), [])

        retryable = self.db.list_retryable_media(
            username=None,
            limit=10,
            error_type=None,
            include_hard_failures=True,
        )
        self.assertEqual(retryable, [])

    def test_retry_missing_uses_separate_queue(self):
        item = make_item("missing")
        self.db.add_pending_media(item)
        self.db.mark_failed(item, "HTTPStatusError: 404 not found", http_status=404)

        downloader = FakeDownloader(done=True)
        result = asyncio.run(
            retry_missing(
                db=self.db,
                downloader=downloader,
                username=None,
                limit=10,
            )
        )

        self.assertEqual(result.selected, 1)
        self.assertEqual([item.tweet_id for item in downloader.items], ["missing"])

    def test_v03_media_schema_is_migrated(self):
        old_db = self.root / "old.db"
        conn = sqlite3.connect(old_db)
        conn.execute(
            """
            CREATE TABLE artists (
                username TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                display_name TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE media_items (
                tweet_id TEXT NOT NULL,
                media_index INTEGER NOT NULL,
                username TEXT NOT NULL,
                media_type TEXT NOT NULL,
                source_url TEXT NOT NULL,
                download_url TEXT NOT NULL,
                tweet_url TEXT NOT NULL,
                tweet_created_at TEXT NOT NULL,
                local_path TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                created_at TEXT NOT NULL,
                downloaded_at TEXT,
                PRIMARY KEY (tweet_id, media_index)
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = ArchiveDb(old_db)
        item = make_item("migrated")
        migrated.add_pending_media(item)
        migrated.mark_failed(item, "timeout", error_type="network")
        row = migrated.get_media_item("migrated", 1)
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["error_type"], "network")

    def test_retry_failed_retries_due_non_hard_failures(self):
        due = make_item("due")
        future = make_item("future")
        hard = make_item("hard")
        for item in [due, future, hard]:
            self.db.add_pending_media(item)

        now = datetime.now(timezone.utc)
        self.db.mark_failed(due, "network timeout", error_type="network")
        self.db.set_media_next_retry_at("due", 1, now - timedelta(seconds=1))
        self.db.mark_failed(future, "network timeout", error_type="network")
        self.db.set_media_next_retry_at("future", 1, now + timedelta(hours=1))
        self.db.mark_failed(hard, "HTTP 403", error_type="x_auth", http_status=403)
        self.db.set_media_next_retry_at("hard", 1, now - timedelta(seconds=1))

        downloader = FakeDownloader(done=True)
        result = asyncio.run(
            retry_failed(
                db=self.db,
                downloader=downloader,
                username=None,
                limit=10,
                error_type=None,
                include_hard_failures=False,
            )
        )

        self.assertEqual([item.tweet_id for item in downloader.items], ["due"])
        self.assertEqual(result.selected, 1)
        self.assertEqual(result.media_done, 1)

    def test_retry_failed_can_include_hard_failures_explicitly(self):
        hard = make_item("hard")
        self.db.add_pending_media(hard)
        self.db.mark_failed(hard, "HTTP 429", error_type="x_rate_limit", http_status=429)
        self.db.set_media_next_retry_at("hard", 1, datetime.now(timezone.utc) - timedelta(seconds=1))

        downloader = FakeDownloader(done=True)
        result = asyncio.run(
            retry_failed(
                db=self.db,
                downloader=downloader,
                username=None,
                limit=10,
                error_type=None,
                include_hard_failures=True,
            )
        )

        self.assertEqual([item.tweet_id for item in downloader.items], ["hard"])
        self.assertEqual(result.selected, 1)

    def test_retry_failed_limit_zero_retries_all_due_items(self):
        items = [make_item(f"due-{index}") for index in range(55)]
        due_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        for item in items:
            self.db.add_pending_media(item)
            self.db.mark_failed(item, "network timeout", error_type="network")
            self.db.set_media_next_retry_at(item.tweet_id, item.media_index, due_at)

        downloader = FakeDownloader(done=True)
        result = asyncio.run(
            retry_failed(
                db=self.db,
                downloader=downloader,
                username=None,
                limit=0,
                error_type=None,
                include_hard_failures=False,
            )
        )

        self.assertEqual(result.selected, 55)
        self.assertEqual(result.media_done, 55)

    def test_manual_retry_ignores_schedule_but_excludes_hard_failures(self):
        future = make_item("future-manual")
        hard = make_item("hard-manual")
        for item in (future, hard):
            self.db.add_pending_media(item)
        future_at = datetime.now(timezone.utc) + timedelta(hours=24)
        self.db.mark_failed(future, "network timeout", error_type="network")
        self.db.set_media_next_retry_at(future.tweet_id, future.media_index, future_at)
        self.db.mark_failed(hard, "HTTP 429", error_type="x_rate_limit", http_status=429)

        downloader = FakeDownloader(done=True)
        result = asyncio.run(
            retry_failed(
                db=self.db,
                downloader=downloader,
                username=None,
                limit=0,
                error_type=None,
                include_hard_failures=False,
                respect_retry_schedule=False,
            )
        )

        self.assertEqual([item.tweet_id for item in downloader.items], ["future-manual"])
        self.assertEqual(result.selected, 1)

    def test_account_cooldown_can_be_recorded(self):
        until = datetime.now(timezone.utc) + timedelta(minutes=15)
        self.db.record_account_cooldown(
            account_username="reader",
            queue="UserMedia",
            reason="x_rate_limit",
            locked_until=until,
            last_http_status=429,
        )

        rows = self.db.list_account_cooldowns()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["account_username"], "reader")
        self.assertEqual(rows[0]["queue"], "UserMedia")
        self.assertEqual(rows[0]["reason"], "x_rate_limit")
        self.assertEqual(rows[0]["last_http_status"], 429)


if __name__ == "__main__":
    unittest.main()
