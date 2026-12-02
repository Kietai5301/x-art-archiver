from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from x_art_archiver.config import AppConfig
from x_art_archiver.list_membership import RealtimeListMembership


def make_config(root: Path) -> AppConfig:
    return AppConfig(
        twscrape_db=root / "accounts.db",
        app_db=root / "app.db",
        download_dir=root / "downloads",
        proxy=None,
        fetch_limit=30,
        download_concurrency=2,
        request_timeout_seconds=60,
        realtime_list_id=123,
    )


class FakeTransaction:
    def calc(self, method: str, path: str) -> str:
        return f"{method}:{path}"


class FakeResponse:
    def __init__(self, payload: dict | None = None, status_code: int = 200):
        self.payload = payload or {}
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}

    def json(self) -> dict:
        return self.payload


class RetryClient:
    def __init__(self, failures: int):
        self.failures = failures
        self.calls = 0
        self.headers: dict[str, str] = {}

    async def post(self, url: str, json: dict):
        self.calls += 1
        if self.calls <= self.failures:
            raise httpx.RemoteProtocolError("connection closed")
        return FakeResponse()


class CloseableClient:
    async def aclose(self) -> None:
        return None


def members_payload(user_ids: list[str], cursor: str | None = None) -> dict:
    entries = [
        {
            "entryId": f"user-{user_id}",
            "content": {"itemContent": {"user_results": {"result": {"rest_id": user_id}}}},
        }
        for user_id in user_ids
    ]
    if cursor:
        entries.append({"entryId": "cursor-bottom-0", "content": {"value": cursor}})
    return {
        "data": {
            "list": {
                "members_timeline": {
                    "timeline": {"instructions": [{"entries": entries}]},
                }
            }
        }
    }


class SnapshotClient(CloseableClient):
    def __init__(self, reported_count: int | list[int], *, fail_first_page: bool = False):
        self.reported_counts = (
            list(reported_count) if isinstance(reported_count, list) else [reported_count, reported_count]
        )
        self.count_calls = 0
        self.fail_first_page = fail_first_page
        self.calls: list[str] = []
        self.headers: dict[str, str] = {}

    async def get(self, url: str, params: dict[str, str]):
        operation = url.rsplit("/", 1)[-1]
        self.calls.append(operation)
        if operation == "ListByRestId":
            index = min(self.count_calls, len(self.reported_counts) - 1)
            self.count_calls += 1
            return FakeResponse({"data": {"list": {"member_count": self.reported_counts[index]}}})
        variables = json.loads(params["variables"])
        if self.fail_first_page:
            self.fail_first_page = False
            raise httpx.RemoteProtocolError("connection closed")
        if variables.get("cursor") == "next":
            return FakeResponse(members_payload(["300"]))
        return FakeResponse(members_payload(["100", "200"], "next"))


class ManyPageSnapshotClient(CloseableClient):
    def __init__(self, member_count: int):
        self.member_count = member_count
        self.member_calls = 0
        self.headers: dict[str, str] = {}

    async def get(self, url: str, params: dict[str, str]):
        operation = url.rsplit("/", 1)[-1]
        if operation == "ListByRestId":
            return FakeResponse({"data": {"list": {"member_count": self.member_count}}})
        index = self.member_calls
        self.member_calls += 1
        return FakeResponse(members_payload([str(index)], f"cursor-{index + 1}"))


class SnapshotMembership(RealtimeListMembership):
    def __init__(self, config: AppConfig, client: SnapshotClient):
        super().__init__(config)
        self.client = client

    def _operation_meta(self, required: tuple[str, ...]) -> dict[str, dict]:
        return {
            "ListMembers": {"queryId": "members"},
            "ListByRestId": {"queryId": "count"},
        }

    async def _create_client(self):
        return self.client, FakeTransaction()


