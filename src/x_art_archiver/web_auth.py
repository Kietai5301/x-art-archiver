from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

from .config import AppConfig

COOKIE_NAME = "x_art_session"
PASSWORD_ROUNDS = 600_000
ATTEMPT_WINDOW = 900


def validate_password(password: str) -> None:
    if not 12 <= len(password) <= 256:
        raise ValueError("密码长度须为 12–256 个字符")


def hash_password(password: str) -> str:
    validate_password(password)
    salt = secrets.token_bytes(32)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS)
    return "$".join(("pbkdf2_sha256", str(PASSWORD_ROUNDS), salt.hex(), digest.hex()))


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256" or not 1 <= int(rounds) <= 2_000_000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(actual.hex(), expected)
    except (ValueError, TypeError):
        return False


class WebAuthStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS admin (id INTEGER PRIMARY KEY CHECK(id=1), password_hash TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, csrf_token TEXT NOT NULL,
                    created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                    user_agent TEXT NOT NULL, client_ip TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (key TEXT PRIMARY KEY, started_at INTEGER NOT NULL, count INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS password_reset_requests (
                    request_id TEXT PRIMARY KEY, created_at INTEGER NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def password_hash(self) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT password_hash FROM admin WHERE id=1").fetchone()
        return row[0] if row else None

    def set_password(self, password: str, *, expected_hash: str | None = None) -> bool:
        encoded = hash_password(password)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if expected_hash is not None:
                row = conn.execute("SELECT password_hash FROM admin WHERE id=1").fetchone()
                if not row or not hmac.compare_digest(row[0], expected_hash):
                    return False
            conn.execute("INSERT INTO admin VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash", (encoded,))
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM attempts")
        return True

    def reserve_attempt(self, client: str) -> int:
        now = int(time.time())
        keys = (("ip:" + client, 5), ("global", 30))
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM attempts WHERE started_at <= ?", (now - ATTEMPT_WINDOW,))
            for key, limit in keys:
                row = conn.execute("SELECT * FROM attempts WHERE key=?", (key,)).fetchone()
                if row and row["count"] >= limit:
                    return max(1, row["started_at"] + ATTEMPT_WINDOW - now)
            for key, _ in keys:
                conn.execute("INSERT INTO attempts VALUES (?, ?, 1) ON CONFLICT(key) DO UPDATE SET count=count+1", (key, now))
        return 0

    def reset_password_once(self, request_id: str, length: int = 32) -> str | None:
        from .passwords import generate_password

        if not request_id or len(request_id) > 512:
            raise ValueError("Invalid password reset request ID")
        key = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
        password = generate_password(length)
        encoded = hash_password(password)
        with self.connect() as conn:
            # Receipt and credential must commit together, including after a bot restart.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM password_reset_requests WHERE request_id=?", (key,)).fetchone():
                return None
            conn.execute("INSERT INTO admin VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash", (encoded,))
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM attempts")
            conn.execute("INSERT INTO password_reset_requests VALUES (?, ?)", (key, int(time.time())))
        return password

    def login(self, password: str, client: str, agent: str, days: int):
        encoded = self.password_hash()
        if encoded is None or not verify_password(password, encoded):
            return None
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT password_hash FROM admin WHERE id=1").fetchone()
            if not current or not hmac.compare_digest(current[0], encoded):
                return None
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute("""INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)""", (
                secrets.token_hex(16), hashlib.sha256(token.encode()).hexdigest(), secrets.token_urlsafe(32),
                now, now + days * 86400, agent[:240], client[:64],
            ))
            conn.execute("DELETE FROM attempts WHERE key=?", ("ip:" + client,))
        return token

    def session(self, token: str | None):
        if not token or len(token) > 128:
            return None
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE token_hash=? AND expires_at>?", (
                hashlib.sha256(token.encode()).hexdigest(), int(time.time()),
            )).fetchone()
        return dict(row) if row else None

    def list_sessions(self, current_id: str):
        with self.connect() as conn:
            rows = conn.execute("SELECT id, created_at, expires_at, user_agent, client_ip FROM sessions WHERE expires_at>? ORDER BY created_at DESC", (int(time.time()),)).fetchall()
        return [{**dict(row), "current": row["id"] == current_id,
                 "created_at": datetime.fromtimestamp(row["created_at"], timezone.utc).isoformat(),
                 "expires_at": datetime.fromtimestamp(row["expires_at"], timezone.utc).isoformat()} for row in rows]

    def revoke(self, session_id: str | None = None):
        with self.connect() as conn:
            if session_id is None:
                conn.execute("DELETE FROM sessions")
            else:
                conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))


