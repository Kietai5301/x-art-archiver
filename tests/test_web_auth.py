from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from x_art_archiver.api import create_app
from x_art_archiver.config import AppConfig
from x_art_archiver.web_auth import COOKIE_NAME, WebAuthStore, auth_db_path, verify_password

PASSWORD = "isolated-test-password-123"


class WebAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = AppConfig(twscrape_db=root / "accounts.db", app_db=root / "app.db",
                                download_dir=root / "downloads", proxy=None, fetch_limit=10,
                                download_concurrency=1, request_timeout_seconds=10)
        self.app = create_app(self.config)
        self.store: WebAuthStore = self.app.state.web_auth
        self.store.set_password(PASSWORD)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def login(self, client=None):
        client = client or self.client
        response = client.post("/api/auth/login", json={"password": PASSWORD}, headers={"origin": "http://testserver"})
        self.assertEqual(response.status_code, 200, response.text)
        return {"X-CSRF-Token": response.json()["csrf_token"]}

    def test_guest_cannot_access_data_media_docs_or_mutations(self):
        for path in ("/api/dashboard", "/api/settings", "/api/accounts", "/api/media/1/1/file", "/docs", "/openapi.json", "/redoc"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        self.assertEqual(self.client.post("/api/artists", json={"username": "never-created"}).status_code, 401)
        self.assertNotIn("password_hash", self.client.get("/api/auth/status").text)

    def test_no_public_registration_when_unconfigured(self):
        other = create_app(replace(self.config, web_auth_db=Path(self.tmp.name) / "new-auth.db"))
        with TestClient(other) as client:
            self.assertFalse(client.get("/api/auth/status").json()["configured"])
            self.assertEqual(client.get("/api/dashboard").status_code, 503)
            self.assertEqual(client.post("/api/auth/login", json={"password": PASSWORD}).status_code, 503)
            self.assertEqual(client.post("/api/auth/setup", json={"password": PASSWORD}).status_code, 503)

    def test_cookie_storage_and_authenticated_status(self):
        response = self.client.post("/api/auth/login", json={"password": PASSWORD})
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        self.assertIn("Max-Age=2592000", response.headers["set-cookie"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get("/api/artists").status_code, 200)
        self.assertTrue(self.client.get("/api/auth/status").json()["authenticated"])
        with self.store.connect() as conn:
            row = conn.execute("SELECT * FROM sessions").fetchone()
        self.assertNotEqual(row["token_hash"], self.client.cookies[COOKIE_NAME])
        self.assertTrue(verify_password(PASSWORD, self.store.password_hash()))
        self.assertNotEqual(PASSWORD, self.store.password_hash())

    def test_csrf_and_cross_origin_login_and_logout_rejected(self):
        self.assertEqual(self.client.post("/api/auth/login", json={"password": PASSWORD}, headers={"Origin": "https://attacker.invalid"}).status_code, 403)
        headers = self.login()
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 403)
        self.assertEqual(self.client.post("/api/auth/logout", headers={**headers, "Origin": "https://attacker.invalid"}).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/logout", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/artists").status_code, 401)

    def test_nonstandard_proxy_port_must_be_preserved(self):
        origin = "http://console.example.test:18080"
        headers = {"Host": "console.example.test:18080", "Origin": origin}
        response = self.client.post("/api/auth/login", json={}, headers=headers)
        self.assertEqual(response.status_code, 422)
        response = self.client.post("/api/auth/login", json={"password": PASSWORD}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={}, headers={**headers, "Host": "console.example.test"}).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/login", json={}, headers={**headers, "Origin": "http://attacker.invalid:18080"}).status_code, 403)

    def test_multi_device_and_independent_revocation(self):
        first = self.login()
        with TestClient(self.app) as second:
            self.login(second)
            rows = self.client.get("/api/auth/sessions").json()
            self.assertEqual(len(rows), 2)
            other = next(row for row in rows if not row["current"])
            self.assertEqual(self.client.delete("/api/auth/sessions/" + other["id"], headers=first).status_code, 200)
            self.assertEqual(second.get("/api/artists").status_code, 401)
            self.assertEqual(self.client.get("/api/artists").status_code, 200)

    def test_revoke_all_including_current_device(self):
        first = self.login()
        with TestClient(self.app) as second:
            self.login(second)
            self.assertEqual(self.client.delete("/api/auth/sessions", headers=first).status_code, 200)
            self.assertEqual(second.get("/api/artists").status_code, 401)
            self.assertEqual(self.client.get("/api/artists").status_code, 401)

    def test_changed_password_revokes_sessions_and_old_password(self):
        headers = self.login()
        response = self.client.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "another-isolated-password-456"}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/artists").status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", json={"password": PASSWORD}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", json={"password": "another-isolated-password-456"}).status_code, 200)

    def test_throttle_persists_across_store_recreation(self):
        for _ in range(5):
            self.assertEqual(self.client.post("/api/auth/login", json={"password": "incorrect-password"}).status_code, 401)
        response = self.client.post("/api/auth/login", json={"password": PASSWORD})
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["retry-after"]), 0)
        self.assertGreater(WebAuthStore(auth_db_path(self.config)).reserve_attempt("testclient"), 0)

    def test_expiry_tampering_and_restart(self):
        self.login()
        new_app = create_app(self.config)
        with TestClient(new_app) as client:
            client.cookies[COOKIE_NAME] = self.client.cookies[COOKIE_NAME]
            self.assertEqual(client.get("/api/artists").status_code, 200)
        with self.store.connect() as conn:
            conn.execute("UPDATE sessions SET expires_at=0")
        self.assertEqual(self.client.get("/api/artists").status_code, 401)
        self.client.cookies[COOKIE_NAME] = "tampered-session"
        self.assertEqual(self.client.get("/api/artists").status_code, 401)

    def test_secure_cookie_option_and_disabled_mode(self):
        with TestClient(create_app(replace(self.config, web_auth_cookie_secure=True)), base_url="https://testserver") as secure:
            response = secure.post("/api/auth/login", json={"password": PASSWORD})
            self.assertIn("; Secure", response.headers["set-cookie"])
            self.assertEqual(secure.get("/api/artists").status_code, 200)
        with TestClient(create_app(replace(self.config, web_auth_enabled=False))) as disabled:
            self.assertEqual(disabled.get("/api/artists").status_code, 200)
            self.assertFalse(disabled.get("/api/auth/status").json()["enabled"])

    def test_password_setup_validation_and_no_media_db_migration(self):
        with self.assertRaises(ValueError):
            self.store.set_password("short")
        self.assertNotEqual(auth_db_path(self.config), self.config.app_db)
