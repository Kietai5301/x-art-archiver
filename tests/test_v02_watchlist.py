from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate
from x_art_archiver.services import fetch_watchlist


@dataclass
class FakeUser:
    username: str
    id_str: str
    displayname: str


class FakeTwitterClient:
    def __init__(self, users: dict[str, FakeUser], media: dict[str, list[MediaCandidate]], failures=None):
        self.users = users
        self.media = media
        self.failures = set(failures or [])
        self.resolved: list[str] = []
        self.fetched: list[str] = []

    async def resolve_user(self, username: str):
        username = username.lstrip("@")
        self.resolved.append(username)
        if username in self.failures:
            raise RuntimeError(f"resolve failed: {username}")
        return self.users[username]

    async def resolve_user_by_id(self, user_id):
        for handle, user in self.users.items():
            if user.id_str == str(user_id):
                return await self.resolve_user(handle)
        raise RuntimeError(f"X user not found for id: {user_id}")

    async def latest_media(
        self,
        username: str | None = None,
        limit: int = -1,
        include_videos: bool = False,
        stop_if_tweet_seen=None,
        *,
        user_id=None,
        store_username=None,
    ):
        key = (store_username or username or "").lstrip("@")
        self.fetched.append(key)
        if key in self.failures:
            raise RuntimeError(f"fetch failed: {key}")
        count = 0
        for item in self.media.get(key, []):
            if stop_if_tweet_seen is not None and stop_if_tweet_seen(item.username, item.tweet_id):
                break
            count += 1
            if count > limit:
                break
            yield item


class FakeDownloader:
    def __init__(self):
        self.items: list[MediaCandidate] = []

    async def download_all(self, items: list[MediaCandidate]):
        self.items.extend(items)
        return len(items), 0, 0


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


class WatchlistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = ArchiveDb(self.root / "app.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_artist_lifecycle(self):
        self.db.upsert_artist("artist1", "101", "Artist One")
        self.db.upsert_artist("artist2", "102", "Artist Two")
        self.db.set_artist_enabled("artist2", False)

        artists = self.db.list_artists()
        self.assertEqual([row["username"] for row in artists], ["artist1", "artist2"])
        self.assertEqual(artists[0]["enabled"], 1)
        self.assertEqual(artists[1]["enabled"], 0)

        enabled = self.db.list_enabled_artists()
        self.assertEqual([row["username"] for row in enabled], ["artist1"])

        self.db.set_artist_enabled("artist2", True)
        enabled = self.db.list_enabled_artists()
        self.assertEqual([row["username"] for row in enabled], ["artist1", "artist2"])

        self.db.finish_init_full("artist1", "completed")
        ready = self.db.list_incremental_ready_artists()
        self.assertEqual([row["username"] for row in ready], ["artist1"])

    def test_v01_artist_schema_is_migrated(self):
        old_db = self.root / "old.db"
        conn = sqlite3.connect(old_db)
        conn.execute(
            """
            CREATE TABLE artists (
                username TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                display_name TEXT,
                last_checked_at TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO artists(username, user_id, display_name, last_checked_at) VALUES (?, ?, ?, ?)",
            ("old_artist", "100", "Old Artist", None),
        )
        conn.commit()
        conn.close()

        migrated = ArchiveDb(old_db)
        rows = migrated.list_artists()
        self.assertEqual(rows[0]["username"], "old_artist")
        self.assertEqual(rows[0]["enabled"], 1)
        self.assertIsNone(rows[0]["last_success_at"])

    def test_fetch_watchlist_skips_disabled_and_continues_after_failure(self):
        self.db.upsert_artist("artist1", "101", "Artist One")
        self.db.upsert_artist("artist2", "102", "Artist Two")
        self.db.upsert_artist("artist3", "103", "Artist Three")
        self.db.set_artist_enabled("artist2", False)
        self.db.finish_init_full("artist1", "completed")
        self.db.finish_init_full("artist3", "completed")

        users = {
            "artist1": FakeUser("artist1", "101", "Artist One"),
            "artist2": FakeUser("artist2", "102", "Artist Two"),
            "artist3": FakeUser("artist3", "103", "Artist Three"),
        }
        media = {
            "artist1": [make_item("artist1", "201")],
            "artist3": [make_item("artist3", "301")],
        }
        client = FakeTwitterClient(users=users, media=media, failures={"artist3"})
        downloader = FakeDownloader()

        result = asyncio.run(
            fetch_watchlist(
                db=self.db,
                client=client,
                downloader=downloader,
                limit=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                continue_on_error=True,
            )
        )

        self.assertEqual(client.resolved, [])
        self.assertEqual(client.fetched, ["artist1", "artist3"])
        self.assertEqual([item.tweet_id for item in downloader.items], ["201"])
        self.assertEqual(result.artists_processed, 2)
        self.assertEqual(result.artists_failed, 1)
        self.assertEqual(result.media_done, 1)
        self.assertIn("artist3", result.errors)

    def test_fetch_watchlist_skips_artists_without_completed_full_init(self):
        self.db.upsert_artist("ready", "101", "Ready")
        self.db.upsert_artist("not_started", "102", "Not Started")
        self.db.upsert_artist("paused", "103", "Paused")
        self.db.finish_init_full("ready", "completed")
        self.db.update_init_full_progress("paused", cursor="cursor-1", pages_scanned=1, media_found=1)
        self.db.finish_init_full("paused", "paused")

        users = {
            "ready": FakeUser("ready", "101", "Ready"),
            "not_started": FakeUser("not_started", "102", "Not Started"),
            "paused": FakeUser("paused", "103", "Paused"),
        }
        media = {"ready": [make_item("ready", "201")]}
        client = FakeTwitterClient(users=users, media=media)
        downloader = FakeDownloader()

        result = asyncio.run(
            fetch_watchlist(
                db=self.db,
                client=client,
                downloader=downloader,
                limit=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                continue_on_error=True,
            )
        )

        self.assertEqual(client.resolved, [])
        self.assertEqual(client.fetched, ["ready"])
        self.assertEqual(result.artists_total, 1)
        self.assertEqual(result.artists_processed, 1)


if __name__ == "__main__":
    unittest.main()