def auth_db_path(config: AppConfig) -> Path:
    return config.web_auth_db or config.app_db.with_name("web-auth.db")


def _origin_allowed(request: Request, config: AppConfig) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return request.headers.get("sec-fetch-site") != "cross-site"
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    same_origin = parsed.scheme == request.url.scheme and parsed.netloc == request.headers.get("host")
    return same_origin or origin in config.api_cors_origins


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, store: WebAuthStore | None, config: AppConfig):
        super().__init__(app)
        self.store, self.config = store, config

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        protected = path == "/api" or path.startswith("/api/") or path in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json")
        if not self.store or not protected or request.method == "OPTIONS":
            return await call_next(request)
        session = await run_in_threadpool(self.store.session, request.cookies.get(COOKIE_NAME))
        request.state.web_session = session
        public = path in ("/api/auth/status", "/api/auth/login")
        if not public and session is None:
            configured = await run_in_threadpool(self.store.password_hash)
            response = JSONResponse({"detail": "请先登录" if configured else "管理员密码尚未设置"}, status_code=401 if configured else 503)
        elif request.method not in ("GET", "HEAD") and (
            not _origin_allowed(request, self.config)
            or (not public and not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode("utf-8"), session["csrf_token"].encode("utf-8")))
        ):
            response = JSONResponse({"detail": "请求验证失败，请刷新页面后重试"}, status_code=403)
        else:
            response = await call_next(request)
        if not (path.startswith("/api/media/thumbnail/") and response.status_code in (200, 304)):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class PasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


def install_web_auth(app: FastAPI, config: AppConfig) -> None:
    store = WebAuthStore(auth_db_path(config)) if config.web_auth_enabled else None
    app.state.web_auth = store
    app.add_middleware(AuthMiddleware, store=store, config=config)

    def require_store() -> WebAuthStore:
        if store is None:
            raise HTTPException(404, "网页登录验证未启用")
        return store

    def status(session=None):
        return {"enabled": store is not None, "configured": bool(store and store.password_hash()),
                "authenticated": session is not None, "csrf_token": session["csrf_token"] if session else None,
                "expires_at": datetime.fromtimestamp(session["expires_at"], timezone.utc).isoformat() if session else None}

    def throttle(request: Request):
        client = request.client.host if request.client else "unknown"
        retry = require_store().reserve_attempt(client)
        if retry:
            raise HTTPException(429, f"尝试过于频繁，请在 {retry} 秒后重试", headers={"Retry-After": str(retry)})
        return client

    @app.get("/api/auth/status")
    def auth_status(request: Request):
        return status(getattr(request.state, "web_session", None))

    @app.post("/api/auth/login")
    def login(body: LoginRequest, request: Request, response: Response):
        auth = require_store()
        if not auth.password_hash():
            raise HTTPException(503, "管理员密码尚未设置")
        client = throttle(request)
        token = auth.login(body.password, client, request.headers.get("user-agent", ""), config.web_auth_session_days)
        if token is None:
            raise HTTPException(401, "密码不正确")
        response.set_cookie(COOKIE_NAME, token, max_age=config.web_auth_session_days * 86400,
                            httponly=True, secure=config.web_auth_cookie_secure, samesite="lax", path="/")
        return status(auth.session(token))

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        require_store().revoke(request.state.web_session["id"])
        response.delete_cookie(COOKIE_NAME, path="/", secure=config.web_auth_cookie_secure, httponly=True, samesite="lax")
        return {"ok": True}

    @app.get("/api/auth/sessions")
    def sessions(request: Request):
        return require_store().list_sessions(request.state.web_session["id"])

    @app.delete("/api/auth/sessions")
    def revoke_all(response: Response):
        require_store().revoke()
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    @app.delete("/api/auth/sessions/{session_id}")
    def revoke_session(session_id: str):
        require_store().revoke(session_id)
        return {"ok": True}

    @app.post("/api/auth/password")
    def change_password(body: PasswordRequest, request: Request, response: Response):
        auth = require_store()
        throttle(request)
        encoded = auth.password_hash()
        if not encoded or not verify_password(body.current_password, encoded):
            raise HTTPException(401, "当前密码不正确")
        if not auth.set_password(body.new_password, expected_hash=encoded):
            raise HTTPException(409, "密码已发生变化，请重新登录")
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}
