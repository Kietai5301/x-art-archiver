from __future__ import annotations

import io
import json
import sqlite3
import string
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.reset_web_password import main
from x_art_archiver.config import AppConfig
from x_art_archiver.passwords import PASSWORD_SYMBOLS, generate_password
from x_art_archiver.web_auth import WebAuthStore, verify_password


class PasswordResetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "auth.db"
        self.store = WebAuthStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_generated_password_has_all_categories(self):
        seen = set()
        for _ in range(100):
            password = generate_password()
            self.assertEqual(len(password), 32)
            for group in (string.ascii_lowercase, string.ascii_uppercase, string.digits, PASSWORD_SYMBOLS):
                self.assertTrue(set(password) & set(group))
            self.assertTrue(set(password) <= set(string.ascii_letters + string.digits + PASSWORD_SYMBOLS))
            seen.add(password)
        self.assertEqual(len(seen), 100)
        for length in (0, 11, 257):
            with self.assertRaises(ValueError):
                generate_password(length)

    def test_reset_revokes_sessions_and_stores_no_plaintext(self):
        self.store.set_password("old-isolated-password")
        token = self.store.login("old-isolated-password", "test", "test", 30)
        self.store.reserve_attempt("test")
        password = self.store.reset_password_once("command-1")
        self.assertTrue(verify_password(password, self.store.password_hash()))
        self.assertFalse(verify_password("old-isolated-password", self.store.password_hash()))
        self.assertIsNone(self.store.session(token))
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
            dump = "\n".join(conn.iterdump())
        self.assertNotIn(password, dump)
        self.assertNotIn("command-1", dump)

    def test_duplicate_is_ignored_after_restart_and_manual_password_change(self):
        self.store.reset_password_once("command-1")
        self.store.set_password("manually-changed-password")
        restarted = WebAuthStore(self.path)
        self.assertIsNone(restarted.reset_password_once("command-1"))
        self.assertTrue(verify_password("manually-changed-password", restarted.password_hash()))
        self.assertIsNotNone(restarted.reset_password_once("command-2"))

    def test_concurrent_duplicate_resets_only_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.store.reset_password_once, ["same", "same"]))
        passwords = [p for p in results if p]
        self.assertEqual(len(passwords), 1)
        self.assertTrue(verify_password(passwords[0], self.store.password_hash()))

    def test_failed_transaction_keeps_password_and_allows_retry(self):
        self.store.set_password("old-isolated-password")
        with self.store.connect() as conn:
            conn.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON password_reset_requests BEGIN SELECT RAISE(ABORT, 'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.reset_password_once("retry-me")
        self.assertTrue(verify_password("old-isolated-password", self.store.password_hash()))
        with self.store.connect() as conn:
            conn.execute("DROP TRIGGER reject_receipt")
        self.assertIsNotNone(self.store.reset_password_once("retry-me"))

    def test_generator_script_does_not_open_auth_db(self):
        output = io.StringIO()
        with patch.object(WebAuthStore, "__init__", side_effect=AssertionError("must not open database")), redirect_stdout(output):
            self.assertEqual(main(["--generate-only", "--length", "48"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "generated")
        self.assertEqual(len(result["password"]), 48)

    def test_script_reset_response_and_disabled_guard(self):
        root = Path(self.tmp.name)
        config = AppConfig(twscrape_db=root / "accounts.db", app_db=root / "app.db", download_dir=root / "downloads", proxy=None,
                           fetch_limit=10, download_concurrency=1, request_timeout_seconds=10, web_auth_db=self.path)
        for expected in ("reset", "duplicate"):
            output = io.StringIO()
            with patch.object(AppConfig, "from_env", return_value=config), patch("dotenv.load_dotenv"), redirect_stdout(output):
                self.assertEqual(main(["--request-id", "cli-1"]), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], expected)
        with patch.object(AppConfig, "from_env", return_value=replace(config, web_auth_enabled=False)), patch("dotenv.load_dotenv"):
            self.assertEqual(main(["--request-id", "disabled"]), 1)
