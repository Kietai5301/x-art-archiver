from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from x_art_archiver.api import create_app
from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate, build_object_local_path


def make_config(root: Path) -> AppConfig:
    return AppConfig(
        web_auth_enabled=False,
        twscrape_db=root / "accounts.db",
        app_db=root / "app.db",
        download_dir=root / "downloads",
        proxy=None,
        fetch_limit=30,
        download_concurrency=2,
        request_timeout_seconds=60,
    )


def make_item(username: str, tweet_id: str, media_index: int = 1) -> MediaCandidate:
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


class ApiStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_v06_schema_migrates_media_tweets_and_artist_health(self):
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
        item = make_item("artist", "100")
        migrated.add_pending_media(item)
        migrated.mark_done(
            item,
            self.root / "downloads" / "artist" / "100" / "1.jpg",
            content_length=123,
            content_type="image/jpeg",
            sha256="abc",
            file_ext=".jpg",
        )

        row = migrated.get_media_item("100", 1)
        self.assertEqual(row["content_length"], 123)
        self.assertEqual(row["content_type"], "image/jpeg")
        self.assertEqual(row["sha256"], "abc")
        self.assertEqual(row["file_ext"], ".jpg")
        tweets = migrated.list_tweets(limit=10)
        self.assertEqual(len(tweets), 1)
        self.assertEqual(tweets[0]["tweet_id"], "100")

    def test_object_local_path_uses_username_tweet_and_media_index(self):
        item = make_item("artist", "100", media_index=2)
        path = build_object_local_path(self.config.download_dir, item)

        self.assertEqual(path, self.config.download_dir / "artist" / "100" / "2.jpg")

    def test_dashboard_artists_runs_and_failed_media_api(self):
        self.db.upsert_artist("artist", "101", "Artist")
        self.db.mark_artist_success("artist")
        item = make_item("artist", "100")
        self.db.add_pending_media(item)
        self.db.mark_done(
            item,
            self.config.download_dir / "artist" / "100" / "1.jpg",
            content_length=100,
            content_type="image/jpeg",
            sha256="abc",
            file_ext=".jpg",
        )
        failed = make_item("artist", "101")
        self.db.add_pending_media(failed)
        self.db.mark_failed(failed, "network timeout", error_type="network")
        run_id = self.db.create_run("scheduled_incremental", run_id="run-1")
        self.db.finish_run(run_id, status="partial", artists_processed=1, media_done=1, media_failed=1)

        app = create_app(self.config)
        client = TestClient(app)

        dashboard = client.get("/api/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        data = dashboard.json()
        self.assertEqual(data["artists"]["total"], 1)
        self.assertEqual(data["media"]["done"], 1)
        self.assertEqual(data["media"]["failed"], 1)
        self.assertEqual(data["last_run"]["run_id"], "run-1")

        artist_page = client.get("/api/artists").json()
        self.assertEqual(artist_page["total"], 1)
        self.assertEqual(artist_page["page_size"], 100)
        self.assertEqual(artist_page["items"][0]["username"], "artist")
        self.assertEqual(artist_page["items"][0]["health_state"], "normal")
        self.assertNotIn("oldest_known_tweet_at", artist_page["items"][0])

        artist_detail = client.get("/api/artists/artist").json()
        self.assertEqual(artist_detail["oldest_known_tweet_at"], item.tweet_created_at.isoformat())
        self.assertEqual(artist_detail["media_count"], 1)
        self.assertEqual(artist_detail["failed_count"], 1)

        health = client.get("/api/artists/artist/health").json()
        self.assertEqual(health["username"], "artist")
        self.assertEqual(health["health_state"], "normal")

        runs = client.get("/api/runs").json()
        self.assertEqual(runs[0]["run_id"], "run-1")
        self.assertEqual(client.get("/api/runs/run-1").json()["status"], "partial")

        failed_media = client.get("/api/media/failed").json()
        self.assertEqual(failed_media[0]["tweet_id"], "101")
        self.assertEqual(failed_media[0]["error_type"], "network")

        accounts = client.get("/api/accounts/status").json()
        self.assertEqual(accounts["cooldowns"], [])
        self.assertNotIn("password", str(accounts).lower())
        self.assertNotIn("cookie", str(accounts).lower())

        progress = client.get("/api/progress/current").json()
        self.assertFalse(progress["active"])
        self.assertEqual(progress["phase"], "idle")


if __name__ == "__main__":
    unittest.main()
