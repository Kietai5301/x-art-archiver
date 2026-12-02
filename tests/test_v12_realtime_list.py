from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx

from x_art_archiver.bot_notifier import BotNotifier
from x_art_archiver.api import RealtimeListRangeRequest, RealtimeListRequest
from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.media import MediaCandidate
from x_art_archiver.services import fetch_realtime_following, fetch_realtime_list
from x_art_archiver.twitter_client import TwitterMediaClient, _list_timeline_tweet_entries


def make_config(root: Path) -> AppConfig:
    return AppConfig(
        twscrape_db=root / "accounts.db",
        app_db=root / "app.db",
        download_dir=root / "downloads",
        proxy=None,
        fetch_limit=30,
        download_concurrency=2,
        request_timeout_seconds=60,
    )


def make_item(
    username: str,
    tweet_id: str,
    media_index: int = 1,
    *,
    created_at: datetime | None = None,
) -> MediaCandidate:
    return MediaCandidate(
        username=username,
        tweet_id=tweet_id,
        tweet_url=f"https://x.com/{username}/status/{tweet_id}",
        tweet_created_at=created_at or datetime(2026, 1, 1, tzinfo=timezone.utc),
        media_index=media_index,
        media_type="photo",
        source_url=f"https://pbs.twimg.com/media/{tweet_id}.jpg",
        download_url=f"https://pbs.twimg.com/media/{tweet_id}?format=jpg&name=orig",
    )


class FakeListClient:
    def __init__(self, events):
        self.events = events
        self.calls = []

    async def latest_list_media(
        self,
        *,
        list_id,
        since,
        max_pages,
        include_videos,
        canonical_by_user_id,
        until=None,
    ):
        self.calls.append(
            {
                "list_id": list_id,
                "since": since,
                "max_pages": max_pages,
                "include_videos": include_videos,
                "canonical_by_user_id": dict(canonical_by_user_id),
                "until": until,
            }
        )
        for event in self.events:
            if event.user_id in canonical_by_user_id:
                yield event


class FakeHybridClient(FakeListClient):
    def __init__(self, events, individual_media):
        super().__init__(events)
        self.individual_media = individual_media
        self.individual_calls = []

    async def latest_media(
        self,
        username,
        limit,
        include_videos,
        stop_if_tweet_seen,
        store_username,
    ):
        self.individual_calls.append(
            {
                "username": username,
                "limit": limit,
                "store_username": store_username,
            }
        )
        for item in self.individual_media.get(store_username, []):
            yield item

    async def media_between(
        self,
        username,
        *,
        since,
        until,
        include_videos,
        store_username,
    ):
        self.individual_calls.append(
            {
                "username": username,
                "since": since,
                "until": until,
                "store_username": store_username,
            }
        )
        for item in self.individual_media.get(store_username, []):
            yield item


class FakeFollowingClient:
    def __init__(self, events):
        self.events = events
        self.calls = []

    async def latest_following_media(
        self,
        *,
        since,
        max_pages,
        include_videos,
        canonical_by_user_id,
    ):
        self.calls.append(
            {
                "since": since,
                "max_pages": max_pages,
                "include_videos": include_videos,
                "canonical_by_user_id": dict(canonical_by_user_id),
            }
        )
        for event in self.events:
            if event.user_id in canonical_by_user_id:
                yield event


class FakeDownloader:
    def __init__(self, db: ArchiveDb | None = None):
        self.db = db
        self.items: list[MediaCandidate] = []

    async def download_all(self, items: list[MediaCandidate]):
        self.items.extend(items)
        for item in items:
            path = Path("downloads") / item.username / item.tweet_id / f"{item.media_index}.jpg"
            path.parent.mkdir(parents=True, exist_ok=True)
            if self.db is not None:
                self.db.mark_done(item, path)
        return len(items), 0, 0


class FakeSearchApi:
    def __init__(self, tweets):
        self.tweets = tweets
        self.seen = 0

    async def search(self, query, limit):
        self.query = query
        self.limit = limit
        for tweet in self.tweets:
            self.seen += 1
            yield tweet


