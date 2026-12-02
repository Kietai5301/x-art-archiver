from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate
from x_art_archiver.services import schedule_run_once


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


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = ArchiveDb(self.root / "app.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_history_lifecycle(self):
        run_id = self.db.create_run("scheduled_incremental", run_id="run-1")
        self.db.finish_run(
            run_id,
            status="success",
            artists_processed=2,
            media_done=3,
            media_failed=0,
        )

        row = self.db.get_run("run-1")
        self.assertEqual(run_id, "run-1")
        self.assertEqual(row["mode"], "scheduled_incremental")
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["artists_processed"], 2)
        self.assertEqual(row["media_done"], 3)
        self.assertEqual(row["media_failed"], 0)
        self.assertIsNotNone(row["started_at"])
        self.assertIsNotNone(row["finished_at"])

    def test_schedule_run_once_records_success_and_respects_max_artists(self):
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
        client = FakeTwitterClient(users=users, media=media)
        downloader = FakeDownloader()

        result = asyncio.run(
            schedule_run_once(
                db=self.db,
                client=client,
                downloader=downloader,
                limit=10,
                max_artists=1,
                include_videos=False,
                delay_min=0,
                delay_max=0,
            )
        )

        self.assertEqual(client.resolved, [])
        self.assertEqual(client.fetched, ["artist1"])
        self.assertEqual([item.tweet_id for item in downloader.items], ["201"])
        self.assertEqual(result.status, "success")
        self.assertEqual(result.artists_total, 2)
        self.assertEqual(result.artists_processed, 1)
        self.assertEqual(result.media_done, 1)

        run = self.db.get_run(result.run_id)
        self.assertEqual(run["mode"], "scheduled_incremental")
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["artists_processed"], 1)
        self.assertEqual(run["media_done"], 1)

    def test_schedule_run_once_records_partial_on_artist_failure(self):
        self.db.upsert_artist("artist1", "101", "Artist One")
        self.db.upsert_artist("artist2", "102", "Artist Two")
        self.db.finish_init_full("artist1", "completed")
        self.db.finish_init_full("artist2", "completed")

        users = {
            "artist1": FakeUser("artist1", "101", "Artist One"),
            "artist2": FakeUser("artist2", "102", "Artist Two"),
        }
        media = {"artist1": [make_item("artist1", "201")]}
        client = FakeTwitterClient(users=users, media=media, failures={"artist2"})
        downloader = FakeDownloader()

        result = asyncio.run(
            schedule_run_once(
                db=self.db,
                client=client,
                downloader=downloader,
                limit=10,
                max_artists=None,
                include_videos=False,
                delay_min=0,
                delay_max=0,
            )
        )

        self.assertEqual(result.status, "partial")
        self.assertEqual(result.artists_processed, 2)
        self.assertEqual(result.artists_failed, 1)
        self.assertIn("artist2", result.errors)

        run = self.db.get_run(result.run_id)
        self.assertEqual(run["status"], "partial")
        self.assertEqual(run["artists_processed"], 2)
        self.assertEqual(run["media_done"], 1)
        self.assertIn("@artist2", run["error"])


if __name__ == "__main__":
    unittest.main()
