from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate
from x_art_archiver.services import init_full


class NoAccountError(Exception):
    pass


@dataclass
class FakeUser:
    username: str
    id_str: str
    displayname: str


@dataclass
class FakePage:
    items: list[MediaCandidate]
    next_cursor: str | None
    tweet_count: int | None = None
    terminal: bool = True


class FakeTwitterClient:
    def __init__(
        self,
        user: FakeUser,
        pages_by_cursor: dict[str | None, list[FakePage]],
        account_available: bool = True,
        queue_locks: dict[str, str] | None = None,
        media_pages_error: Exception | None = None,
    ):
        self.user = user
        self.pages_by_cursor = pages_by_cursor
        self.start_cursors: list[str | None] = []
        self.media_page_usernames: list[str | None] = []
        self.media_page_user_ids: list[str | int | None] = []
        self.account_available = account_available
        self._queue_locks = queue_locks or {}
        self.media_pages_error = media_pages_error
        self.resolve_user_calls: list[str] = []

    async def resolve_user(self, username: str):
        self.resolve_user_calls.append(username)
        return self.user

    async def resolve_user_by_id(self, user_id):
        return self.user

    async def media_pages(
        self,
        username: str | None = None,
        cursor: str | None = None,
        include_videos: bool = False,
        *,
        user_id=None,
        store_username=None,
    ):
        self.media_page_usernames.append(username)
        self.media_page_user_ids.append(user_id)
        self.start_cursors.append(cursor)
        if self.media_pages_error is not None:
            raise self.media_pages_error
        for page in self.pages_by_cursor.get(cursor, []):
            yield page

    def queue_has_available_account(self, queue: str = "UserMedia") -> bool:
        return self.account_available

    def queue_locks(self, queue: str | None = None) -> dict[str, str]:
        if queue is None:
            return dict(self._queue_locks)
        return {queue: self._queue_locks[queue]} if queue in self._queue_locks else {}


class FakeDownloader:
    def __init__(self):
        self.items: list[MediaCandidate] = []

    async def download_all(self, items: list[MediaCandidate]):
        self.items.extend(items)
        return len(items), 0, 0


def make_item(tweet_id: str, username: str = "artist", media_index: int = 1) -> MediaCandidate:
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


class FullInitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = ArchiveDb(self.root / "app.db")
        self.user = FakeUser("artist", "100", "Artist")

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_init_skips_done_media_without_stopping(self):
        done_item = make_item("1")
        new_item = make_item("2")
        older_item = make_item("3")
        self.db.upsert_artist("artist", "100", "Artist")
        self.db.add_pending_media(done_item)
        self.db.mark_done(done_item, self.root / "done.jpg")

        client = FakeTwitterClient(
            self.user,
            {
                None: [
                    FakePage([done_item, new_item], next_cursor="cursor-2", tweet_count=2),
                    FakePage([older_item], next_cursor=None, tweet_count=1),
                ]
            },
        )
        downloader = FakeDownloader()

        result = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=downloader,
                username="artist",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=True,
            )
        )

        self.assertEqual([item.tweet_id for item in downloader.items], ["2", "3"])
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.pages_scanned, 2)
        self.assertEqual(result.media_skipped, 1)
        artist = self.db.get_artist("artist")
        self.assertEqual(artist["init_status"], "completed")

    def test_full_init_uses_current_username_but_keeps_canonical_storage_key(self):
        # Artist was first added under "oldhandle"; a known current handle has
        # already been recorded. The crawler continues by stable user id and
        # keeps storing media under the original canonical key.
        self.db.upsert_artist("oldhandle", "100", "Old Name")
        self.db.upsert_artist("oldhandle", "100", "Old Name", current_username="newhandle")
        renamed = FakeUser("newhandle", "100", "New Name")
        client = FakeTwitterClient(
            renamed,
            {None: [FakePage([make_item("1")], next_cursor=None, tweet_count=1)]},
        )

        result = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=FakeDownloader(),
                username="oldhandle",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=True,
            )
        )

        # Canonical key is unchanged; no username resolution is required.
        self.assertEqual(client.start_cursors, [None])
        self.assertEqual(client.resolve_user_calls, [])
        self.assertEqual(client.media_page_usernames, [None])
        self.assertEqual(client.media_page_user_ids, ["100"])
        self.assertEqual(result.username, "oldhandle")
        artist = self.db.get_artist("oldhandle")
        self.assertIsNotNone(artist)
        self.assertEqual(artist["user_id"], "100")
        self.assertEqual(artist["current_username"], "newhandle")
        # No split: the new handle does not become a separate artist row.
        self.assertIsNone(self.db.get_artist("newhandle"))
        handles = {r["username"] for r in self.db.list_artist_username_history("100")}
        self.assertEqual(handles, {"oldhandle", "newhandle"})

    def test_full_init_known_artist_does_not_spend_username_resolution_queue(self):
        self.db.upsert_artist("oldhandle", "100", "Old Name", current_username="newhandle")
        client = FakeTwitterClient(
            FakeUser("newhandle", "999", "Different User"),
            {None: [FakePage([make_item("1")], next_cursor=None, tweet_count=1)]},
        )

        result = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=FakeDownloader(),
                username="oldhandle",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=True,
            )
        )

        self.assertEqual(result.status, "completed")
        self.assertEqual(client.resolve_user_calls, [])
        self.assertEqual(client.media_page_user_ids, ["100"])

    def test_latest_known_tweet_uses_media_max_not_stale_column(self):
        self.db.upsert_artist("artist", "100", "Artist")

        def item(tweet_id: str, dt: datetime) -> MediaCandidate:
            return MediaCandidate(
                username="artist",
                tweet_id=tweet_id,
                tweet_url=f"https://x.com/artist/status/{tweet_id}",
                tweet_created_at=dt,
                media_index=1,
                media_type="photo",
                source_url="s",
                download_url="d",
            )

        self.db.add_pending_media(item("1", datetime(2025, 9, 18, tzinfo=timezone.utc)))
        self.db.add_pending_media(item("2", datetime(2026, 5, 31, tzinfo=timezone.utc)))

        # Simulate the stale-stored-column bug: force the column behind the
        # actual newest media item.
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE artists SET latest_known_tweet_at = ? WHERE username = ?",
                ("2025-09-18T00:00:00+00:00", "artist"),
            )

        expected = "2026-05-31T00:00:00+00:00"
        self.assertEqual(self.db.get_artist("artist")["latest_known_tweet_at"], expected)
        summaries = {a["username"]: a for a in self.db.list_artist_summaries()}
        self.assertEqual(summaries["artist"]["latest_known_tweet_at"], expected)
        listed = {a["username"]: a for a in self.db.list_artists()}
        self.assertEqual(listed["artist"]["latest_known_tweet_at"], expected)

    def test_full_init_clears_stale_scrape_error_and_health(self):
        self.db.upsert_artist("artist", "100", "Artist")
        # Simulate a stale failure (e.g. an old NoAccountError) that init_full
        # previously never cleared.
        self.db.mark_artist_error("artist", "NoAccountError: No account available for queue UserMedia")
        stale = self.db.get_artist("artist")
        self.assertIsNotNone(stale["last_error"])
        self.assertEqual(stale["health_state"], "failing")

        client = FakeTwitterClient(
            self.user,
            {None: [FakePage([make_item("1")], next_cursor=None, tweet_count=1)]},
        )

        result = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=FakeDownloader(),
                username="artist",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=True,
            )
        )

        self.assertEqual(result.status, "completed")
        artist = self.db.get_artist("artist")
        self.assertIsNone(artist["last_error"])
        self.assertEqual(artist["health_state"], "normal")
        self.assertIsNone(artist["health_reason"])
        self.assertEqual(artist["consecutive_failures"], 0)

    def test_full_init_pauses_at_max_pages_and_resumes_from_cursor(self):
        client = FakeTwitterClient(
            self.user,
            {
                None: [FakePage([make_item("1")], next_cursor="cursor-1", tweet_count=1)],
                "cursor-1": [
                    FakePage([make_item("2")], next_cursor="cursor-2", tweet_count=1),
                    FakePage([make_item("3")], next_cursor=None, tweet_count=1),
                ],
            },
        )
        downloader = FakeDownloader()

        first = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=downloader,
                username="artist",
                max_pages=1,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=True,
            )
        )
        self.assertEqual(first.status, "paused")
        self.assertEqual(self.db.get_artist("artist")["init_last_cursor"], "cursor-1")

        second = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=downloader,
                username="artist",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=False,
            )
        )

        self.assertEqual(client.start_cursors, [None, "cursor-1"])
        self.assertEqual([item.tweet_id for item in downloader.items], ["1", "2", "3"])
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.pages_scanned, 3)
        self.assertIsNone(self.db.get_artist("artist")["init_last_cursor"])

        third = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=downloader,
                username="artist",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=False,
            )
        )
        self.assertEqual(client.start_cursors, [None, "cursor-1"])
        self.assertEqual(third.status, "completed")

    def test_full_init_pauses_when_generator_stops_after_next_cursor(self):
        client = FakeTwitterClient(
            self.user,
            {
                None: [FakePage([make_item("1")], next_cursor="cursor-1", tweet_count=1)],
            },
        )
        downloader = FakeDownloader()

        result = asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=downloader,
                username="artist",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=True,
            )
        )

        self.assertEqual(result.status, "paused")
        self.assertEqual(result.next_cursor, "cursor-1")
        self.assertEqual(self.db.get_artist("artist")["init_last_cursor"], "cursor-1")

    def _seed_paused_with_cursor(self):
        self.db.upsert_artist("artist", "100", "Artist")
        self.db.start_init_full("artist", restart=True)
        self.db.update_init_full_progress(
            "artist",
            cursor="cursor-1",
            pages_scanned=1,
            media_found=1,
        )
        self.db.finish_init_full("artist", "paused")

    def _run_resume(self, client):
        return asyncio.run(
            init_full(
                db=self.db,
                client=client,
                downloader=FakeDownloader(),
                username="artist",
                max_pages=5,
                max_tweets=10,
                include_videos=False,
                delay_min=0,
                delay_max=0,
                restart=False,
            )
        )

    def test_full_init_blocks_when_saved_cursor_returns_no_pages_and_accounts_locked(self):
        self._seed_paused_with_cursor()
        client = FakeTwitterClient(self.user, {"cursor-1": []}, account_available=False)

        result = self._run_resume(client)

        artist = self.db.get_artist("artist")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(artist["init_status"], "blocked")
        self.assertEqual(artist["init_last_cursor"], "cursor-1")
        self.assertIn("rate-limited", artist["init_last_error"])

    def test_full_init_no_account_error_records_queue_lock_time(self):
        self.db.upsert_artist("artist", "100", "Artist")
        client = FakeTwitterClient(
            self.user,
            {None: []},
            account_available=False,
            queue_locks={"UserMedia": "2026-06-12 17:26:52"},
            media_pages_error=NoAccountError("No account available for queue UserMedia"),
        )

        with self.assertRaises(NoAccountError):
            asyncio.run(
                init_full(
                    db=self.db,
                    client=client,
                    downloader=FakeDownloader(),
                    username="artist",
                    max_pages=1,
                    max_tweets=0,
                    include_videos=False,
                    delay_min=0,
                    delay_max=0,
                    restart=False,
                )
            )

        artist = self.db.get_artist("artist")
        self.assertEqual(artist["init_status"], "failed")
        self.assertIn('locks={"UserMedia": "2026-06-12 17:26:52"}', artist["init_last_error"])
        self.assertIn("X 抓取额度暂时不可用", artist["last_error"])

    def test_full_init_completes_when_saved_cursor_returns_no_pages_and_account_available(self):
        self._seed_paused_with_cursor()
        # account is available -> a silent zero-page resume means X reached the
        # end of the timeline, not a rate-limit block.
        client = FakeTwitterClient(self.user, {"cursor-1": []}, account_available=True)

        result = self._run_resume(client)

        artist = self.db.get_artist("artist")
        self.assertEqual(result.status, "completed")
        self.assertEqual(artist["init_status"], "completed")
        self.assertIsNone(artist["init_last_cursor"])
        self.assertIsNone(artist["init_last_error"])

    def test_full_init_completes_when_saved_cursor_returns_empty_tail_page(self):
        self._seed_paused_with_cursor()
        client = FakeTwitterClient(
            self.user,
            {"cursor-1": [FakePage([], next_cursor="cursor-2", tweet_count=0, terminal=False)]},
            account_available=True,
        )

        result = self._run_resume(client)

        artist = self.db.get_artist("artist")
        self.assertEqual(result.status, "completed")
        self.assertEqual(artist["init_status"], "completed")
        self.assertIsNone(result.next_cursor)
        self.assertIsNone(artist["init_last_cursor"])

    def test_full_init_completes_when_saved_cursor_repeats(self):
        self._seed_paused_with_cursor()
        client = FakeTwitterClient(
            self.user,
            {"cursor-1": [FakePage([], next_cursor="cursor-1", tweet_count=0, terminal=False)]},
            account_available=True,
        )

        result = self._run_resume(client)

        artist = self.db.get_artist("artist")
        self.assertEqual(result.status, "completed")
        self.assertEqual(artist["init_status"], "completed")
        self.assertIsNone(result.next_cursor)
        self.assertIsNone(artist["init_last_cursor"])


if __name__ == "__main__":
    unittest.main()
