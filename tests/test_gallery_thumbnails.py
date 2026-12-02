from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from PIL import Image

from tests.test_v08_console_api import make_config, make_item
from x_art_archiver.api import create_app
from x_art_archiver.db import ArchiveDb
from x_art_archiver.thumbnails import ThumbnailCache, thumbnail_key
from x_art_archiver.web_auth import COOKIE_NAME


class GalleryThumbnailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)
        self.item = make_item("artist", "100")
        self.path = self.root / "100.png"
        self.url = "/api/media/thumbnail/100/1"
        self.db.add_pending_media(self.item)

    def test_local_thumbnail_validation_and_revoked_session(self):
        Image.new("RGBA", (2400, 1200), (255, 0, 0, 85)).save(self.path)
        self.db.mark_done(self.item, self.path)
        app = create_app(replace(self.config, web_auth_enabled=True))
        auth = app.state.web_auth
        password = "test-thumbnail-password"
        auth.set_password(password)
        with TestClient(app) as client:
            self.assertEqual(client.get(self.url).status_code, 401)
            client.cookies.set(COOKIE_NAME, auth.login(password, "test", "test", 1))
            card = client.get("/api/media/tweets?storage=local").json()["groups"][0]["items"][0]
            self.assertEqual(card["thumbnail_url"], self.url)
            original = client.get(card["preview_url"])
            self.assertEqual(original.content, self.path.read_bytes())
            self.assertEqual(original.headers["cache-control"], "no-store")
            small = client.get(self.url)
            self.assertEqual(small.headers["content-type"], "image/webp")
            self.assertEqual(small.headers["cache-control"], "private, no-cache")
            with Image.open(BytesIO(small.content)) as image:
                self.assertEqual(image.size, (640, 320))
                self.assertEqual(image.mode, "RGBA")
            conditional = {"If-None-Match": small.headers["etag"]}
            self.assertEqual(client.get(self.url, headers=conditional).status_code, 304)
            Image.new("RGB", (700, 480), "blue").save(self.path)
            updated = client.get(self.url, headers=conditional)
            self.assertEqual(updated.status_code, 200)
            self.assertNotEqual(updated.headers["etag"], small.headers["etag"])
            auth.revoke()
            rejected = client.get(self.url, headers=conditional)
            self.assertEqual(rejected.status_code, 401)
            self.assertEqual(rejected.headers["cache-control"], "no-store")

    def test_oss_uses_cached_preview_without_second_object_read(self):
        self.db.mark_done(self.item, self.path)
        self.db.mark_media_uploaded("100", 1, storage_provider="s3", bucket="test", object_key="a.png", etag="abc")
        self.db.clear_media_local_path("100", 1)
        data = BytesIO()
        Image.new("RGB", (1000, 1000), "purple").save(data, format="PNG")
        body = BytesIO(data.getvalue())
        s3 = Mock()
        s3.get_object.return_value = {"Body": body, "ContentLength": len(data.getvalue())}
        config = replace(self.config, oss_endpoint_url="https://example.invalid",
                         oss_bucket="test", oss_access_key_id="test", oss_secret_access_key="test")
        with patch("x_art_archiver.api.create_s3_client", return_value=s3), TestClient(create_app(config)) as client:
            self.assertEqual(client.get("/api/media/tweets?storage=oss").status_code, 200)
            s3.get_object.assert_not_called()
            first = client.get(self.url)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(client.get(self.url).content, first.content)
            self.assertTrue(body.closed)
            s3.get_object.assert_called_once_with(Bucket="test", Key="a.png")

    def test_invalid_photo_does_not_return_or_cache_original(self):
        self.path.write_bytes(b"not an image")
        self.db.mark_done(self.item, self.path)
        with TestClient(create_app(self.config)) as client:
            self.assertEqual(client.get(self.url).status_code, 422)
            self.assertEqual(client.get("/api/media/file/100/1").content, b"not an image")
        self.assertEqual(list((self.root / "gallery-thumbnails").glob("*.webp")), [])

    def test_cache_evicts_oldest_and_respects_both_limits(self):
        root = self.root / "cache"
        cache = ThumbnailCache(root, max_bytes=6, max_files=2)
        first, second, third = map(thumbnail_key, (1, 2, 3))
        cache.get(first, lambda: b"111")
        cache.get(second, lambda: b"22")
        self.assertEqual(cache.get(first, lambda: b"replacement"), b"111")
        cache.get(third, lambda: b"333")
        self.assertEqual({p.stem for p in root.glob("*.webp")}, {first, third})
        cache = ThumbnailCache(root, max_bytes=6, max_files=1)
        cache.get(thumbnail_key(4), lambda: b"4")
        self.assertEqual(len(list(root.glob("*"))), 1)
