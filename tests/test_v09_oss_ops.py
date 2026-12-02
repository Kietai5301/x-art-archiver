from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from x_art_archiver.accounts import add_cookie_account, export_accounts_redacted
from x_art_archiver.api import create_app
from x_art_archiver.config import AppConfig, OssConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.list_membership import ListMembershipResult
from x_art_archiver.media import MediaCandidate
from x_art_archiver.ops import backup_database, export_artists, import_artists, validate_config
from x_art_archiver.progress import ProgressTracker
from x_art_archiver.storage import delete_artist_archive, upload_local_media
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
        oss_endpoint_url="https://oss.example.test",
        oss_access_key_id="access-key",
        oss_secret_access_key="secret-key",
        oss_bucket="art-bucket",
        oss_region="test-region",
        oss_prefix="archive",
        storage_mode="local_then_upload",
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


class FakeS3Client:
    def __init__(self):
        self.uploaded: list[tuple[str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []

    def upload_file(self, filename: str, bucket: str, key: str, ExtraArgs=None):
        self.uploaded.append((filename, bucket, key))

    def head_object(self, Bucket: str, Key: str):
        return {"ETag": '"fake-etag"'}

    def delete_objects(self, Bucket: str, Delete: dict):
        for item in Delete["Objects"]:
            self.deleted.append((Bucket, item["Key"]))
        return {"Deleted": Delete["Objects"]}


class ConcurrentS3Client(FakeS3Client):
    def __init__(self):
        super().__init__()
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def upload_file(self, filename: str, bucket: str, key: str, ExtraArgs=None):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.03)
            super().upload_file(filename, bucket, key, ExtraArgs=ExtraArgs)
        finally:
            with self._lock:
                self.active -= 1


class FailingS3Client(FakeS3Client):
    def upload_file(self, filename: str, bucket: str, key: str, ExtraArgs=None):
        raise RuntimeError("simulated upload failure")


class FakeListRemoval:
    def __init__(self, *, success: bool, error: str | None = None):
        self.success = success
        self.error = error
        self.calls: list[dict[str, str]] = []

    async def remove_members(self, artists: dict[str, str]):
        self.calls.append(dict(artists))
        return {
            user_id: ListMembershipResult(
                user_id=user_id,
                username=username,
                success=self.success,
                error=self.error,
            )
            for user_id, username in artists.items()
        }


class OssOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def add_done_media(self, tweet_id: str = "100", media_index: int = 1) -> Path:
        self.db.upsert_artist("artist", "101", "Artist")
        item = make_item("artist", tweet_id, media_index)
        path = self.config.download_dir / "artist" / tweet_id / f"{media_index}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"image")
        self.db.add_pending_media(item)
        self.db.mark_done(item, path, content_length=5, content_type="image/jpeg", file_ext=".jpg")
        return path

    def test_schema_records_oss_metadata_and_username_history(self):
        self.db.upsert_artist("artist_new", "101", "Artist")
        history = self.db.list_artist_username_history("101")
        self.assertEqual(history[0]["username"], "artist_new")

        path = self.add_done_media()
        self.db.mark_media_uploaded(
            "100",
            1,
            storage_provider="s3",
            bucket="art-bucket",
            object_key="archive/artist/100/1.jpg",
            etag="fake-etag",
        )
        row = self.db.get_media_item("100", 1)
        self.assertEqual(row["storage_provider"], "s3")
        self.assertEqual(row["bucket"], "art-bucket")
        self.assertEqual(row["object_key"], "archive/artist/100/1.jpg")
        self.assertEqual(row["etag"], "fake-etag")
        self.assertIsNotNone(row["uploaded_at"])
        self.assertTrue(path.exists())

    def test_upload_local_dry_run_and_real_upload_skip_uploaded(self):
        self.add_done_media()
        oss = OssConfig(
            endpoint_url=self.config.oss_endpoint_url,
            access_key_id=self.config.oss_access_key_id,
            secret_access_key=self.config.oss_secret_access_key,
            bucket=self.config.oss_bucket,
            region=self.config.oss_region,
            prefix=self.config.oss_prefix,
        )

        dry = upload_local_media(db=self.db, oss=oss, dry_run=True, limit=10)
        self.assertEqual(dry.selected, 1)
        self.assertEqual(dry.uploaded, 0)
        self.assertEqual(dry.planned_keys, ["archive/artist/2026-01/2026-01-01_100_1_photo.jpg"])

        progress = ProgressTracker()
        progress.start("oss_upload", "OSS upload")
        client = FakeS3Client()
        result = upload_local_media(db=self.db, oss=oss, dry_run=False, limit=10, s3_client=client, progress=progress)
        self.assertEqual(result.selected, 1)
        self.assertEqual(result.uploaded, 1)
        self.assertEqual(client.uploaded[0][1:], ("art-bucket", "archive/artist/2026-01/2026-01-01_100_1_photo.jpg"))
        snapshot = progress.snapshot()
        self.assertEqual(snapshot["total"], 1)
        self.assertEqual(snapshot["completed"], 1)
        self.assertEqual(snapshot["done"], 1)
        self.assertEqual(snapshot["queue"][0]["status"], "done")

        second = upload_local_media(db=self.db, oss=oss, dry_run=True, limit=10)
        self.assertEqual(second.selected, 0)
        self.assertEqual(second.skipped, 0)

        reupload = upload_local_media(db=self.db, oss=oss, dry_run=True, limit=10, include_uploaded=True)
        self.assertEqual(reupload.selected, 1)
        self.assertEqual(reupload.planned_keys, ["archive/artist/2026-01/2026-01-01_100_1_photo.jpg"])

    def test_upload_can_delete_local_after_success(self):
        path = self.add_done_media()
        oss = OssConfig(
            endpoint_url=self.config.oss_endpoint_url,
            access_key_id=self.config.oss_access_key_id,
            secret_access_key=self.config.oss_secret_access_key,
            bucket=self.config.oss_bucket,
            region=self.config.oss_region,
            prefix=self.config.oss_prefix,
        )
        result = upload_local_media(
            db=self.db,
            oss=oss,
            dry_run=False,
            limit=10,
            delete_local_after_upload=True,
            s3_client=FakeS3Client(),
        )
        self.assertEqual(result.deleted_local, 1)
        self.assertFalse(path.exists())
        self.assertIsNone(self.db.get_media_item("100", 1)["local_path"])

    def test_upload_limit_zero_uses_all_candidates_and_runs_concurrently(self):
        for tweet_id in ("100", "101", "102", "103"):
            self.add_done_media(tweet_id)
        client = ConcurrentS3Client()
        progress = ProgressTracker()
        progress.start("oss_upload", "OSS upload")

        result = upload_local_media(
            db=self.db,
            oss=self.config.oss,
            dry_run=False,
            limit=0,
            concurrency=4,
            s3_client=client,
            progress=progress,
        )

        self.assertEqual(result.selected, 4)
        self.assertEqual(result.uploaded, 4)
        self.assertEqual(result.failed, 0)
        self.assertGreaterEqual(client.max_active, 2)
        self.assertEqual(progress.snapshot()["completed"], 4)

    def test_failed_upload_keeps_local_file_and_database_pending(self):
        path = self.add_done_media()

        result = upload_local_media(
            db=self.db,
            oss=self.config.oss,
            dry_run=False,
            limit=0,
            concurrency=4,
            delete_local_after_upload=True,
            s3_client=FailingS3Client(),
        )

        self.assertEqual(result.failed, 1)
        self.assertEqual(result.deleted_local, 0)
        self.assertTrue(path.exists())
        self.assertIsNone(self.db.get_media_item("100", 1)["uploaded_at"])

    def test_delete_artist_archive_removes_local_oss_and_database_rows(self):
        path = self.add_done_media()
        self.db.mark_media_uploaded(
            "100",
            1,
            storage_provider="s3",
            bucket="art-bucket",
            object_key="archive/artist/100/1.jpg",
            etag="fake-etag",
        )
        self.assertTrue(path.exists())
        client = FakeS3Client()

        result = delete_artist_archive(
            db=self.db,
            username="artist",
            download_dir=self.config.download_dir,
            oss=self.config.oss,
            s3_client=client,
        )

        self.assertEqual(result.media_rows, 1)
        self.assertEqual(result.deleted_local, 1)
        self.assertEqual(result.deleted_oss, 1)
        self.assertTrue(result.deleted_db)
        self.assertEqual(client.deleted, [("art-bucket", "archive/artist/100/1.jpg")])
        self.assertFalse(path.exists())
        self.assertIsNone(self.db.get_artist("artist"))
        self.assertIsNone(self.db.get_media_item("100", 1))

    def test_delete_artist_api_requires_matching_confirmation(self):
        self.add_done_media()
        client = TestClient(create_app(self.config))

        rejected = client.request(
            "DELETE",
            "/api/artists/artist",
            json={"confirm_username": "wrong", "delete_local": True, "delete_oss": True},
        )

        self.assertEqual(rejected.status_code, 400)
        self.assertIsNotNone(self.db.get_artist("artist"))

    def test_delete_artist_api_removes_x_list_member(self):
        self.add_done_media()
        config = replace(self.config, realtime_list_id=123)
        membership = FakeListRemoval(success=True)
        client = TestClient(create_app(config, list_membership=membership))

        response = client.request(
            "DELETE",
            "/api/artists/artist",
            json={"confirm_username": "artist", "delete_local": False, "delete_oss": False},
        )

        payload = task_result(client, response)
        self.assertEqual(membership.calls, [{"101": "artist"}])
        self.assertEqual(
            payload["list_removal"],
            {
                "attempted": True,
                "success": True,
                "pending_retry": False,
                "list_id": "123",
                "user_id": "101",
                "error": None,
            },
        )
        self.assertIsNone(self.db.get_artist("artist"))
        self.assertEqual(self.db.list_pending_list_operations(), [])

    def test_delete_artist_api_records_failed_x_list_removal(self):
        self.add_done_media()
        config = replace(self.config, realtime_list_id=123)
        membership = FakeListRemoval(success=False, error="ListRemoveMember HTTP 429")
        client = TestClient(create_app(config, list_membership=membership))

        response = client.request(
            "DELETE",
            "/api/artists/artist",
            json={"confirm_username": "artist", "delete_local": False, "delete_oss": False},
        )

        payload = task_result(client, response)
        self.assertTrue(payload["list_removal"]["pending_retry"])
        self.assertIsNone(self.db.get_artist("artist"))
        pending = self.db.list_pending_list_operations(operation="remove", list_id="123")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["user_id"], "101")
        self.assertEqual(pending[0]["username"], "artist")
        self.assertEqual(pending[0]["last_error"], "ListRemoveMember HTTP 429")

    def test_config_validate_and_api_settings_redact_oss_secret(self):
        validation = validate_config(self.config)
        self.assertTrue(validation.ok)
        self.assertEqual(validation.oss["configured"], True)
        self.assertEqual(validation.oss["has_secret_access_key"], True)
        self.assertNotIn("secret-key", json.dumps(validation.__dict__))

        settings = TestClient(create_app(self.config)).get("/api/settings").json()
        self.assertEqual(settings["oss"]["configured"], True)
        self.assertNotIn("secret-key", json.dumps(settings))

    def test_backup_artist_import_export_and_redacted_accounts(self):
        self.db.upsert_artist("artist", "101", "Artist")
        export_path = self.root / "artists.json"
        export_artists(self.db, export_path)

        imported_db = ArchiveDb(self.root / "imported.db")
        result = import_artists(imported_db, export_path)
        self.assertEqual(result["imported"], 1)
        self.assertIsNotNone(imported_db.get_artist("artist"))

        backup_path = backup_database(self.config.app_db, self.root / "backup")
        self.assertTrue(backup_path.exists())

        add_cookie_account(self.db, username="reader", auth_token="secret-auth", ct0="secret-ct0")
        accounts_path = self.root / "accounts-redacted.json"
        export_accounts_redacted(self.db, accounts_path)
        text = accounts_path.read_text(encoding="utf-8")
        self.assertIn("reader", text)
        self.assertNotIn("secret-auth", text)
        self.assertNotIn("secret-ct0", text)


if __name__ == "__main__":
    unittest.main()
