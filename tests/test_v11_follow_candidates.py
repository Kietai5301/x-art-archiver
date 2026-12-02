from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from x_art_archiver.api import create_app
from x_art_archiver.candidates import score_candidate
from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.list_membership import ListMembershipResult, ListMemberSnapshot
from x_art_archiver.services import (
    adopt_candidates,
    ignore_candidates,
    import_following,
    restore_candidates,
)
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
    )


class FakeFollowClient:
    def __init__(self, following: list[dict]):
        self.following = following
        self.calls: list[str | None] = []

    async def list_following(self, source_username=None, *, source_user_id=None, limit=-1):
        self.calls.append(source_username)
        for cand in self.following:
            yield cand


class FakeListMembership:
    def __init__(
        self,
        successful_ids: set[str] | None = None,
        error: str = "cannot add member",
        snapshot_ids: set[str] | None = None,
        snapshot_error: Exception | None = None,
    ):
        self.successful_ids = successful_ids or set()
        self.error = error
        self.snapshot_ids = snapshot_ids or set()
        self.snapshot_error = snapshot_error
        self.calls: list[dict[str, str]] = []
        self.submit_calls: list[dict[str, str]] = []

    async def add_members(self, artists: dict[str, str]):
        self.calls.append(dict(artists))
        return {
            user_id: ListMembershipResult(
                user_id=user_id,
                username=username,
                success=user_id in self.successful_ids,
                error=None if user_id in self.successful_ids else self.error,
            )
            for user_id, username in artists.items()
        }

    async def submit_members(self, artists: dict[str, str]):
        self.submit_calls.append(dict(artists))
        return {
            user_id: ListMembershipResult(
                user_id=user_id,
                username=username,
                success=user_id in self.successful_ids,
                error=None if user_id in self.successful_ids else self.error,
            )
            for user_id, username in artists.items()
        }

    async def list_member_snapshot(self, progress=None, *, stop_when_found=None):
        if self.snapshot_error is not None:
            raise self.snapshot_error
        if progress is not None:
            progress(1, len(self.snapshot_ids), len(self.snapshot_ids))
        complete = not (
            stop_when_found
            and {str(user_id) for user_id in stop_when_found} <= self.snapshot_ids
        )
        return ListMemberSnapshot(
            list_id="123",
            member_ids=frozenset(self.snapshot_ids),
            pages=1,
            reported_count=len(self.snapshot_ids),
            scanned_at="2026-08-29T00:00:00+00:00",
            complete=complete,
        )


class FakeResolveClient:
    async def resolve_user(self, username: str):
        return SimpleNamespace(
            username=username.lstrip("@"),
            id_str="900",
            displayname="Manual Artist",
        )


def cand(user_id, username, *, bio="", links=None, media=0, statuses=0, followers=0):
    return {
        "user_id": user_id,
        "username": username,
        "display_name": username.title(),
        "bio": bio,
        "links": links or [],
        "media_count": media,
        "followers_count": followers,
        "statuses_count": statuses,
    }


class ScoringTests(unittest.TestCase):
    def test_art_link_and_keyword_score_high(self):
        s = score_candidate(
            bio="freelance illustrator, commissions open",
            links=["https://www.pixiv.net/users/123"],
            media_count=400,
            statuses_count=500,
        )
        self.assertGreaterEqual(s.score, 80)
        self.assertEqual(s.art_links, ["https://www.pixiv.net/users/123"])
        self.assertIn("illustrator", s.matched_keywords)

    def test_plain_account_scores_low(self):
        s = score_candidate(bio="just here for memes", links=["https://example.com"], media_count=2, statuses_count=900)
        self.assertEqual(s.score, 0)
        self.assertEqual(s.art_links, [])

    def test_japanese_keyword_detected(self):
        s = score_candidate(bio="イラスト描いてます", links=[], media_count=10, statuses_count=10)
        self.assertIn("イラスト", s.matched_keywords)


class ImportFollowingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ArchiveDb(Path(self.tmp.name) / "app.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _import(self, following):
        client = FakeFollowClient(following)
        return asyncio.run(
            import_following(db=self.db, client=client, source_username="me", limit=-1)
        )

    def test_import_scores_and_skips_existing_artist(self):
        # "200" is already an artist on the watchlist.
        self.db.upsert_artist("already", "200", "Already")
        following = [
            cand("100", "painter", bio="illustrator", links=["https://skeb.jp/@painter"], media=300, statuses=400),
            cand("200", "already", media=10, statuses=10),
            cand("300", "randomguy", bio="cat lover", media=1, statuses=500),
        ]

        result = self._import(following)

        self.assertEqual(result["total"], 3)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["skipped_existing"], 1)
        items = self.db.list_follow_candidates("new")
        # sorted by score desc -> painter (art link + keyword) first
        self.assertEqual([r["username"] for r in items], ["painter", "randomguy"])
        self.assertGreater(items[0]["score"], items[1]["score"])

    def test_reimport_is_idempotent_and_skips_decided(self):
        following = [
            cand("100", "painter", bio="illustrator", media=300, statuses=400),
            cand("300", "randomguy", media=1, statuses=500),
        ]
        self._import(following)

        # Adopt one, ignore the other.
        self.assertEqual(adopt_candidates(self.db, ["100"]), 1)
        self.assertEqual(ignore_candidates(self.db, ["300"]), 1)

        # Adopted candidate becomes a real artist; neither stays in the "new" list.
        self.assertIsNotNone(self.db.get_artist("painter"))
        self.assertEqual(self.db.get_follow_candidate("100")["status"], "adopted")
        self.assertEqual(self.db.get_follow_candidate("300")["status"], "ignored")
        self.assertEqual(self.db.list_follow_candidates("new"), [])

        # Re-import: adopted is now an artist (skipped_existing), ignored is skipped_decided.
        result = self._import(following)
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["skipped_existing"], 1)
        self.assertEqual(result["skipped_decided"], 1)

    def test_adopt_unknown_candidate_is_noop(self):
        self.assertEqual(adopt_candidates(self.db, ["999"]), 0)

    def test_restore_undoes_ignore(self):
        following = [
            cand("100", "painter", bio="illustrator", media=300, statuses=400),
            cand("300", "randomguy", media=1, statuses=500),
        ]
        self._import(following)
        # Accidentally ignore everything.
        ignore_candidates(self.db, ["100", "300"])
        self.assertEqual(self.db.list_follow_candidates("new"), [])
        self.assertEqual(self.db.count_follow_candidates().get("ignored"), 2)

        restored = restore_candidates(self.db, ["100", "300"])
        self.assertEqual(restored, 2)
        back = {r["username"] for r in self.db.list_follow_candidates("new")}
        self.assertEqual(back, {"painter", "randomguy"})
        self.assertIsNone(self.db.get_follow_candidate("100")["decided_at"])


class CandidatesApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(Path(self.tmp.name))
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, user_id, username, score):
        self.db.upsert_follow_candidate(
            user_id=user_id, username=username, display_name=username, bio="",
            media_count=0, followers_count=0, statuses_count=0, links=[],
            score=score, signals=None, source="me",
        )

    def test_list_submit_confirm_ignore_endpoints(self):
        self._seed("100", "painter", 80)
        self._seed("300", "randomguy", 5)
        membership = FakeListMembership({"100"})
        client = TestClient(create_app(self.config, list_membership=membership))

        listed = client.get("/api/candidates").json()
        self.assertEqual([c["username"] for c in listed["items"]], ["painter", "randomguy"])
        self.assertEqual(listed["counts"]["new"], 2)

        submitted = task_result(client, client.post("/api/candidates/submit-list", json={"user_ids": ["100"]}))
        self.assertEqual(
            submitted,
            {"submitted": 1, "request_ok": 1, "pending_confirmation": 1, "warnings": {}},
        )
        self.assertEqual(membership.submit_calls, [{"100": "painter"}])
        self.assertIsNone(self.db.get_artist("painter"))
        pending = self.db.get_follow_candidate("100")
        self.assertEqual(pending["status"], "new")
        self.assertIsNotNone(pending["list_add_checked_at"])

        confirmed = task_result(client, client.post("/api/candidates/confirm-list", json={"user_ids": ["100"]}))
        self.assertEqual(confirmed, {"confirmed": 1, "adopted": 1})
        self.assertIsNotNone(self.db.get_artist("painter"))
        self.assertEqual(self.db.get_artist("painter")["realtime_source"], "list")

        ignored = task_result(client, client.post("/api/candidates/ignore", json={"user_ids": ["300"]}))
        self.assertEqual(ignored, {"ignored": 1})

        after = client.get("/api/candidates").json()
        self.assertEqual(after["items"], [])
        self.assertEqual(after["counts"].get("adopted"), 1)
        self.assertEqual(after["counts"].get("ignored"), 1)

    def test_candidate_list_failure_keeps_candidate_pending(self):
        self._seed("100", "painter", 80)
        membership = FakeListMembership(error="member settings reject add")
        client = TestClient(create_app(self.config, list_membership=membership))

        response = client.post("/api/candidates/submit-list", json={"user_ids": ["100"]})

        payload = task_result(client, response)
        self.assertEqual(payload["submitted"], 1)
        self.assertEqual(payload["request_ok"], 0)
        self.assertEqual(payload["pending_confirmation"], 1)
        self.assertIsNone(self.db.get_artist("painter"))
        candidate = self.db.get_follow_candidate("100")
        self.assertEqual(candidate["status"], "new")
        self.assertEqual(candidate["list_add_error"], "member settings reject add")

    def test_complete_list_reconciliation_adopts_only_matching_candidates(self):
        self._seed("100", "painter", 80)
        self._seed("300", "randomguy", 5)
        membership = FakeListMembership(snapshot_ids={"100", "999"})
        client = TestClient(create_app(self.config, list_membership=membership))

        payload = task_result(client, client.post("/api/candidates/reconcile-list", json={}))

        self.assertEqual(payload["list_count"], 2)
        self.assertEqual(payload["candidates_checked"], 2)
        self.assertEqual(payload["matched"], 1)
        self.assertEqual(payload["adopted"], 1)
        self.assertEqual(payload["remaining"], 1)
        artist = self.db.get_artist("painter")
        self.assertIsNotNone(artist)
        self.assertEqual(artist["enabled"], 1)
        self.assertEqual(artist["realtime_source"], "list")
        self.assertEqual(self.db.get_follow_candidate("100")["status"], "adopted")
        self.assertEqual(self.db.get_follow_candidate("300")["status"], "new")
        snapshot_path = self.config.app_db.parent / "candidate_list_snapshot.json"
        self.assertTrue(snapshot_path.exists())

    def test_current_candidate_reconciliation_stops_after_targets_are_found(self):
        self._seed("100", "painter", 80)
        membership = FakeListMembership(snapshot_ids={"100", "999"})
        client = TestClient(create_app(self.config, list_membership=membership))

        payload = task_result(client, client.post("/api/candidates/reconcile-current", json={}))

        self.assertEqual(payload["targets"], 1)
        self.assertEqual(payload["matched"], 1)
        self.assertEqual(payload["adopted"], 1)
        self.assertEqual(payload["remaining"], 0)
        self.assertFalse(payload["full_scan"])
        self.assertEqual(self.db.get_follow_candidate("100")["status"], "adopted")
        self.assertEqual(self.db.get_artist("painter")["realtime_source"], "list")

    def test_failed_list_reconciliation_keeps_all_candidates_pending(self):
        self._seed("100", "painter", 80)
        membership = FakeListMembership(snapshot_error=RuntimeError("incomplete list snapshot"))
        client = TestClient(create_app(self.config, list_membership=membership))

        response = client.post("/api/candidates/reconcile-list", json={})
        self.assertEqual(response.status_code, 202)
        task_id = response.json()["task_id"]
        for _ in range(200):
            snapshot = client.get(f"/api/progress/{task_id}").json()
            if not snapshot["active"]:
                break
            import time
            time.sleep(0.01)

        self.assertEqual(snapshot["phase"], "failed")
        self.assertIn("incomplete list snapshot", snapshot["error"])
        self.assertIsNone(self.db.get_artist("painter"))
        self.assertEqual(self.db.get_follow_candidate("100")["status"], "new")

    def test_legacy_adopt_route_is_submit_only(self):
        self._seed("100", "painter", 80)
        membership = FakeListMembership({"100"})
        client = TestClient(create_app(self.config, list_membership=membership))

        payload = task_result(client, client.post("/api/candidates/adopt", json={"user_ids": ["100"]}))

        self.assertEqual(payload["submitted"], 1)
        self.assertIsNone(self.db.get_artist("painter"))
        self.assertEqual(self.db.get_follow_candidate("100")["status"], "new")

    def test_candidate_can_be_adopted_as_individual(self):
        self._seed("100", "painter", 80)
        client = TestClient(create_app(self.config, list_membership=FakeListMembership()))

        response = client.post("/api/candidates/adopt-individual", json={"user_ids": ["100"]})
        self.assertEqual(task_result(client, response), {"adopted": 1, "individual": 1})
        artist = self.db.get_artist("painter")
        self.assertEqual(artist["realtime_source"], "individual")
        self.assertEqual(self.db.get_follow_candidate("100")["status"], "adopted")

    def test_manual_add_list_failure_keeps_artist_as_individual(self):
        membership = FakeListMembership(error="list quota reached")
        with patch("x_art_archiver.api._client", return_value=FakeResolveClient()):
            client = TestClient(create_app(self.config, list_membership=membership))
            response = client.post("/api/artists", json={"username": "manual_artist"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["realtime_source"], "individual")
        self.assertEqual(response.json()["realtime_list_error"], "list quota reached")
        self.assertIsNotNone(self.db.get_artist("manual_artist"))


if __name__ == "__main__":
    unittest.main()
