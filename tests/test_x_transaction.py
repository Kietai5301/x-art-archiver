from __future__ import annotations

import asyncio
import tempfile
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from scripts import sync_realtime_list
from x_art_archiver.config import AppConfig
from x_art_archiver.list_membership import RealtimeListMembership
from x_art_archiver.x_transaction import create_x_transaction


class TransactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_and_cookies_are_forwarded(self):
        value = object()
        cookies = {"auth_token": "test-auth-token", "ct0": "test-csrf-token"}
        with patch("twscrape.xclid.XClIdGen.create", new_callable=AsyncMock, return_value=value) as factory:
            result = await create_x_transaction(proxy="http://127.0.0.1:7890", cookies=cookies)
        self.assertIs(result, value)
        factory.assert_awaited_once_with(proxy="http://127.0.0.1:7890", cookies=cookies)

    async def test_transient_error_retries_with_same_credentials(self):
        cookies = {"auth_token": "test-token"}
        value = object()
        with patch("twscrape.xclid.XClIdGen.create", new_callable=AsyncMock, side_effect=[httpx.ConnectError("offline"), value]) as factory, \
                patch("x_art_archiver.x_transaction.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertIs(await create_x_transaction(proxy=None, cookies=cookies), value)
        self.assertEqual(factory.await_count, 2)
        sleep.assert_awaited_once_with(1)
        for call in factory.await_args_list:
            self.assertEqual(call.kwargs, dict(proxy=None, cookies=cookies))

    async def test_failure_keeps_reason_and_does_not_sleep_after_last_attempt(self):
        with patch("twscrape.xclid.XClIdGen.create", new_callable=AsyncMock, side_effect=ValueError("Logged-out X web app")) as factory, \
                patch("x_art_archiver.x_transaction.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(RuntimeError, "ValueError: Logged-out X web app"):
                await create_x_transaction(proxy=None, cookies={})
        self.assertEqual(factory.await_count, 3)
        self.assertEqual(sleep.await_count, 2)

    async def test_error_and_traceback_redact_credentials(self):
        cookies = {"auth_token": "private-test-auth", "ct0": "private-test-csrf", "lang": "en"}
        proxy = "http://test-user:test-password@proxy.local"
        with patch("twscrape.xclid.XClIdGen.create", new_callable=AsyncMock, side_effect=ValueError(f"failed {cookies['auth_token']} {cookies['ct0']} {proxy} test-password")):
            try:
                await create_x_transaction(proxy=proxy, cookies=cookies, attempts=1)
            except RuntimeError as exc:
                formatted = "".join(traceback.format_exception(exc))
            else:
                self.fail("Expected initialization failure")
        for secret in (cookies["auth_token"], cookies["ct0"], proxy, "test-password"):
            self.assertNotIn(secret, formatted)
        self.assertIn("ValueError: failed", formatted)
        self.assertIn("[redacted]", formatted)

    async def test_cancellation_is_not_retried(self):
        with patch("twscrape.xclid.XClIdGen.create", new_callable=AsyncMock, side_effect=asyncio.CancelledError) as factory:
            with self.assertRaises(asyncio.CancelledError):
                await create_x_transaction(proxy=None, cookies={})
        self.assertEqual(factory.await_count, 1)

    async def test_invalid_attempt_count_never_calls_network(self):
        with patch("twscrape.xclid.XClIdGen.create", new_callable=AsyncMock) as factory:
            with self.assertRaises(ValueError):
                await create_x_transaction(proxy=None, cookies={}, attempts=0)
        factory.assert_not_awaited()


class MembershipClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = AppConfig(twscrape_db=root / "accounts.db", app_db=root / "app.db", download_dir=root / "downloads",
                                proxy="http://127.0.0.1:7890", fetch_limit=10, download_concurrency=1, request_timeout_seconds=10)
        self.client = SimpleNamespace(aclose=AsyncMock())
        self.account = SimpleNamespace(active=True, username="selected", cookies={"auth_token": "test-token"}, make_client=Mock(return_value=self.client))
        self.disabled = SimpleNamespace(active=False, username="disabled", cookies={}, make_client=Mock())
        self.api = SimpleNamespace(pool=SimpleNamespace(get_all=AsyncMock(return_value=[self.disabled, self.account])))

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_membership_uses_selected_active_account_for_signing(self):
        transaction = object()
        with patch("twscrape.API", return_value=self.api), patch("x_art_archiver.list_membership.create_x_transaction", new_callable=AsyncMock, return_value=transaction) as create:
            self.assertEqual(await RealtimeListMembership(self.config)._create_client(), (self.client, transaction))
        create.assert_awaited_once_with(proxy=self.config.proxy, cookies=self.account.cookies)
        self.disabled.make_client.assert_not_called()
        self.client.aclose.assert_not_awaited()

    async def test_failure_or_cancellation_closes_client(self):
        for error in (RuntimeError("specific reason"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__), patch("twscrape.API", return_value=self.api), \
                    patch("x_art_archiver.list_membership.create_x_transaction", new_callable=AsyncMock, side_effect=error):
                with self.assertRaises(type(error)):
                    await RealtimeListMembership(self.config)._create_client()
        self.assertEqual(self.client.aclose.await_count, 2)

    async def test_no_active_account_does_not_create_client(self):
        self.api.pool.get_all.return_value = [self.disabled]
        with patch("twscrape.API", return_value=self.api):
            with self.assertRaisesRegex(RuntimeError, "没有可用"):
                await RealtimeListMembership(self.config)._create_client()
        self.account.make_client.assert_not_called()

    async def test_sync_script_forwards_selected_cookies_and_retry_settings(self):
        value = object()
        with patch("twscrape.API", return_value=self.api), patch("scripts.sync_realtime_list.create_x_transaction", new_callable=AsyncMock, return_value=value) as create:
            self.assertEqual(await sync_realtime_list._create_client(self.config, "selected"), (self.account, self.client, value))
        create.assert_awaited_once_with(proxy=self.config.proxy, cookies=self.account.cookies, attempts=6, retry_delay=2)

    async def test_sync_script_closes_client_after_failure(self):
        with patch("twscrape.API", return_value=self.api), patch("scripts.sync_realtime_list.create_x_transaction", new_callable=AsyncMock, side_effect=RuntimeError("specific failure")):
            with self.assertRaisesRegex(RuntimeError, "specific failure"):
                await sync_realtime_list._create_client(self.config, None)
        self.client.aclose.assert_awaited_once()