class FakeRawListApi:
    def __init__(self, pages):
        self.pages = pages
        self.seen_pages = 0

    async def list_timeline_raw(self, list_id, limit):
        self.list_id = list_id
        self.limit = limit
        for page in self.pages:
            self.seen_pages += 1
            yield SimpleNamespace(tweets=page)


class RealtimeListTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_realtime_requests_preserve_large_list_id_as_string(self):
        list_id = "2064961551376003087"
        realtime = RealtimeListRequest(list_id=list_id)
        backfill = RealtimeListRangeRequest(
            list_id=list_id,
            start_at="2026-09-08T12:00:00+08:00",
            end_at="2026-09-08T13:00:00+08:00",
        )

        self.assertEqual(realtime.list_id, list_id)
        self.assertEqual(backfill.list_id, list_id)

    def test_realtime_list_downloads_only_enabled_watchlist_artists(self):
        self.db.upsert_artist("artist", "101", "Artist")
        self.db.upsert_artist("disabled", "102", "Disabled")
        self.db.set_artist_enabled("disabled", False)
        client = FakeListClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist_live",
                    display_name="Artist Live",
                    item=make_item("artist", "100"),
                ),
                SimpleNamespace(
                    user_id="102",
                    live_username="disabled",
                    display_name="Disabled",
                    item=make_item("disabled", "200"),
                ),
            ]
        )
        downloader = FakeDownloader()

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=downloader,
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
            )
        )

        self.assertEqual(client.calls[0]["canonical_by_user_id"], {"101": "artist"})
        self.assertEqual(result.discovered, 1)
        self.assertEqual(result.new_or_retry, 1)
        self.assertEqual(result.matched_artists, 1)
        self.assertEqual(result.media_done, 1)
        self.assertEqual([item.tweet_id for item in downloader.items], ["100"])
        self.assertEqual(self.db.get_artist("artist")["current_username"], "artist_live")
        self.assertEqual(self.db.get_media_item("100", 1)["status"], "pending")
        self.assertIsNone(self.db.get_media_item("200", 1))

    def test_realtime_list_skips_existing_done_media(self):
        self.db.upsert_artist("artist", "101", "Artist")
        existing = make_item("artist", "100")
        self.db.add_pending_media(existing)
        self.db.mark_done(existing, self.config.download_dir / "artist" / "100" / "1.jpg")
        client = FakeListClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist",
                    display_name="Artist",
                    item=existing,
                )
            ]
        )
        downloader = FakeDownloader()

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=downloader,
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
            )
        )

        self.assertEqual(result.discovered, 1)
        self.assertEqual(result.new_or_retry, 0)
        self.assertEqual(result.skipped_existing, 1)
        self.assertEqual(result.media_done, 0)
        self.assertEqual(downloader.items, [])

    def test_realtime_list_recovers_all_pending_before_discovery(self):
        self.db.upsert_artist("artist", "101", "Artist")
        for item in (make_item("artist", "old-1"), make_item("artist", "old-2")):
            self.db.add_pending_media(item)
        client = FakeListClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist",
                    display_name="Artist",
                    item=make_item("artist", "new"),
                )
            ]
        )
        downloader = FakeDownloader(self.db)

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=downloader,
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
            )
        )

        self.assertEqual([item.tweet_id for item in downloader.items], ["old-1", "old-2", "new"])
        self.assertEqual(result.pending_selected, 2)
        self.assertEqual(result.pending_done, 2)
        self.assertEqual(result.new_or_retry, 3)
        self.assertEqual(result.media_done, 3)
        self.assertEqual(self.db.count_pending_media(), 0)

    def test_realtime_list_scans_before_pushing_recovered_pending(self):
        self.db.upsert_artist("artist", "101", "Artist")
        self.db.add_pending_media(make_item("artist", "old"))
        order = []

        class OrderedClient(FakeListClient):
            async def latest_list_media(self, **kwargs):
                order.append("scan")
                async for event in super().latest_list_media(**kwargs):
                    yield event

        async def handler(request: httpx.Request) -> httpx.Response:
            order.append("push")
            return httpx.Response(200, json={"ok": True, "media_sent": 2, "failed": 0})

        client = OrderedClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist",
                    display_name="Artist",
                    item=make_item("artist", "new"),
                )
            ]
        )
        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            max_items=12,
            transport=httpx.MockTransport(handler),
        )

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )

        self.assertEqual(order, ["scan", "push"])
        self.assertEqual(result.pending_done, 1)
        self.assertEqual(result.bot_pushed, 2)

    def test_realtime_list_scans_individual_source_and_skips_suspended(self):
        self.db.upsert_artist("list_artist", "101", "List Artist")
        self.db.upsert_artist("individual", "102", "Individual")
        self.db.upsert_artist("suspended", "103", "Suspended")
        self.db.set_artist_realtime_source("individual", "individual")
        self.db.set_artist_health_state("suspended", "suspended", "X account unavailable")
        client = FakeHybridClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="list_artist",
                    display_name="List Artist",
                    item=make_item("list_artist", "100"),
                ),
                SimpleNamespace(
                    user_id="102",
                    live_username="individual",
                    display_name="Individual",
                    item=make_item("individual", "ignored-list-event"),
                ),
            ],
            {"individual": [make_item("individual", "200")]},
        )
        downloader = FakeDownloader()

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=downloader,
                list_id=123,
                lookback_minutes=60,
                max_pages=0,
                include_videos=False,
                individual_limit=50,
            )
        )

        self.assertEqual(client.calls[0]["canonical_by_user_id"], {"101": "list_artist"})
        self.assertEqual(client.individual_calls, [{"username": "individual", "limit": 50, "store_username": "individual"}])
        self.assertEqual([item.tweet_id for item in downloader.items], ["100", "200"])
        self.assertEqual(result.individual_artists, 1)
        self.assertEqual(result.individual_failed, 0)
        self.assertEqual(result.media_done, 2)
        self.assertEqual(result.matched_artists, 2)

    def test_realtime_list_pushes_downloaded_media_via_queue(self):
        self.db.upsert_artist("artist", "101", "Artist")
        seen = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen["payload"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"ok": True, "media_sent": 1, "failed": 0})

        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            max_items=12,
            transport=httpx.MockTransport(handler),
        )
        client = FakeListClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist",
                    display_name="Artist",
                    item=make_item("artist", "700"),
                )
            ]
        )

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )

        self.assertEqual(result.bot_pushed, 1)
        self.assertEqual(result.bot_push_failed, 0)
        self.assertEqual(seen["payload"]["items"][0]["tweet_id"], "700")

        # Second pass must not re-push the same item (durable queue dedup).
        result2 = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=FakeListClient([]),
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )
        self.assertEqual(result2.bot_pushed, 0)

    def test_realtime_list_pushes_before_individual_scan_failure(self):
        self.db.upsert_artist("list_artist", "101", "List Artist")
        self.db.upsert_artist("individual", "102", "Individual")
        self.db.set_artist_realtime_source("individual", "individual")
        seen = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen["payload"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"ok": True, "media_sent": 1, "failed": 0})

        class FailingIndividualClient(FakeListClient):
            async def latest_media(self, *args, **kwargs):
                self.assert_list_was_pushed()
                if False:
                    yield None
                raise RuntimeError("individual queue unavailable")

            @staticmethod
            def assert_list_was_pushed():
                if "payload" not in seen:
                    raise AssertionError("individual scan started before List push")

        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            max_items=12,
            transport=httpx.MockTransport(handler),
        )
        client = FailingIndividualClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="list_artist",
                    display_name="List Artist",
                    item=make_item("list_artist", "701"),
                )
            ]
        )

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )

        self.assertEqual(seen["payload"]["items"][0]["tweet_id"], "701")
        self.assertEqual(result.bot_pushed, 1)
        self.assertEqual(result.individual_failed, 1)

    def test_realtime_following_uses_enabled_watchlist_as_filter(self):
        self.db.upsert_artist("artist", "101", "Artist")
        self.db.upsert_artist("disabled", "102", "Disabled")
        self.db.set_artist_enabled("disabled", False)
        client = FakeFollowingClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist_live",
                    display_name="Artist Live",
                    item=make_item("artist", "300"),
                ),
                SimpleNamespace(
                    user_id="102",
                    live_username="disabled",
                    display_name="Disabled",
                    item=make_item("disabled", "400"),
                ),
            ]
        )
        downloader = FakeDownloader()

        result = asyncio.run(
            fetch_realtime_following(
                db=self.db,
                client=client,
                downloader=downloader,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
            )
        )

        self.assertEqual(client.calls[0]["canonical_by_user_id"], {"101": "artist"})
        self.assertEqual(result.source, "following")
        self.assertEqual(result.discovered, 1)
        self.assertEqual(result.new_or_retry, 1)
        self.assertEqual(result.media_done, 1)
        self.assertEqual([item.tweet_id for item in downloader.items], ["300"])
        self.assertIsNone(self.db.get_media_item("400", 1))

    def test_realtime_following_pushes_new_media_to_bot_notifier(self):
        self.db.upsert_artist("artist", "101", "Artist")
        seen = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("authorization")
            seen["payload"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"ok": True, "media_sent": 1, "failed": 0})

        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            token="token-1",
            max_items=1,
            transport=httpx.MockTransport(handler),
        )
        client = FakeFollowingClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist",
                    display_name="Artist",
                    item=make_item("artist", "500"),
                )
            ]
        )

        result = asyncio.run(
            fetch_realtime_following(
                db=self.db,
                client=client,
                downloader=FakeDownloader(self.db),
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )

        self.assertEqual(result.bot_pushed, 1)
        self.assertEqual(result.bot_push_failed, 0)
        self.assertEqual(seen["authorization"], "Bearer token-1")
        self.assertEqual(seen["payload"]["content"], "")
        self.assertEqual(seen["payload"]["items"][0]["tweet_id"], "500")
        self.assertEqual(seen["payload"]["items"][0]["content"], "@artist\nhttps://x.com/artist/status/500")
        self.assertEqual(seen["payload"]["items"][0]["url"], "https://pbs.twimg.com/media/500.jpg")
        self.assertEqual(
            seen["payload"]["items"][0]["download_url"],
            "https://pbs.twimg.com/media/500?format=jpg&name=orig",
        )

        # Queue semantics: a second pass must not push the same item again.
        result2 = asyncio.run(
            fetch_realtime_following(
                db=self.db,
                client=FakeFollowingClient([]),
                downloader=FakeDownloader(self.db),
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )
        self.assertEqual(result2.bot_pushed, 0)

    def test_realtime_following_retries_unpushed_media_after_bot_outage(self):
        self.db.upsert_artist("artist", "101", "Artist")
        calls = {"count": 0}

        async def failing_then_ok(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if calls["count"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"ok": True, "media_sent": 1, "failed": 0})

        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            transport=httpx.MockTransport(failing_then_ok),
        )
        client = FakeFollowingClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="artist",
                    display_name="Artist",
                    item=make_item("artist", "600"),
                )
            ]
        )

        first = asyncio.run(
            fetch_realtime_following(
                db=self.db,
                client=client,
                downloader=FakeDownloader(self.db),
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )
        self.assertEqual(first.bot_pushed, 0)
        self.assertEqual(first.bot_push_failed, 1)

        # Next pass discovers nothing new but drains the unpushed backlog,
        # including items first ingested by other scans (bulk/watchlist).
        second = asyncio.run(
            fetch_realtime_following(
                db=self.db,
                client=FakeFollowingClient([]),
                downloader=FakeDownloader(self.db),
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )
        self.assertEqual(second.bot_pushed, 1)
        self.assertEqual(second.bot_push_failed, 0)

    def test_realtime_list_does_not_repeat_url_after_explicit_media_failure(self):
        self.db.upsert_artist("artist", "101", "Artist")
        calls = {"count": 0}

        async def failed_then_ok(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if calls["count"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "media_sent": 0,
                        "failed": 1,
                        "succeeded_keys": [],
                        "duplicate_keys": [],
                        "failed_keys": ["700:1"],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "media_sent": 1,
                    "failed": 0,
                    "succeeded_keys": ["700:1"],
                    "duplicate_keys": [],
                    "failed_keys": [],
                },
            )

        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            transport=httpx.MockTransport(failed_then_ok),
        )
        first = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=FakeListClient(
                    [
                        SimpleNamespace(
                            user_id="101",
                            live_username="artist",
                            display_name="Artist",
                            item=make_item("artist", "700"),
                        )
                    ]
                ),
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )

        self.assertEqual(first.bot_pushed, 0)
        self.assertEqual(first.bot_push_failed, 1)
        self.assertIsNotNone(self.db.get_media_item("700", 1)["bot_pushed_at"])

        second = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=FakeListClient([]),
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=15,
                max_pages=3,
                include_videos=False,
                notifier=notifier,
                push_backlog_minutes=10 * 365 * 24 * 60,
            )
        )

        self.assertEqual(second.bot_pushed, 0)
        self.assertEqual(second.bot_push_failed, 0)
        self.assertEqual(calls["count"], 1)
        self.assertIsNotNone(self.db.get_media_item("700", 1)["bot_pushed_at"])

    def test_bot_notifier_can_include_local_path_for_direct_file_upload(self):
        seen = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen["payload"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"ok": True, "media_sent": 1, "failed": 0})

        notifier = BotNotifier(
            url="http://bot.local/v1/x-art/media",
            transport=httpx.MockTransport(handler),
        )
        item = make_item("artist", "501")

        result = asyncio.run(
            notifier.notify_media([item], local_paths={("501", 1): self.root / "downloads" / "501.jpg"})
        )

        self.assertEqual(result.pushed, 1)
        self.assertEqual(seen["payload"]["items"][0]["local_path"], str(self.root / "downloads" / "501.jpg"))

    def test_latest_following_media_applies_local_scan_cap(self):
        tweets = [
            SimpleNamespace(
                id_str=str(index),
                date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            )
            for index in range(30)
        ]
        client = TwitterMediaClient.__new__(TwitterMediaClient)
        client.api = FakeSearchApi(tweets)
        client._tweet_media_candidates = lambda tweet, username, include_videos: [make_item(username, tweet.id_str)]

        async def collect():
            return [
                event
                async for event in client.latest_following_media(
                    since=datetime(2025, 1, 1, tzinfo=timezone.utc),
                    max_pages=1,
                    include_videos=False,
                    canonical_by_user_id={"101": "artist"},
                )
            ]

        events = asyncio.run(collect())
        self.assertEqual(len(events), 20)
        self.assertEqual(client.api.limit, 20)
        self.assertLessEqual(client.api.seen, 21)

    def test_latest_following_media_unlimited_pages_stops_at_since(self):
        tweets = [
            SimpleNamespace(
                id_str=str(index),
                date=datetime(2026, 1, 1, 0, 30 - index, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            )
            for index in range(25)
        ]
        tweets.append(
            SimpleNamespace(
                id_str="old",
                date=datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            )
        )
        client = TwitterMediaClient.__new__(TwitterMediaClient)
        client.api = FakeSearchApi(tweets)
        client._tweet_media_candidates = lambda tweet, username, include_videos: [make_item(username, tweet.id_str)]

        async def collect():
            return [
                event
                async for event in client.latest_following_media(
                    since=datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc),
                    max_pages=0,
                    include_videos=False,
                    canonical_by_user_id={"101": "artist"},
                )
            ]

        events = asyncio.run(collect())
        self.assertEqual(len(events), 21)
        self.assertEqual(client.api.limit, -1)
        self.assertEqual(client.api.seen, 22)
        self.assertEqual([event.item.tweet_id for event in events][-1], "20")

    def test_latest_following_media_bounded_scan_skips_out_of_order_old_tweets(self):
        tweets = [
            SimpleNamespace(
                id_str="new-1",
                date=datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            ),
            SimpleNamespace(
                id_str="old-noise",
                date=datetime(2025, 12, 1, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            ),
            SimpleNamespace(
                id_str="new-2",
                date=datetime(2026, 1, 1, 0, 29, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            ),
        ]
        client = TwitterMediaClient.__new__(TwitterMediaClient)
        client.api = FakeSearchApi(tweets)
        client._tweet_media_candidates = lambda tweet, username, include_videos: [make_item(username, tweet.id_str)]

        async def collect():
            return [
                event
                async for event in client.latest_following_media(
                    since=datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc),
                    max_pages=5,
                    include_videos=False,
                    canonical_by_user_id={"101": "artist"},
                )
            ]

        events = asyncio.run(collect())
        self.assertEqual([event.item.tweet_id for event in events], ["new-1", "new-2"])

    def test_list_entry_parser_ignores_nested_quoted_tweet(self):
        response = {
            "data": {
                "list": {
                    "timeline": {
                        "instructions": [
                            {
                                "entries": [
                                    {
                                        "entryId": "tweet-100",
                                        "content": {
                                            "itemContent": {
                                                "tweet_results": {
                                                    "result": {
                                                        "rest_id": "100",
                                                        "quoted_status_result": {
                                                            "result": {"rest_id": "old-quoted"}
                                                        },
                                                    }
                                                }
                                            }
                                        },
                                    },
                                    {
                                        "entryId": "cursor-bottom-1",
                                        "content": {"value": "cursor"},
                                    },
                                ]
                            }
                        ]
                    }
                }
            }
        }

        entries = list(_list_timeline_tweet_entries(response))

        self.assertEqual([tweet_id for tweet_id, _ in entries], ["100"])

    def test_list_entry_parser_includes_conversation_module_items(self):
        response = {
            "data": {
                "list": {
                    "timeline": {
                        "instructions": [
                            {
                                "entries": [
                                    {
                                        "entryId": "list-conversation-100",
                                        "content": {
                                            "entryType": "TimelineTimelineModule",
                                            "items": [
                                                {
                                                    "entryId": "conversationthread-100-tweet-100",
                                                    "item": {
                                                        "itemContent": {
                                                            "tweet_results": {
                                                                "result": {
                                                                    "rest_id": "100",
                                                                    "quoted_status_result": {
                                                                        "result": {"rest_id": "old-quoted"}
                                                                    },
                                                                }
                                                            }
                                                        }
                                                    },
                                                },
                                                {
                                                    "entryId": "conversationthread-100-tweet-101",
                                                    "item": {
                                                        "itemContent": {
                                                            "tweet_results": {
                                                                "result": {"rest_id": "101"}
                                                            }
                                                        }
                                                    },
                                                },
                                            ],
                                        },
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
        }

        entries = list(_list_timeline_tweet_entries(response))

        self.assertEqual([tweet_id for tweet_id, _ in entries], ["100", "101"])

    def test_latest_list_media_processes_full_page_before_time_stop(self):
        since = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)

        def item(tweet_id, minute, user_id):
            return SimpleNamespace(
                id_str=tweet_id,
                date=datetime(2026, 1, 1, 0, minute, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str=user_id, username=f"user-{user_id}", displayname="Artist"),
            )

        pages = [
            [item("old-noise", 0, "999"), item("new-1", 30, "101"), item("new-2", 29, "101")],
            [item("old-artist", 5, "101"), item("older-noise", 1, "999")],
            [item("must-not-scan", 28, "101")],
        ]
        client = TwitterMediaClient.__new__(TwitterMediaClient)
        client.api = FakeRawListApi(pages)
        client._tweet_media_candidates = lambda tweet, username, include_videos: [make_item(username, tweet.id_str)]

        async def collect():
            from unittest.mock import patch

            # The production parser is covered separately above; this test
            # isolates page-level time and watchlist handling.
            with patch(
                "x_art_archiver.twitter_client._parse_list_timeline_page",
                side_effect=lambda response: iter(response.tweets),
            ):
                return [
                    event
                    async for event in client.latest_list_media(
                        list_id=123,
                        since=since,
                        max_pages=0,
                        include_videos=False,
                        canonical_by_user_id={"101": "artist"},
                    )
                ]

        events = asyncio.run(collect())
        self.assertEqual([event.item.tweet_id for event in events], ["new-1", "new-2"])
        self.assertEqual(client.api.seen_pages, 2)
        self.assertEqual(client.api.limit, -1)

    def test_latest_list_media_filters_explicit_end_time(self):
        since = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
        until = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc)

        def item(tweet_id, minute):
            return SimpleNamespace(
                id_str=tweet_id,
                date=datetime(2026, 1, 1, 0, minute, tzinfo=timezone.utc),
                retweetedTweet=None,
                user=SimpleNamespace(id_str="101", username="artist", displayname="Artist"),
            )

        pages = [
            [item("too-new", 40), item("in-range", 25)],
            [item("too-old", 5)],
            [item("must-not-scan", 20)],
        ]
        client = TwitterMediaClient.__new__(TwitterMediaClient)
        client.api = FakeRawListApi(pages)
        client._tweet_media_candidates = lambda tweet, username, include_videos: [
            make_item(username, tweet.id_str, created_at=tweet.date)
        ]

        async def collect():
            from unittest.mock import patch

            with patch(
                "x_art_archiver.twitter_client._parse_list_timeline_page",
                side_effect=lambda response: iter(response.tweets),
            ):
                return [
                    event
                    async for event in client.latest_list_media(
                        list_id=123,
                        since=since,
                        until=until,
                        max_pages=0,
                        include_videos=False,
                        canonical_by_user_id={"101": "artist"},
                    )
                ]

        events = asyncio.run(collect())
        self.assertEqual([event.item.tweet_id for event in events], ["in-range"])
        self.assertEqual(client.api.seen_pages, 2)

    def test_explicit_range_pushes_old_list_and_individual_media(self):
        since = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        until = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
        self.db.upsert_artist("list_artist", "101", "List Artist")
        self.db.upsert_artist("individual", "102", "Individual")
        self.db.set_artist_realtime_source("individual", "individual")
        client = FakeHybridClient(
            [
                SimpleNamespace(
                    user_id="101",
                    live_username="list_artist",
                    display_name="List Artist",
                    item=make_item("list_artist", "range-list", created_at=since),
                )
            ],
            {
                "individual": [
                    make_item("individual", "range-individual", created_at=until),
                ]
            },
        )
        pushed = []

        async def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            keys = [f"{item['tweet_id']}:{item['media_index']}" for item in payload["items"]]
            pushed.extend(keys)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "media_sent": len(keys),
                    "failed": 0,
                    "succeeded_keys": keys,
                    "duplicate_keys": [],
                    "failed_keys": [],
                },
            )

        result = asyncio.run(
            fetch_realtime_list(
                db=self.db,
                client=client,
                downloader=FakeDownloader(self.db),
                list_id=123,
                lookback_minutes=60,
                max_pages=0,
                include_videos=False,
                notifier=BotNotifier(
                    url="http://bot.local/v1/x-art/media",
                    transport=httpx.MockTransport(handler),
                ),
                push_backlog_minutes=15,
                since_at=since,
                until_at=until,
            )
        )

        self.assertEqual(client.calls[0]["since"], since)
        self.assertEqual(client.calls[0]["until"], until)
        self.assertEqual(client.individual_calls[0]["since"], since)
        self.assertEqual(client.individual_calls[0]["until"], until)
        self.assertEqual(set(pushed), {"range-list:1", "range-individual:1"})
        self.assertEqual(result.bot_pushed, 2)
        self.assertEqual(result.media_done, 2)
        self.assertEqual(result.until_at, until.isoformat())


if __name__ == "__main__":
    unittest.main()