class IsolatedMembership(RealtimeListMembership):
    def _operation_meta(self, required: tuple[str, ...]) -> dict[str, dict]:
        return {
            "ListAddMember": {"queryId": "add"},
            "ListMembers": {"queryId": "members"},
        }

    async def _create_client(self):
        return CloseableClient(), FakeTransaction()

    async def _post_mutation(self, client, transaction, meta, operation, list_id, user_id):
        if user_id == "100":
            raise RuntimeError("first member failed")
        return None

    async def _verified_members(self, client, transaction, meta, list_id, targets, **kwargs):
        return {"200"}


class SubmitOnlyMembership(IsolatedMembership):
    async def _verified_members(self, client, transaction, meta, list_id, targets, **kwargs):
        raise AssertionError("submit_members must not scan ListMembers")


class ListMembershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.membership = RealtimeListMembership(make_config(Path(self.tmp.name)))

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_transport_error_is_retried(self):
        client = RetryClient(failures=2)

        error = await self.membership._post_mutation(
            client,
            FakeTransaction(),
            {"queryId": "add"},
            "ListAddMember",
            "123",
            "100",
        )

        self.assertIsNone(error)
        self.assertEqual(client.calls, 3)

    async def test_one_member_failure_does_not_abort_batch(self):
        membership = IsolatedMembership(make_config(Path(self.tmp.name)))

        results = await membership.add_members({"100": "first", "200": "second"})

        self.assertFalse(results["100"].success)
        self.assertIn("first member failed", results["100"].error)
        self.assertTrue(results["200"].success)

    async def test_submit_members_never_scans_list_members(self):
        membership = SubmitOnlyMembership(make_config(Path(self.tmp.name)))

        results = await membership.submit_members({"100": "first", "200": "second"})

        self.assertFalse(results["100"].success)
        self.assertIn("first member failed", results["100"].error)
        self.assertTrue(results["200"].success)

    async def test_complete_snapshot_retries_page_and_verifies_count(self):
        client = SnapshotClient(3, fail_first_page=True)
        membership = SnapshotMembership(make_config(Path(self.tmp.name)), client)
        progress: list[tuple[int, int, int]] = []

        with patch("x_art_archiver.list_membership.asyncio.sleep", new=AsyncMock()):
            snapshot = await membership.list_member_snapshot(
                lambda pages, members, expected: progress.append((pages, members, expected))
            )

        self.assertEqual(snapshot.member_ids, frozenset({"100", "200", "300"}))
        self.assertEqual(snapshot.pages, 2)
        self.assertEqual(snapshot.reported_count, 3)
        self.assertEqual(progress, [(1, 2, 3), (2, 3, 3)])
        self.assertEqual(client.calls.count("ListMembers"), 3)
        self.assertEqual(client.calls.count("ListByRestId"), 2)

    async def test_snapshot_rejects_member_count_change_during_scan(self):
        client = SnapshotClient([3, 4])
        membership = SnapshotMembership(make_config(Path(self.tmp.name)), client)

        with self.assertRaisesRegex(RuntimeError, "开始 3，结束 4"):
            await membership.list_member_snapshot()

    async def test_snapshot_has_no_fixed_page_limit(self):
        client = ManyPageSnapshotClient(205)
        membership = SnapshotMembership(make_config(Path(self.tmp.name)), client)

        with patch("x_art_archiver.list_membership.asyncio.sleep", new=AsyncMock()):
            snapshot = await membership.list_member_snapshot()

        self.assertEqual(snapshot.pages, 205)
        self.assertEqual(len(snapshot.member_ids), 205)
        self.assertEqual(snapshot.reported_count, 205)
        self.assertEqual(client.member_calls, 205)

    async def test_target_scan_stops_as_soon_as_all_targets_are_found(self):
        client = SnapshotClient(100)
        membership = SnapshotMembership(make_config(Path(self.tmp.name)), client)

        snapshot = await membership.list_member_snapshot(stop_when_found={"100"})

        self.assertFalse(snapshot.complete)
        self.assertEqual(snapshot.pages, 1)
        self.assertEqual(snapshot.member_ids, frozenset({"100", "200"}))
        self.assertEqual(client.calls.count("ListMembers"), 1)
        self.assertEqual(client.calls.count("ListByRestId"), 2)


if __name__ == "__main__":
    unittest.main()
