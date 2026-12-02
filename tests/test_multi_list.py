from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.task_helpers import task_result
from tests.test_v08_console_api import make_config, make_item
from tests.test_v11_follow_candidates import FakeListMembership, cand
from tests.test_v12_realtime_list import FakeDownloader, FakeListClient
from x_art_archiver.api import create_app
from x_art_archiver.db import ArchiveDb
from x_art_archiver.list_membership import ListMembershipResult, ListMemberSnapshot
from x_art_archiver.services import fetch_realtime_list


OLD = 2064961551376003087
NEW = 2122349833709322339


class MultiListTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = replace(make_config(Path(temp.name)), realtime_list_id=OLD,
                              realtime_list_ids=(OLD, NEW), realtime_default_list_id=NEW)
        self.db = ArchiveDb(self.config.app_db)

    def add_candidate(self, uid="101", username="artist"):
        from x_art_archiver.services import import_following
        from tests.test_v11_follow_candidates import FakeFollowClient
        asyncio.run(import_following(db=self.db, client=FakeFollowClient([cand(uid, username)]),
                                     source_username="owner", limit=50))

    def test_candidate_default_explicit_and_confirmation(self):
        self.add_candidate()
        primary = FakeListMembership(successful_ids={"101"})
        expansion = FakeListMembership(successful_ids={"101"})
        with patch("x_art_archiver.api.RealtimeListMembership", return_value=primary) as factory:
            client = TestClient(create_app(self.config, list_membership=expansion))
            self.assertEqual(client.get("/api/realtime/lists").json(),
                             {"list_ids": [str(OLD), str(NEW)], "default_list_id": str(NEW)})
            url = "/api/candidates/submit-list"
            self.assertEqual(client.post(url, json={"list_id": "123", "user_ids": ["101"]}).status_code, 422)
            for value, expected in [(None, NEW), (str(OLD), OLD)]:
                payload = task_result(client, client.post(url, json={"list_id": value, "user_ids": ["101"]}))
                self.assertEqual(payload["list_id"], str(expected))
            self.assertEqual(primary.submit_calls, [{"101": "artist"}])
            self.assertEqual(expansion.submit_calls, [{"101": "artist"}])
            factory.assert_called_once_with(self.config, list_id=OLD)
            self.assertEqual(self.db.artist_list_ids("101"), ())
            task_result(client, client.post("/api/candidates/confirm-list",
                                            json={"list_id": str(OLD), "user_ids": ["101"]}))
            self.assertEqual(self.db.artist_list_ids("101"), (str(OLD),))

    def test_full_reconciliation_tracks_duplicate_members_and_overwrites_only_own_list(self):
        self.add_candidate()
        self.db.upsert_artist("elsewhere", "102", None)
        self.db.record_artist_list_members(str(OLD), ["102"])
        self.db.record_artist_list_members(str(NEW), ["102"])
        first = SimpleNamespace(list_member_snapshot=AsyncMock(return_value=ListMemberSnapshot(
            str(OLD), frozenset({"101"}), 1, 1, "2026-11-16T00:00:00+00:00", True)))
        second = SimpleNamespace(list_member_snapshot=AsyncMock(return_value=ListMemberSnapshot(
            str(NEW), frozenset({"101", "102"}), 1, 2, "2026-11-16T00:00:05+00:00", True)))
        with patch("x_art_archiver.api.RealtimeListMembership", return_value=first):
            client = TestClient(create_app(self.config, list_membership=second))
            data = task_result(client, client.post("/api/candidates/reconcile-list"))
        self.assertEqual(data["adopted"], 1)
        self.assertEqual(data["list_count"], 2)
        self.assertEqual(list(data["lists"]), [str(NEW), str(OLD)])
        self.assertEqual(self.db.artist_list_ids("101"), (str(OLD), str(NEW)))
        self.assertEqual(self.db.artist_list_ids("102"), (str(NEW),))
        for lid in (OLD, NEW):
            self.assertTrue((self.config.app_db.parent / f"candidate_list_snapshot_{lid}.json").is_file())

    def test_current_reconciliation_skips_old_list_when_expansion_finds_all(self):
        self.add_candidate()
        expansion = SimpleNamespace(list_member_snapshot=AsyncMock(return_value=ListMemberSnapshot(
            str(NEW), frozenset({"101"}), 1, 2, "2026-11-16T00:00:00+00:00", False)))
        with patch("x_art_archiver.api.RealtimeListMembership") as factory:
            client = TestClient(create_app(self.config, list_membership=expansion))
            data = task_result(client, client.post("/api/candidates/reconcile-current"))
            factory.assert_not_called()
        self.assertEqual(data["adopted"], 1)
        self.assertEqual(list(data["lists"]), [str(NEW)])
        self.assertEqual(self.db.artist_list_ids("101"), (str(NEW),))

    def test_delete_routes_only_to_recorded_list_without_scanning_members(self):
        self.db.upsert_artist("artist", "101", None)
        self.db.record_artist_list_members(str(OLD), ["101"])
        primary = SimpleNamespace(remove_members=AsyncMock(return_value={
            "101": ListMembershipResult("101", "artist", False, "write response missing")
        }))
        expansion = SimpleNamespace(remove_members=AsyncMock())
        with patch("x_art_archiver.api.RealtimeListMembership", return_value=primary):
            client = TestClient(create_app(self.config, list_membership=expansion))
            data = task_result(client, client.request("DELETE", "/api/artists/artist", json={
                "confirm_username": "artist", "delete_local": False, "delete_oss": False,
            }))
        primary.remove_members.assert_awaited_once_with({"101": "artist"}, verify=False)
        expansion.remove_members.assert_not_awaited()
        self.assertTrue(data["list_removal"]["pending_retry"])
        self.assertEqual(self.db.list_pending_list_operations()[0]["list_id"], str(OLD))

    def test_polling_two_lists_shares_window_and_deduplication_with_partial_failure(self):
        self.db.upsert_artist("artist", "101", None)
        event = SimpleNamespace(user_id="101", live_username="artist", display_name=None,
                                item=make_item("artist", "100"))

        class Client(FakeListClient):
            async def latest_list_media(self, **kwargs):
                async for item in super().latest_list_media(**kwargs):
                    yield item
                if kwargs["list_id"] == OLD:
                    raise RuntimeError("old list timed out")

        client = Client([event])
        downloader = FakeDownloader()
        result = asyncio.run(fetch_realtime_list(
            db=self.db, client=client, downloader=downloader, list_ids=(OLD, NEW),
            lookback_minutes=60, max_pages=0, include_videos=False,
        ))
        self.assertEqual([call["list_id"] for call in client.calls], [OLD, NEW])
        self.assertEqual(client.calls[0]["since"], client.calls[1]["since"])
        self.assertEqual([item.tweet_id for item in downloader.items], ["100"])
        self.assertEqual(result.list_failed, 1)
        self.assertIsNone(result.lists[str(NEW)]["error"])
        self.assertIn("old list timed out", result.lists[str(OLD)]["error"])
