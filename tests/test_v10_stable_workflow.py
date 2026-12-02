from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from fastapi.testclient import TestClient

from x_art_archiver.accounts import add_cookie_account
from x_art_archiver.api import create_app
from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate
from tests.task_helpers import task_result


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
        daily_run_time="03:30",
    )


def make_item(username: str, tweet_id: str, created_at: datetime) -> MediaCandidate:
    return MediaCandidate(
        username=username,
        tweet_id=tweet_id,
        tweet_url=f"https://x.com/{username}/status/{tweet_id}",
        tweet_created_at=created_at,
        media_index=1,
        media_type="photo",
        source_url=f"https://pbs.twimg.com/media/{tweet_id}.jpg",
        download_url=f"https://pbs.twimg.com/media/{tweet_id}?format=jpg&name=orig",
    )


class StableWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_exposes_v10_operational_summary_without_secrets(self):
        self.db.upsert_artist("artist", "101", "Artist")
        self.db.mark_artist_success("artist")
        self.db.upsert_artist("suspended_artist", "102", "Suspended Artist")
        self.db.set_artist_health_state("suspended_artist", "suspended", "account unavailable")
        add_cookie_account(self.db, username="reader", auth_token="secret-auth", ct0="secret-ct0")

        done = make_item("artist", "100", datetime(2026, 5, 31, 1, 0, tzinfo=timezone.utc))
        self.db.add_pending_media(done)
        self.db.mark_done(
            done,
            self.config.download_dir / "artist" / "100" / "1.jpg",
            content_length=123,
            content_type="image/jpeg",
            sha256="abc",
            file_ext=".jpg",
        )
        self.db.mark_media_uploaded(
            "100",
            1,
            storage_provider="s3",
            bucket="bucket",
            object_key="archive/artist/100/1.jpg",
            etag="etag",
        )

        failed = make_item("artist", "101", datetime(2026, 6, 1, 1, 0, tzinfo=timezone.utc))
        self.db.add_pending_media(failed)
        self.db.mark_failed(failed, "network timeout", error_type="network")

        run_id = self.db.create_run("scheduled_incremental", run_id="run-1")
        self.db.finish_run(run_id, status="partial", artists_processed=1, media_done=1, media_failed=1)

        client = TestClient(create_app(self.config))
        dashboard = client.get("/api/dashboard").json()

        self.assertEqual(dashboard["accounts"]["managed"], 1)
        self.assertEqual(dashboard["accounts"]["enabled"], 1)
        self.assertEqual(dashboard["artists"]["suspended"], 1)
        self.assertEqual(dashboard["storage"]["oss_uploaded"], 1)
        self.assertEqual(dashboard["last_fetch_at"], dashboard["last_run"]["finished_at"])
        self.assertIsNotNone(dashboard["next_scheduled_fetch_at"])
        self.assertEqual(dashboard["recent_failures"][0]["tweet_id"], "101")
        self.assertNotIn("secret-auth", str(dashboard))
        self.assertNotIn("secret-ct0", str(dashboard))

    def test_setup_status_tracks_first_run_readiness(self):
        client = TestClient(create_app(self.config))
        empty_status = client.get("/api/setup/status").json()
        self.assertFalse(empty_status["ready_for_incremental"])
        self.assertFalse(empty_status["checklist"]["account_configured"])
        self.assertFalse(empty_status["checklist"]["artist_configured"])

        add_cookie_account(self.db, username="reader", auth_token="auth", ct0="ct0")
        self.db.upsert_artist("artist", "101", "Artist")

        ready_status = client.get("/api/setup/status").json()
        self.assertTrue(ready_status["ready_for_incremental"])
        self.assertTrue(ready_status["checklist"]["account_configured"])
        self.assertTrue(ready_status["checklist"]["artist_configured"])
        self.assertEqual(ready_status["version"], version("twscrape"))

    def test_gallery_filters_by_artist_and_date_range(self):
        self.db.upsert_artist("artist", "101", "Artist")
        old = make_item("artist", "100", datetime(2026, 5, 1, 1, 0, tzinfo=timezone.utc))
        new = make_item("artist", "101", datetime(2026, 6, 1, 1, 0, tzinfo=timezone.utc))
        for item in [old, new]:
            self.db.add_pending_media(item)
            self.db.mark_done(item, self.config.download_dir / item.username / item.tweet_id / "1.jpg")

        client = TestClient(create_app(self.config))
        media = client.get(
            "/api/media",
            params={
                "username": "artist",
                "status": "done",
                "date_from": "2026-06-01",
                "date_to": "2026-06-01",
            },
        ).json()

        self.assertEqual([item["tweet_id"] for item in media], ["101"])

    def test_settings_table_is_available_for_stable_local_configuration(self):
        self.db.set_setting("daily_run_time", "04:20")
        self.assertEqual(self.db.get_setting("daily_run_time"), "04:20")
        self.assertEqual(self.db.list_settings()["daily_run_time"], "04:20")

    def test_oss_upload_api_supports_dry_run_and_reupload_without_secrets(self):
        config = replace(
            self.config,
            oss_endpoint_url="https://example.r2.cloudflarestorage.com",
            oss_access_key_id="access-key",
            oss_secret_access_key="secret-key",
            oss_bucket="bucket",
            oss_region="auto",
            oss_prefix="x-art-archive",
        )
        self.db.upsert_artist("artist", "101", "Artist")
        item = make_item("artist", "100", datetime(2026, 6, 1, 1, 0, tzinfo=timezone.utc))
        path = config.download_dir / "artist" / "100" / "1.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"image")
        self.db.add_pending_media(item)
        self.db.mark_done(item, path, content_type="image/jpeg", file_ext=".jpg")

        client = TestClient(create_app(config))
        dry = task_result(client, client.post("/api/oss/upload-local", json={"username": "artist", "limit": 10}))
        self.assertEqual(dry["selected"], 1)
        self.assertEqual(
            dry["planned_keys"],
            ["x-art-archive/artist/2026-06/2026-06-01_100_1_photo.jpg"],
        )
        self.assertNotIn("secret-key", str(dry))

        self.db.mark_media_uploaded(
            "100",
            1,
            storage_provider="s3",
            bucket="bucket",
            object_key=dry["planned_keys"][0],
            etag="etag",
        )
        normal = task_result(client, client.post("/api/oss/upload-local", json={"username": "artist", "limit": 10}))
        self.assertEqual(normal["selected"], 0)

        reupload = task_result(
            client,
            client.post(
                "/api/oss/upload-local",
                json={"username": "artist", "limit": 10, "reupload_uploaded": True},
            ),
        )
        self.assertEqual(reupload["selected"], 1)

    def test_oss_upload_api_requires_complete_oss_config(self):
        client = TestClient(create_app(self.config))
        response = client.post("/api/oss/upload-local", json={"username": "artist", "limit": 10})
        self.assertEqual(response.status_code, 400)
        self.assertIn("OSS is not fully configured", response.text)

    def test_oss_upload_api_accepts_unlimited_and_custom_limits(self):
        config = replace(
            self.config,
            oss_endpoint_url="https://example.r2.cloudflarestorage.com",
            oss_access_key_id="access-key",
            oss_secret_access_key="secret-key",
            oss_bucket="bucket",
            oss_region="auto",
        )
        client = TestClient(create_app(config))

        custom = client.post("/api/oss/upload-local", json={"limit": 25000, "concurrency": 64})
        unlimited = client.post("/api/oss/upload-local", json={"limit": 0})
        negative = client.post("/api/oss/upload-local", json={"limit": -1})
        excessive_concurrency = client.post("/api/oss/upload-local", json={"limit": 1, "concurrency": 65})

        task_result(client, custom)
        task_result(client, unlimited)
        self.assertEqual(negative.status_code, 422)
        self.assertEqual(excessive_concurrency.status_code, 422)


if __name__ == "__main__":
    unittest.main()
