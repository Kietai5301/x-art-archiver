from __future__ import annotations

import asyncio
import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from x_art_archiver.accounts import (
    add_cookie_account,
    delete_account,
    import_accounts_file,
    set_account_enabled,
    sync_twscrape_accounts,
)
from x_art_archiver.api import create_app
from x_art_archiver.config import AppConfig
from x_art_archiver.db import ArchiveDb
from x_art_archiver.rate_limits import read_twscrape_rate_limits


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


class AccountPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = ArchiveDb(self.config.app_db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_cookie_account_is_redacted_in_lists(self):
        add_cookie_account(
            self.db,
            username="reader1",
            auth_token="secret-auth",
            ct0="secret-ct0",
            proxy="http://127.0.0.1:7890",
            note="main",
        )

        rows = self.db.list_accounts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["username"], "reader1")
        self.assertEqual(rows[0]["has_auth_token"], 1)
        self.assertEqual(rows[0]["has_ct0"], 1)
        self.assertNotIn("secret-auth", str(dict(rows[0])))

        secret = self.db.get_account_secret("reader1")
        self.assertEqual(secret["auth_token"], "secret-auth")
        self.assertEqual(secret["ct0"], "secret-ct0")

    def test_import_csv_and_json_accounts(self):
        csv_path = self.root / "accounts.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=["username", "auth_token", "ct0", "proxy", "note"])
            writer.writeheader()
            writer.writerow(
                {
                    "username": "csv_reader",
                    "auth_token": "csv-auth",
                    "ct0": "csv-ct0",
                    "proxy": "",
                    "note": "csv",
                }
            )

        json_path = self.root / "accounts.json"
        json_path.write_text(
            json.dumps(
                [
                    {
                        "username": "json_reader",
                        "auth_token": "json-auth",
                        "ct0": "json-ct0",
                        "proxy": "",
                        "note": "json",
                    }
                ]
            ),
            encoding="utf-8",
        )

        csv_result = import_accounts_file(self.db, csv_path)
        json_result = import_accounts_file(self.db, json_path)

        self.assertEqual(csv_result.imported, 1)
        self.assertEqual(json_result.imported, 1)
        self.assertEqual([row["username"] for row in self.db.list_accounts()], ["csv_reader", "json_reader"])

    def test_enable_disable_delete_account(self):
        add_cookie_account(self.db, username="reader1", auth_token="a", ct0="c")

        self.assertTrue(set_account_enabled(self.db, "reader1", False))
        self.assertEqual(self.db.get_account("reader1")["enabled"], 0)

        self.assertTrue(set_account_enabled(self.db, "reader1", True))
        self.assertEqual(self.db.get_account("reader1")["enabled"], 1)

        self.assertTrue(delete_account(self.db, "reader1"))
        self.assertIsNone(self.db.get_account("reader1"))
        self.assertIsNone(self.db.get_account_secret("reader1"))

    def test_sync_twscrape_skips_disabled_accounts(self):
        add_cookie_account(self.db, username="enabled_reader", auth_token="auth1", ct0="ct01")
        add_cookie_account(self.db, username="disabled_reader", auth_token="auth2", ct0="ct02")
        set_account_enabled(self.db, "disabled_reader", False)

        result = asyncio.run(sync_twscrape_accounts(self.db, self.config.twscrape_db))

        self.assertEqual(result.synced, 1)
        self.assertEqual(result.skipped, 1)

        conn = sqlite3.connect(self.config.twscrape_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT username, active, cookies FROM accounts ORDER BY username").fetchall()
        conn.close()

        self.assertEqual([row["username"] for row in rows], ["enabled_reader"])
        self.assertEqual(rows[0]["active"], 1)
        self.assertIn("auth_token", rows[0]["cookies"])
        self.assertIn("ct0", rows[0]["cookies"])
        self.assertEqual(self.db.get_account("enabled_reader")["active"], 1)
        self.assertEqual(self.db.get_account("disabled_reader")["active"], 0)

    def test_accounts_api_is_redacted(self):
        add_cookie_account(self.db, username="reader1", auth_token="secret-auth", ct0="secret-ct0")
        app = create_app(self.config)
        client = TestClient(app)

        listed = client.get("/api/accounts")
        self.assertEqual(listed.status_code, 200)
        body = listed.json()
        self.assertEqual(body[0]["username"], "reader1")
        self.assertEqual(body[0]["has_auth_token"], 1)
        self.assertEqual(body[0]["has_ct0"], 1)
        self.assertNotIn("secret-auth", str(body))
        self.assertNotIn("secret-ct0", str(body))

        added = client.post(
            "/api/accounts/cookie",
            json={"username": "reader2", "auth_token": "auth2", "ct0": "ct02", "note": "api"},
        )
        self.assertEqual(added.status_code, 200)
        self.assertNotIn("auth2", str(added.json()))

        disabled = client.post("/api/accounts/reader2/disable")
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(self.db.get_account("reader2")["enabled"], 0)

        deleted = client.delete("/api/accounts/reader2")
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(self.db.get_account("reader2"))

    def test_twscrape_rate_limits_are_read_without_secrets(self):
        conn = sqlite3.connect(self.config.twscrape_db)
        conn.execute(
            """
            CREATE TABLE accounts(
                username TEXT,
                password TEXT,
                headers TEXT,
                cookies TEXT,
                active INTEGER,
                locks TEXT,
                stats TEXT,
                last_used TEXT,
                error_msg TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO accounts(username, password, headers, cookies, active, locks, stats, last_used, error_msg)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "reader1",
                "secret-password",
                '{"authorization":"secret-header"}',
                '{"auth_token":"secret-cookie"}',
                1,
                '{"UserMedia":"2030-01-01 00:00:00"}',
                '{"UserMedia":12}',
                "2026-06-01 08:00:00",
                None,
            ),
        )
        conn.commit()
        conn.close()

        items = read_twscrape_rate_limits(self.config.twscrape_db)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].username, "reader1")
        self.assertEqual(items[0].queue, "UserMedia")
        self.assertEqual(items[0].requests_used, 12)
        self.assertTrue(items[0].is_locked)
        self.assertEqual(items[0].remaining, 0)
        self.assertNotIn("secret-password", str(items[0].__dict__))
        self.assertNotIn("secret-cookie", str(items[0].__dict__))

    def test_rate_limits_api_is_redacted(self):
        conn = sqlite3.connect(self.config.twscrape_db)
        conn.execute(
            """
            CREATE TABLE accounts(
                username TEXT,
                password TEXT,
                headers TEXT,
                cookies TEXT,
                active INTEGER,
                locks TEXT,
                stats TEXT,
                last_used TEXT,
                error_msg TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO accounts(username, password, headers, cookies, active, locks, stats, last_used, error_msg)
            VALUES ('reader1', 'secret-password', '{}', '{"auth_token":"secret-cookie"}', 1, '{}', '{"UserByScreenName":3}', NULL, NULL)
            """
        )
        conn.commit()
        conn.close()
        app = create_app(self.config)
        client = TestClient(app)

        response = client.get("/api/rate-limits")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["items"][0]["username"], "reader1")
        self.assertEqual(body["items"][0]["requests_used"], 3)
        self.assertIsNone(body["items"][0]["remaining"])
        self.assertNotIn("secret-password", str(body))
        self.assertNotIn("secret-cookie", str(body))


if __name__ == "__main__":
    unittest.main()
