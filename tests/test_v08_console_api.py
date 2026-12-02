from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from x_art_archiver.api import create_app
from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate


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


class ConsoleApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_get_artist_by_user_id_detects_existing_across_handles(self):
        # Added as "oldhandle", later renamed to "newhandle" (same id).
        self.db.upsert_artist("oldhandle", "100", "Old", current_username="newhandle")
        existing = self.db.get_artist_by_user_id("100")
        self.assertIsNotNone(existing)
        self.assertEqual(existing["username"], "oldhandle")
        self.assertEqual(existing["current_username"], "newhandle")
        self.assertIsNone(self.db.get_artist_by_user_id("999"))

    def test_artist_usernames_history_endpoint(self):
        self.db.upsert_artist("oldhandle", "100", "Old")
        self.db.upsert_artist("oldhandle", "100", "Old", current_username="newhandle")

        client = TestClient(create_app(self.config))
        rows = client.get("/api/artists/oldhandle/usernames")
        self.assertEqual(rows.status_code, 200)
        handles = {r["username"] for r in rows.json()}
        self.assertEqual(handles, {"oldhandle", "newhandle"})
        missing = client.get("/api/artists/nope/usernames")
        self.assertEqual(missing.status_code, 404)

    def test_artist_detail_includes_media_counts_and_enablement_api(self):
        self.db.upsert_artist("artist", "101", "Artist")
        item = make_item("artist", "100")
        self.db.add_pending_media(item)
        self.db.mark_done(item, self.config.download_dir / "artist" / "100" / "1.jpg")
        failed = make_item("artist", "101")
        self.db.add_pending_media(failed)
        self.db.mark_failed(failed, "network timeout", error_type="network")

        client = TestClient(create_app(self.config))
        artist = client.get("/api/artists/artist").json()
        self.assertEqual(artist["username"], "artist")
        self.assertEqual(artist["media_count"], 1)
        self.assertEqual(artist["failed_count"], 1)

        artist_page = client.get("/api/artists").json()
        self.assertNotIn("media_count", artist_page["items"][0])
        self.assertNotIn("failed_count", artist_page["items"][0])

        disabled = client.post("/api/artists/artist/disable")
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(disabled.json()["enabled"], 0)

        enabled = client.post("/api/artists/artist/enable")
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(enabled.json()["enabled"], 1)

    def test_artist_list_search_sort_filter_and_pagination(self):
        self.db.upsert_artist("archive_alpha", "101", "Blue Studio", current_username="live_alpha")
        self.db.upsert_artist("beta", "102", "Amber Works")
        self.db.upsert_artist("gamma", "103", "Green Studio")
        with self.db.connect() as conn:
            conn.execute("UPDATE artists SET init_status = 'completed' WHERE username = 'archive_alpha'")

        client = TestClient(create_app(self.config))

        first_page = client.get(
            "/api/artists",
            params={"page": 1, "page_size": 2, "sort_by": "display_name", "sort_dir": "asc"},
        )
        self.assertEqual(first_page.status_code, 200)
        payload = first_page.json()
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["pages"], 2)
        self.assertEqual([row["username"] for row in payload["items"]], ["beta", "archive_alpha"])

        by_current_name = client.get("/api/artists", params={"search": "live_alpha"}).json()
        self.assertEqual([row["username"] for row in by_current_name["items"]], ["archive_alpha"])

        by_display_name = client.get("/api/artists", params={"search": "green studio"}).json()
        self.assertEqual([row["username"] for row in by_display_name["items"]], ["gamma"])

        completed = client.get("/api/artists", params={"init_status": "completed"}).json()
        self.assertEqual([row["username"] for row in completed["items"]], ["archive_alpha"])

        invalid_sort = client.get("/api/artists", params={"sort_by": "media_count"})
        self.assertEqual(invalid_sort.status_code, 400)

    def test_missing_media_has_separate_api_and_dashboard_count(self):
        self.db.upsert_artist("artist", "101", "Artist")
        missing = make_item("artist", "404")
        self.db.add_pending_media(missing)
        self.db.mark_failed(missing, "HTTPStatusError: 404 not found", http_status=404)

        client = TestClient(create_app(self.config))
        failed = client.get("/api/media/failed").json()
        missing_rows = client.get("/api/media/missing").json()
        dashboard = client.get("/api/dashboard").json()

        self.assertEqual(failed, [])
        self.assertEqual(missing_rows[0]["tweet_id"], "404")
        self.assertEqual(missing_rows[0]["status"], "missing")
        self.assertEqual(dashboard["media"]["missing"], 1)

    def test_media_gallery_and_file_endpoint(self):
        self.db.upsert_artist("artist", "101", "Artist")
        item = make_item("artist", "100")
        local_path = self.config.download_dir / "artist" / "100" / "1.jpg"
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"fake-image")
        self.db.add_pending_media(item)
        self.db.mark_done(
            item,
            local_path,
            content_length=10,
            content_type="image/jpeg",
            sha256="abc",
            file_ext=".jpg",
        )

        client = TestClient(create_app(self.config))
        media = client.get("/api/media", params={"username": "artist"}).json()
        self.assertEqual(media[0]["tweet_id"], "100")
        self.assertEqual(media[0]["preview_url"], "/api/media/file/100/1")
        self.assertNotIn("auth_token", str(media))

        file_response = client.get("/api/media/file/100/1")
        self.assertEqual(file_response.status_code, 200)
        self.assertEqual(file_response.content, b"fake-image")

    def test_media_gallery_filters_local_and_oss_storage(self):
        config = replace(
            self.config,
            oss_endpoint_url="https://example.r2.cloudflarestorage.com",
            oss_access_key_id="access-key",
            oss_secret_access_key="secret-key",
            oss_bucket="bucket",
            oss_region="auto",
        )
        self.db.upsert_artist("artist", "101", "Artist")
        local = make_item("artist", "100")
        local_path = config.download_dir / "artist" / "100" / "1.jpg"
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"local")
        self.db.add_pending_media(local)
        self.db.mark_done(local, local_path, content_type="image/jpeg", file_ext=".jpg")

        oss_only = make_item("artist", "101")
        oss_path = config.download_dir / "artist" / "101" / "1.jpg"
        oss_path.parent.mkdir(parents=True, exist_ok=True)
        oss_path.write_bytes(b"oss")
        self.db.add_pending_media(oss_only)
        self.db.mark_done(oss_only, oss_path, content_type="image/jpeg", file_ext=".jpg")
        self.db.mark_media_uploaded(
            "101",
            1,
            storage_provider="s3",
            bucket="bucket",
            object_key="archive/artist/101/1.jpg",
            etag="etag",
        )
        oss_path.unlink()
        self.db.clear_media_local_path("101", 1)

        client = TestClient(create_app(config))
        local_rows = client.get("/api/media", params={"username": "artist", "storage": "local"}).json()
        self.assertEqual([row["tweet_id"] for row in local_rows], ["100"])
        self.assertEqual(local_rows[0]["preview_url"], "/api/media/file/100/1")

        oss_rows = client.get("/api/media", params={"username": "artist", "storage": "oss"}).json()
        self.assertEqual([row["tweet_id"] for row in oss_rows], ["101"])
        self.assertIsNone(oss_rows[0]["preview_url"])
        self.assertEqual(oss_rows[0]["oss_preview_url"], "/api/media/oss/101/1")

    def test_tweet_gallery_pages_by_tweet_and_preserves_media_order(self):
        self.config.download_dir.mkdir()
        local = self.config.download_dir / "photo.jpg"
        local.write_bytes(b"image")
        for tweet_id, count in (("100", 1), ("200", 20), ("300", 2)):
            for index in reversed(range(1, count + 1)):
                item = make_item("artist", tweet_id, index)
                self.db.add_pending_media(item)
                self.db.mark_done(item, local, content_type="image/jpeg", file_ext=".jpg")
        with TestClient(create_app(self.config)) as client:
            first = client.get("/api/media/tweets", params={"limit": 2, "storage": "local"}).json()
            self.assertEqual([group["tweet_id"] for group in first["groups"]], ["300", "200"])
            self.assertEqual([row["media_index"] for row in first["groups"][1]["items"]], list(range(1, 21)))
            self.assertTrue(first["has_more"])
            last = client.get("/api/media/tweets", params={"limit": 2, "offset": 2}).json()
            self.assertEqual([group["tweet_id"] for group in last["groups"]], ["100"])
            self.assertFalse(last["has_more"])
            self.assertEqual(client.get("/api/media/tweets", params={"limit": 121}).status_code, 422)

    def test_tweet_gallery_filters_inside_each_group_without_writes(self):
        config = replace(self.config, oss_endpoint_url="https://example.invalid")
        config.download_dir.mkdir()
        path = config.download_dir / "present.jpg"
        path.write_bytes(b"image")
        missing = config.download_dir / "missing.jpg"
        for index, local, kind in ((1, path, "photo"), (2, missing, "photo"), (3, path, "video"), (4, missing, "photo")):
            item = replace(make_item("artist", "200", index), media_type=kind)
            self.db.add_pending_media(item)
            self.db.mark_done(item, local, file_ext=".jpg")
        self.db.mark_media_uploaded("200", 2, storage_provider="s3", bucket="bucket", object_key="second.jpg", etag=None)
        with TestClient(create_app(config)) as client:
            def items(**params):
                return client.get("/api/media/tweets", params=params).json()["groups"][0]["items"]

            self.assertEqual([i["media_index"] for i in items(username="@artist", media_type="photo")], [1, 2])
            self.assertEqual([i["media_index"] for i in items(storage="local")], [1, 3])
            oss = items(storage="oss")
            self.assertEqual(len(oss), 1)
            self.assertIsNone(oss[0]["preview_url"])
            self.assertEqual(oss[0]["oss_preview_url"], "/api/media/oss/200/2")
            self.assertEqual(client.get("/api/media/tweets", params={"date_from": "2026-01-02"}).json()["groups"], [])
        self.assertEqual(self.db.get_media_item("200", 2)["local_path"], str(missing))

    def test_settings_api_is_redacted(self):
        client = TestClient(create_app(self.config))
        settings = client.get("/api/settings").json()

        self.assertEqual(settings["fetch_limit"], 30)
        self.assertEqual(settings["download_concurrency"], 2)
        self.assertTrue(settings["app_db"].endswith("app.db"))
        self.assertNotIn("auth_token", str(settings))
        self.assertNotIn("ct0", str(settings))


if __name__ == "__main__":
    unittest.main()
