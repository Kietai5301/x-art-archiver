from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .errors import HARD_ERROR_TYPES, classify_error, next_retry_at
from .media import MediaCandidate


SCHEMA = """
CREATE TABLE IF NOT EXISTS artists (
    username TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    display_name TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT,
    last_checked_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    init_status TEXT DEFAULT 'not_started',
    init_started_at TEXT,
    init_completed_at TEXT,
    init_last_cursor TEXT,
    init_pages_scanned INTEGER NOT NULL DEFAULT 0,
    init_media_found INTEGER NOT NULL DEFAULT 0,
    init_last_error TEXT,
    latest_known_tweet_at TEXT,
    latest_successful_fetch_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    current_username TEXT,
    health_state TEXT NOT NULL DEFAULT 'unknown',
    health_reason TEXT,
    last_health_checked_at TEXT,
    realtime_source TEXT NOT NULL DEFAULT 'list',
    realtime_list_error TEXT,
    realtime_list_checked_at TEXT
);

CREATE TABLE IF NOT EXISTS media_items (
    tweet_id TEXT NOT NULL,
    media_index INTEGER NOT NULL,
    username TEXT NOT NULL,
    media_type TEXT NOT NULL,
    source_url TEXT NOT NULL,
    download_url TEXT NOT NULL,
    tweet_url TEXT NOT NULL,
    tweet_created_at TEXT NOT NULL,
    local_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL,
    downloaded_at TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_http_status INTEGER,
    error_type TEXT,
    last_failed_at TEXT,
    content_length INTEGER,
    content_type TEXT,
    sha256 TEXT,
    file_ext TEXT,
    storage_provider TEXT,
    bucket TEXT,
    object_key TEXT,
    etag TEXT,
    uploaded_at TEXT,
    bot_pushed_at TEXT,
    PRIMARY KEY (tweet_id, media_index)
);

CREATE TABLE IF NOT EXISTS tweets (
    tweet_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    user_id TEXT,
    tweet_url TEXT NOT NULL,
    text TEXT,
    posted_at TEXT,
    like_count INTEGER,
    retweet_count INTEGER,
    reply_count INTEGER,
    sensitive INTEGER,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS account_cooldowns (
    account_username TEXT NOT NULL,
    queue TEXT NOT NULL,
    reason TEXT NOT NULL,
    locked_until TEXT NOT NULL,
    last_http_status INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_username, queue)
);

CREATE TABLE IF NOT EXISTS accounts (
    username TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    proxy TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_used_at TEXT,
    last_error TEXT,
    has_auth_token INTEGER NOT NULL DEFAULT 0,
    has_ct0 INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);

CREATE TABLE IF NOT EXISTS account_secrets (
    username TEXT PRIMARY KEY,
    auth_token TEXT,
    ct0 TEXT,
    cookie_json TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(username) REFERENCES accounts(username) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    artists_processed INTEGER NOT NULL DEFAULT 0,
    media_done INTEGER NOT NULL DEFAULT 0,
    media_failed INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS artist_username_history (
    user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (user_id, username)
);

CREATE TABLE IF NOT EXISTS follow_candidates (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    display_name TEXT,
    bio TEXT,
    media_count INTEGER NOT NULL DEFAULT 0,
    followers_count INTEGER NOT NULL DEFAULT 0,
    statuses_count INTEGER NOT NULL DEFAULT 0,
    links TEXT,
    score INTEGER NOT NULL DEFAULT 0,
    signals TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    source TEXT,
    imported_at TEXT,
    decided_at TEXT,
    list_add_error TEXT,
    list_add_checked_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artist_list_memberships (
    list_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    PRIMARY KEY (list_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_artist_list_memberships_user
ON artist_list_memberships(user_id);

CREATE TABLE IF NOT EXISTS pending_list_operations (
    operation TEXT NOT NULL,
    list_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (operation, list_id, user_id)
);

CREATE TABLE IF NOT EXISTS background_tasks (
    task_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    label TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    phase TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_items_username_created
ON media_items(username, tweet_created_at);

CREATE INDEX IF NOT EXISTS idx_media_items_status
ON media_items(status);

CREATE INDEX IF NOT EXISTS idx_media_items_gallery_order
ON media_items(status, tweet_created_at DESC, tweet_id DESC);

CREATE INDEX IF NOT EXISTS idx_background_tasks_updated
ON background_tasks(updated_at DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ArchiveDb:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        self._ensure_column(conn, "artists", "enabled", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column(conn, "artists", "created_at", "TEXT")
        self._ensure_column(conn, "artists", "updated_at", "TEXT")
        self._ensure_column(conn, "artists", "last_success_at", "TEXT")
        self._ensure_column(conn, "artists", "last_error", "TEXT")
        self._ensure_column(conn, "artists", "init_status", "TEXT DEFAULT 'not_started'")
        self._ensure_column(conn, "artists", "init_started_at", "TEXT")
        self._ensure_column(conn, "artists", "init_completed_at", "TEXT")
        self._ensure_column(conn, "artists", "init_last_cursor", "TEXT")
        self._ensure_column(conn, "artists", "init_pages_scanned", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "artists", "init_media_found", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "artists", "init_last_error", "TEXT")
        self._ensure_column(conn, "artists", "latest_known_tweet_at", "TEXT")
        self._ensure_column(conn, "artists", "latest_successful_fetch_at", "TEXT")
        self._ensure_column(conn, "artists", "consecutive_failures", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "artists", "current_username", "TEXT")
        self._ensure_column(conn, "artists", "health_state", "TEXT NOT NULL DEFAULT 'unknown'")
        self._ensure_column(conn, "artists", "health_reason", "TEXT")
        self._ensure_column(conn, "artists", "last_health_checked_at", "TEXT")
        self._ensure_column(conn, "artists", "realtime_source", "TEXT NOT NULL DEFAULT 'list'")
        self._ensure_column(conn, "artists", "realtime_list_error", "TEXT")
        self._ensure_column(conn, "artists", "realtime_list_checked_at", "TEXT")
        self._ensure_column(conn, "follow_candidates", "list_add_error", "TEXT")
        self._ensure_column(conn, "follow_candidates", "list_add_checked_at", "TEXT")
        self._ensure_column(conn, "media_items", "retry_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "media_items", "next_retry_at", "TEXT")
        self._ensure_column(conn, "media_items", "last_http_status", "INTEGER")
        self._ensure_column(conn, "media_items", "error_type", "TEXT")
        self._ensure_column(conn, "media_items", "last_failed_at", "TEXT")
        self._ensure_column(conn, "media_items", "content_length", "INTEGER")
        self._ensure_column(conn, "media_items", "content_type", "TEXT")
        self._ensure_column(conn, "media_items", "sha256", "TEXT")
        self._ensure_column(conn, "media_items", "file_ext", "TEXT")
        self._ensure_column(conn, "media_items", "storage_provider", "TEXT")
        self._ensure_column(conn, "media_items", "bucket", "TEXT")
        self._ensure_column(conn, "media_items", "object_key", "TEXT")
        self._ensure_column(conn, "media_items", "etag", "TEXT")
        self._ensure_column(conn, "media_items", "uploaded_at", "TEXT")
        if self._ensure_column(conn, "media_items", "bot_pushed_at", "TEXT"):
            # Backfill existing rows so enabling queue-based push does not
            # re-push the whole historical archive on first startup.
            conn.execute(
                "UPDATE media_items SET bot_pushed_at = ? WHERE bot_pushed_at IS NULL",
                (utc_now_iso(),),
            )
        conn.execute(
            """
            UPDATE media_items
            SET status = 'missing',
                next_retry_at = NULL
            WHERE status = 'failed' AND error_type = 'x_not_found'
            """
        )

    def _ensure_column(
        self,
        conn: sqlite3.Connection,
        table: str,
        column: str,
        definition: str,
    ) -> bool:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            return True
        return False

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.OperationalError:
                # Some sandboxed or synced Windows folders cannot enable WAL.
                # Keep the app usable there, while busy_timeout still protects
                # short writer contention better than the sqlite default.
                conn.execute("PRAGMA journal_mode=OFF")
                conn.execute("PRAGMA synchronous=OFF")
            try:
                yield conn
            finally:
                conn.close()

    def upsert_artist(
        self,
        username: str,
        user_id: str,
        display_name: str | None,
        current_username: str | None = None,
    ) -> None:
        """Insert/update an artist.

        ``username`` is the stable canonical key (the handle at first add).
        ``current_username`` is the live handle observed on X right now; when an
        artist is renamed it diverges from the canonical key. Each distinct live
        handle is recorded in ``artist_username_history`` so past names are kept.
        """
        now = utc_now_iso()
        username = username.lstrip("@")
        current = (current_username or username).lstrip("@")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO artists(
                    username, user_id, display_name, enabled, created_at, updated_at,
                    current_username, health_state, last_health_checked_at
                )
                VALUES (?, ?, ?, 1, ?, ?, ?, 'unknown', ?)
                ON CONFLICT(username) DO UPDATE SET
                    user_id = excluded.user_id,
                    display_name = excluded.display_name,
                    current_username = excluded.current_username,
                    updated_at = excluded.updated_at
                """,
                (username, user_id, display_name, now, now, current, now),
            )
            conn.execute(
                """
                INSERT INTO artist_username_history(user_id, username, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, username) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at
                """,
                (user_id, current, now, now),
            )

    def set_artist_enabled(self, username: str, enabled: bool) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE artists
                SET enabled = ?, updated_at = ?
                WHERE username = ?
                """,
                (1 if enabled else 0, utc_now_iso(), username.lstrip("@")),
            )
            return cur.rowcount > 0

    def set_artist_realtime_source(self, username: str, source: str) -> bool:
        if source not in {"list", "individual"}:
            raise ValueError("realtime source must be 'list' or 'individual'")
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE artists
                SET realtime_source = ?,
                    realtime_list_error = NULL,
                    realtime_list_checked_at = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (source, utc_now_iso(), utc_now_iso(), username.lstrip("@")),
            )
            return cur.rowcount > 0

    def set_artist_realtime_membership(
        self,
        username: str,
        *,
        in_list: bool,
        error: str | None = None,
    ) -> bool:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE artists
                SET realtime_source = ?,
                    realtime_list_error = ?,
                    realtime_list_checked_at = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (
                    "list" if in_list else "individual",
                    None if in_list else error,
                    now,
                    now,
                    username.lstrip("@"),
                ),
            )
            return cur.rowcount > 0

    def set_artist_health_state(self, username: str, state: str, reason: str | None = None) -> bool:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE artists
                SET health_state = ?,
                    health_reason = ?,
                    last_health_checked_at = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (state, reason, now, now, username.lstrip("@")),
            )
            return cur.rowcount > 0

    def list_artists(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT a.username, a.user_id, a.display_name, a.enabled, a.created_at, a.updated_at,
                           a.last_checked_at, a.last_success_at, a.last_error,
                           a.init_status, a.init_started_at, a.init_completed_at, a.init_last_cursor,
                           a.init_pages_scanned, a.init_media_found, a.init_last_error,
                           a.latest_successful_fetch_at,
                           (SELECT MAX(mk.tweet_created_at) FROM media_items mk WHERE mk.username = a.username)
                               AS latest_known_tweet_at,
                           a.consecutive_failures, a.current_username, a.health_state,
                           a.health_reason, a.last_health_checked_at, a.realtime_source,
                           a.realtime_list_error, a.realtime_list_checked_at,
                           (SELECT MIN(m.tweet_created_at) FROM media_items m WHERE m.username = a.username)
                               AS oldest_known_tweet_at
                    FROM artists a
                    ORDER BY a.username
                    """
                )
            )

    def list_artist_summaries(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT a.username, a.user_id, a.display_name, a.enabled, a.created_at, a.updated_at,
                           a.last_checked_at, a.last_success_at, a.last_error,
                           a.init_status, a.init_started_at, a.init_completed_at, a.init_last_cursor,
                           a.init_pages_scanned, a.init_media_found, a.init_last_error,
                           a.latest_successful_fetch_at,
                           ms.latest_known_tweet_at,
                           a.consecutive_failures, a.current_username, a.health_state,
                           a.health_reason, a.last_health_checked_at, a.realtime_source,
                           a.realtime_list_error, a.realtime_list_checked_at,
                           ms.oldest_known_tweet_at,
                           COALESCE(ms.media_count, 0) AS media_count,
                           COALESCE(ms.failed_count, 0) AS failed_count
                    FROM artists a
                    LEFT JOIN (
                        SELECT username,
                               MAX(tweet_created_at) AS latest_known_tweet_at,
                               MIN(tweet_created_at) AS oldest_known_tweet_at,
                               SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS media_count,
                               SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count
                        FROM media_items
                        GROUP BY username
                    ) ms ON ms.username = a.username
                    ORDER BY a.username
                    """
                )
            )

    def list_artist_page(
        self,
        *,
        search: str = "",
        init_status: str = "",
        sort_by: str = "username",
        sort_dir: str = "asc",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[sqlite3.Row], int]:
        """Return the lightweight artist table view without scanning media_items."""
        sort_columns = {
            "username": "LOWER(a.username)",
            "display_name": "LOWER(COALESCE(a.display_name, ''))",
            "enabled": "a.enabled",
            "health_state": "LOWER(COALESCE(a.health_state, ''))",
            "realtime_source": "LOWER(COALESCE(a.realtime_source, ''))",
            "init_status": "LOWER(COALESCE(a.init_status, 'not_started'))",
        }
        if sort_by not in sort_columns:
            raise ValueError(f"unsupported artist sort: {sort_by}")
        direction = sort_dir.lower()
        if direction not in {"asc", "desc"}:
            raise ValueError("artist sort_dir must be 'asc' or 'desc'")

        conditions: list[str] = []
        params: list[object] = []
        normalized_search = search.strip().lstrip("@").lower()
        if normalized_search:
            escaped = (
                normalized_search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            conditions.append(
                """
                (
                    LOWER(a.username) LIKE ? ESCAPE '\\'
                    OR LOWER(COALESCE(a.current_username, '')) LIKE ? ESCAPE '\\'
                    OR LOWER(COALESCE(a.display_name, '')) LIKE ? ESCAPE '\\'
                )
                """
            )
            params.extend([pattern, pattern, pattern])
        if init_status:
            conditions.append("COALESCE(a.init_status, 'not_started') = ?")
            params.append(init_status)

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        page_params = [*params, max(1, limit), max(0, offset)]
        with self.connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM artists a {where_sql}",
                    params,
                ).fetchone()[0]
            )
            rows = list(
                conn.execute(
                    f"""
                    SELECT a.username, a.user_id, a.display_name, a.enabled,
                           a.current_username, a.health_state, a.realtime_source,
                           COALESCE(a.init_status, 'not_started') AS init_status
                    FROM artists a
                    {where_sql}
                    ORDER BY {sort_columns[sort_by]} {direction.upper()}, LOWER(a.username) ASC
                    LIMIT ? OFFSET ?
                    """,
                    page_params,
                )
            )
        return rows, total

    def list_enabled_artists(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT a.username, a.user_id, a.display_name, a.enabled, a.created_at, a.updated_at,
                           a.last_checked_at, a.last_success_at, a.last_error,
                           a.init_status, a.init_started_at, a.init_completed_at, a.init_last_cursor,
                           a.init_pages_scanned, a.init_media_found, a.init_last_error,
                           a.latest_successful_fetch_at,
                           (SELECT MAX(mk.tweet_created_at) FROM media_items mk WHERE mk.username = a.username)
                               AS latest_known_tweet_at,
                           a.consecutive_failures, a.current_username, a.health_state,
                           a.health_reason, a.last_health_checked_at, a.realtime_source,
                           a.realtime_list_error, a.realtime_list_checked_at,
                           (SELECT MIN(m.tweet_created_at) FROM media_items m WHERE m.username = a.username)
                               AS oldest_known_tweet_at
                    FROM artists a
                    WHERE a.enabled = 1
                    ORDER BY a.username
                    """
                )
            )

    def enabled_artist_user_map(self) -> dict[str, str]:
        """Return the minimal enabled watchlist map used by realtime polling."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT user_id, username
                FROM artists
                WHERE enabled = 1
                  AND user_id IS NOT NULL
                  AND user_id != ''
                  AND realtime_source = 'list'
                  AND health_state != 'suspended'
                """
            )
            return {str(row["user_id"]): row["username"] for row in rows}

    def list_realtime_individual_artists(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT username, user_id, current_username, display_name, health_state,
                           realtime_source
                    FROM artists
                    WHERE enabled = 1
                      AND realtime_source = 'individual'
                      AND health_state != 'suspended'
                    ORDER BY username
                    """
                )
            )

    def list_incremental_ready_artists(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT a.username, a.user_id, a.display_name, a.enabled, a.created_at, a.updated_at,
                           a.last_checked_at, a.last_success_at, a.last_error,
                           a.init_status, a.init_started_at, a.init_completed_at, a.init_last_cursor,
                           a.init_pages_scanned, a.init_media_found, a.init_last_error,
                           a.latest_successful_fetch_at,
                           (SELECT MAX(mk.tweet_created_at) FROM media_items mk WHERE mk.username = a.username)
                               AS latest_known_tweet_at,
                           a.consecutive_failures, a.current_username, a.health_state,
                           a.health_reason, a.last_health_checked_at, a.realtime_source,
                           a.realtime_list_error, a.realtime_list_checked_at,
                           (SELECT MIN(m.tweet_created_at) FROM media_items m WHERE m.username = a.username)
                               AS oldest_known_tweet_at
                    FROM artists a
                    WHERE a.enabled = 1
                      AND a.init_status = 'completed'
                      AND a.init_last_cursor IS NULL
                      AND a.health_state != 'suspended'
                    ORDER BY a.username
                    """
                )
            )

    def get_artist_by_user_id(self, user_id: str) -> sqlite3.Row | None:
        """Find an artist by the stable numeric id, regardless of current handle.

        Used to detect "already exists" when adding an artist whose handle (old
        or new) maps to a user already on the watchlist.
        """
        with self.connect() as conn:
            return conn.execute(
                "SELECT username, current_username, user_id FROM artists WHERE user_id = ? LIMIT 1",
                (str(user_id),),
            ).fetchone()

    def get_artist(self, username: str) -> sqlite3.Row | None:
        normalized = username.lstrip("@")
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT a.username, a.user_id, a.display_name, a.enabled, a.created_at, a.updated_at,
                       a.last_checked_at, a.last_success_at, a.last_error,
                       a.init_status, a.init_started_at, a.init_completed_at, a.init_last_cursor,
                       a.init_pages_scanned, a.init_media_found, a.init_last_error,
                       a.latest_successful_fetch_at, ms.latest_known_tweet_at,
                       a.consecutive_failures, a.current_username, a.health_state,
                       a.health_reason, a.last_health_checked_at, a.realtime_source,
                       a.realtime_list_error, a.realtime_list_checked_at,
                       ms.oldest_known_tweet_at,
                       COALESCE(ms.media_count, 0) AS media_count,
                       COALESCE(ms.failed_count, 0) AS failed_count
                FROM artists a
                LEFT JOIN (
                    SELECT username,
                           MAX(tweet_created_at) AS latest_known_tweet_at,
                           MIN(tweet_created_at) AS oldest_known_tweet_at,
                           SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS media_count,
                           SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count
                    FROM media_items
                    WHERE username = ?
                    GROUP BY username
                ) ms ON ms.username = a.username
                WHERE a.username = ?
                """,
                (normalized, normalized),
            ).fetchone()

    def mark_artist_success(self, username: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE artists
                SET last_checked_at = ?,
                    last_success_at = ?,
                    latest_successful_fetch_at = ?,
                    last_error = NULL,
                    consecutive_failures = 0,
                    health_state = 'normal',
                    health_reason = NULL,
                    last_health_checked_at = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (now, now, now, now, now, username.lstrip("@")),
            )

    def mark_artist_error(self, username: str, error: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE artists
                SET last_checked_at = ?,
                    last_error = ?,
                    consecutive_failures = consecutive_failures + 1,
                    health_state = ?,
                    health_reason = ?,
                    last_health_checked_at = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (
                    now,
                    error[:1000],
                    self._health_state_from_error(error),
                    error[:1000],
                    now,
                    now,
                    username.lstrip("@"),
                ),
            )

    def _health_state_from_error(self, error: str) -> str:
        error_type = classify_error(error)
        lowered = error.lower()
        if error_type == "x_auth":
            return "auth_blocked"
        if "not found" in lowered or "not_found" in lowered or "404" in lowered:
            return "not_found"
        if "protected" in lowered:
            return "protected"
        return "failing"

    def start_init_full(self, username: str, restart: bool) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            if restart:
                conn.execute(
                    """
                    UPDATE artists
                    SET init_status = 'running',
                        init_started_at = ?,
                        init_completed_at = NULL,
                        init_last_cursor = NULL,
                        init_pages_scanned = 0,
                        init_media_found = 0,
                        init_last_error = NULL,
                        updated_at = ?
                    WHERE username = ?
                    """,
                    (now, now, username.lstrip("@")),
                )
            else:
                conn.execute(
                    """
                    UPDATE artists
                    SET init_status = 'running',
                        init_started_at = COALESCE(init_started_at, ?),
                        init_completed_at = NULL,
                        init_last_error = NULL,
                        updated_at = ?
                    WHERE username = ?
                    """,
                    (now, now, username.lstrip("@")),
                )

    def update_init_full_progress(
        self,
        username: str,
        *,
        cursor: str | None,
        pages_scanned: int,
        media_found: int,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE artists
                SET init_last_cursor = ?,
                    init_pages_scanned = ?,
                    init_media_found = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (cursor, pages_scanned, media_found, utc_now_iso(), username.lstrip("@")),
            )

    def finish_init_full(self, username: str, status: str, error: str | None = None) -> None:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        # A non-failed init run means the account talked to X successfully, so
        # clear any stale generic scrape error / health flag (e.g. an old
        # NoAccountError) that would otherwise linger forever — init_full never
        # cleared last_error before, unlike the latest-fetch success path.
        cleared = 0 if status == "failed" else 1
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE artists
                SET init_status = ?,
                    init_completed_at = ?,
                    init_last_cursor = CASE WHEN ? = 'completed' THEN NULL ELSE init_last_cursor END,
                    init_last_error = ?,
                    last_error = CASE WHEN ? = 1 THEN NULL ELSE last_error END,
                    consecutive_failures = CASE WHEN ? = 1 THEN 0 ELSE consecutive_failures END,
                    health_state = CASE WHEN ? = 1 THEN 'normal' ELSE health_state END,
                    health_reason = CASE WHEN ? = 1 THEN NULL ELSE health_reason END,
                    updated_at = ?
                WHERE username = ?
                """,
                (
                    status,
                    completed_at,
                    status,
                    error[:1000] if error else None,
                    cleared,
                    cleared,
                    cleared,
                    cleared,
                    now,
                    username.lstrip("@"),
                ),
            )

    def media_exists_done(self, tweet_id: str, media_index: int) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT status FROM media_items WHERE tweet_id = ? AND media_index = ?",
                (tweet_id, media_index),
            ).fetchone()
            return bool(row and row["status"] in {"done", "missing"})

    def tweet_seen(self, username: str, tweet_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM media_items WHERE username = ? AND tweet_id = ? LIMIT 1",
                (username, tweet_id),
            ).fetchone()
            return row is not None

    def add_pending_media(self, item: MediaCandidate) -> bool:
        tweet_created_at = item.tweet_created_at.isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO tweets(tweet_id, username, tweet_url, posted_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(tweet_id) DO UPDATE SET
                    username = excluded.username,
                    tweet_url = excluded.tweet_url,
                    posted_at = COALESCE(tweets.posted_at, excluded.posted_at)
                """,
                (item.tweet_id, item.username, item.tweet_url, tweet_created_at),
            )
            conn.execute(
                """
                UPDATE artists
                SET latest_known_tweet_at = CASE
                        WHEN latest_known_tweet_at IS NULL OR latest_known_tweet_at < ? THEN ?
                        ELSE latest_known_tweet_at
                    END,
                    updated_at = ?
                WHERE username = ?
                """,
                (tweet_created_at, tweet_created_at, utc_now_iso(), item.username),
            )
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO media_items(
                    tweet_id, media_index, username, media_type, source_url, download_url,
                    tweet_url, tweet_created_at, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    item.tweet_id,
                    item.media_index,
                    item.username,
                    item.media_type,
                    item.source_url,
                    item.download_url,
                    item.tweet_url,
                    tweet_created_at,
                    utc_now_iso(),
                ),
            )
            return cur.rowcount > 0

    def mark_done(
        self,
        item: MediaCandidate,
        local_path: Path,
        *,
        content_length: int | None = None,
        content_type: str | None = None,
        sha256: str | None = None,
        file_ext: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET status = 'done',
                    local_path = ?,
                    error = NULL,
                    downloaded_at = ?,
                    next_retry_at = NULL,
                    last_http_status = NULL,
                    error_type = NULL,
                    content_length = ?,
                    content_type = ?,
                    sha256 = ?,
                    file_ext = ?
                WHERE tweet_id = ? AND media_index = ?
                """,
                (
                    str(local_path),
                    utc_now_iso(),
                    content_length,
                    content_type,
                    sha256,
                    file_ext,
                    item.tweet_id,
                    item.media_index,
                ),
            )

    def mark_failed(
        self,
        item: MediaCandidate,
        error: str,
        *,
        error_type: str | None = None,
        http_status: int | None = None,
    ) -> None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT retry_count FROM media_items WHERE tweet_id = ? AND media_index = ?",
                (item.tweet_id, item.media_index),
            ).fetchone()
            retry_count = int(row["retry_count"] or 0) + 1 if row else 1
            classified = error_type or classify_error(error, http_status)
            status = "missing" if classified == "x_not_found" else "failed"
            retry_at = None if status == "missing" else next_retry_at(retry_count, classified)
            conn.execute(
                """
                UPDATE media_items
                SET status = ?,
                    error = ?,
                    retry_count = ?,
                    next_retry_at = ?,
                    last_http_status = ?,
                    error_type = ?,
                    last_failed_at = ?
                WHERE tweet_id = ? AND media_index = ?
                """,
                (
                    status,
                    error[:1000],
                    retry_count,
                    retry_at,
                    http_status,
                    classified,
                    utc_now_iso(),
                    item.tweet_id,
                    item.media_index,
                ),
            )

    def get_media_item(self, tweet_id: str, media_index: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM media_items WHERE tweet_id = ? AND media_index = ?",
                (tweet_id, media_index),
            ).fetchone()

    def set_media_next_retry_at(
        self,
        tweet_id: str,
        media_index: int,
        retry_at: datetime,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET next_retry_at = ?
                WHERE tweet_id = ? AND media_index = ?
                """,
                (retry_at.astimezone(timezone.utc).isoformat(), tweet_id, media_index),
            )

    def list_retryable_media(
        self,
        *,
        username: str | None,
        limit: int,
        error_type: str | None,
        include_hard_failures: bool,
        respect_retry_schedule: bool = True,
    ) -> list[MediaCandidate]:
        conditions = ["status = 'failed'"]
        params: list[object] = []
        if respect_retry_schedule:
            conditions.append("(next_retry_at IS NULL OR next_retry_at <= ?)")
            params.append(utc_now_iso())
        if username:
            conditions.append("username = ?")
            params.append(username.lstrip("@"))
        if error_type:
            conditions.append("error_type = ?")
            params.append(error_type)
        if not include_hard_failures:
            conditions.append(
                "(error_type IS NULL OR error_type NOT IN ({0}))".format(
                    ",".join("?" for _ in HARD_ERROR_TYPES)
                )
            )
            params.extend(sorted(HARD_ERROR_TYPES))

        limit_sql = "LIMIT ?" if limit > 0 else ""
        if limit > 0:
            params.append(limit)

        sql = f"""
            SELECT *
            FROM media_items
            WHERE {' AND '.join(conditions)}
            ORDER BY last_failed_at ASC, created_at ASC
            {limit_sql}
        """

        with self.connect() as conn:
            rows = list(conn.execute(sql, params))

        items: list[MediaCandidate] = []
        for row in rows:
            items.append(
                MediaCandidate(
                    username=row["username"],
                    tweet_id=row["tweet_id"],
                    tweet_url=row["tweet_url"],
                    tweet_created_at=datetime.fromisoformat(row["tweet_created_at"]),
                    media_index=int(row["media_index"]),
                    media_type=row["media_type"],
                    source_url=row["source_url"],
                    download_url=row["download_url"],
                )
            )
        return items

    def list_missing_media_candidates(
        self,
        *,
        username: str | None,
        limit: int,
    ) -> list[MediaCandidate]:
        conditions = ["status = 'missing'"]
        params: list[object] = []
        if username:
            conditions.append("username = ?")
            params.append(username.lstrip("@"))

        limit_sql = "LIMIT ?" if limit > 0 else ""
        if limit > 0:
            params.append(limit)

        sql = f"""
            SELECT *
            FROM media_items
            WHERE {' AND '.join(conditions)}
            ORDER BY last_failed_at ASC, created_at ASC
            {limit_sql}
        """

        with self.connect() as conn:
            rows = list(conn.execute(sql, params))

        return [
            MediaCandidate(
                username=row["username"],
                tweet_id=row["tweet_id"],
                tweet_url=row["tweet_url"],
                tweet_created_at=datetime.fromisoformat(row["tweet_created_at"]),
                media_index=int(row["media_index"]),
                media_type=row["media_type"],
                source_url=row["source_url"],
                download_url=row["download_url"],
            )
            for row in rows
        ]

    def list_pending_media_candidates(self) -> list[MediaCandidate]:
        """Return every media row left unattempted by an interrupted operation."""
        with self.connect() as conn:
            rows = list(
                conn.execute(
                    """
                    SELECT *
                    FROM media_items
                    WHERE status = 'pending'
                    ORDER BY created_at ASC, tweet_created_at ASC, tweet_id ASC, media_index ASC
                    """
                )
            )
        return [
            MediaCandidate(
                username=row["username"],
                tweet_id=row["tweet_id"],
                tweet_url=row["tweet_url"],
                tweet_created_at=datetime.fromisoformat(row["tweet_created_at"]),
                media_index=int(row["media_index"]),
                media_type=row["media_type"],
                source_url=row["source_url"],
                download_url=row["download_url"],
            )
            for row in rows
        ]

    def count_pending_media(self) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM media_items WHERE status = 'pending'"
            ).fetchone()
        return int(row["count"] or 0)

    def reset_missing_media_for_retry(self, items: list[MediaCandidate]) -> None:
        if not items:
            return
        with self.connect() as conn:
            conn.executemany(
                """
                UPDATE media_items
                SET status = 'pending',
                    next_retry_at = NULL
                WHERE tweet_id = ? AND media_index = ? AND status = 'missing'
                """,
                [(item.tweet_id, item.media_index) for item in items],
            )

    def pending_bot_push(
        self,
        *,
        since_iso: str,
        until_iso: str | None = None,
        include_videos: bool = False,
        limit: int = 200,
    ) -> list[tuple[MediaCandidate, str | None]]:
        """Downloaded media not yet pushed to the bot, within the tweet-time window.

        This is the durable push queue: anything that reached status 'done'
        (regardless of which scan discovered it) is pushed exactly once.
        Joined against enabled artists so disabled accounts are never pushed.
        Returns (candidate, local_path) pairs ordered oldest tweet first.
        """
        media_types = ("photo",) if not include_videos else ("photo", "video", "animated_gif")
        placeholders = ",".join("?" for _ in media_types)
        until_sql = "AND m.tweet_created_at <= ?" if until_iso else ""
        limit_sql = "LIMIT ?" if limit > 0 else ""
        params: list[object] = [since_iso]
        if until_iso:
            params.append(until_iso)
        params.extend(media_types)
        if limit > 0:
            params.append(limit)
        with self.connect() as conn:
            rows = list(
                conn.execute(
                    f"""
                    SELECT m.*
                    FROM media_items m
                    JOIN artists a ON a.username = m.username AND a.enabled = 1
                    WHERE m.status = 'done'
                      AND m.bot_pushed_at IS NULL
                      AND m.tweet_created_at >= ?
                      {until_sql}
                      AND m.media_type IN ({placeholders})
                    ORDER BY m.tweet_created_at ASC, m.tweet_id ASC, m.media_index ASC
                    {limit_sql}
                    """,
                    params,
                )
            )
        return [
            (
                MediaCandidate(
                    username=row["username"],
                    tweet_id=row["tweet_id"],
                    tweet_url=row["tweet_url"],
                    tweet_created_at=datetime.fromisoformat(row["tweet_created_at"]),
                    media_index=int(row["media_index"]),
                    media_type=row["media_type"],
                    source_url=row["source_url"],
                    download_url=row["download_url"],
                ),
                row["local_path"],
            )
            for row in rows
        ]

    def mark_bot_pushed(self, keys: list[tuple[str, int]]) -> None:
        if not keys:
            return
        now = utc_now_iso()
        with self.connect() as conn:
            conn.executemany(
                "UPDATE media_items SET bot_pushed_at = ? WHERE tweet_id = ? AND media_index = ?",
                [(now, tweet_id, media_index) for tweet_id, media_index in keys],
            )

    def reset_bot_push(self, keys: list[tuple[str, int]]) -> None:
        if not keys:
            return
        with self.connect() as conn:
            conn.executemany(
                "UPDATE media_items SET bot_pushed_at = NULL WHERE tweet_id = ? AND media_index = ?",
                keys,
            )

    def list_failed_media_rows(self, limit: int = 50) -> list[sqlite3.Row]:
        limit_sql = "LIMIT ?" if limit > 0 else ""
        params: tuple[int, ...] = (limit,) if limit > 0 else ()
        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM media_items
                    WHERE status = 'failed'
                    ORDER BY last_failed_at DESC, created_at DESC
                    {limit_sql}
                    """,
                    params,
                )
            )

    def list_missing_media_rows(self, limit: int = 50) -> list[sqlite3.Row]:
        limit_sql = "LIMIT ?" if limit > 0 else ""
        params: tuple[int, ...] = (limit,) if limit > 0 else ()
        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM media_items
                    WHERE status = 'missing'
                    ORDER BY last_failed_at DESC, created_at DESC
                    {limit_sql}
                    """,
                    params,
                )
            )

    def list_media_rows(
        self,
        *,
        username: str | None = None,
        status: str | None = None,
        storage: str | None = None,
        media_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 60,
        offset: int = 0,
        group_by_tweet: bool = False,
    ) -> list[sqlite3.Row]:
        conditions: list[str] = []
        params: list[object] = []
        if username:
            conditions.append("username = ?")
            params.append(username.lstrip("@"))
        if status:
            conditions.append("status = ?")
            params.append(status)
        if storage == "local":
            conditions.append("local_path IS NOT NULL")
        elif storage == "oss":
            conditions.append("object_key IS NOT NULL")
        elif storage == "stored":
            conditions.append("(local_path IS NOT NULL OR object_key IS NOT NULL)")
        if media_type:
            conditions.append("media_type = ?")
            params.append(media_type)
        if date_from:
            conditions.append("tweet_created_at >= ?")
            params.append(f"{date_from}T00:00:00+00:00" if len(date_from) == 10 else date_from)
        if date_to:
            conditions.append("tweet_created_at <= ?")
            params.append(f"{date_to}T23:59:59.999999+00:00" if len(date_to) == 10 else date_to)

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_sql = "LIMIT ? OFFSET ?" if limit > 0 else ""
        if group_by_tweet:
            # Walk newest media in index order, keeping one matching row per tweet.
            matching = f"AND {' AND '.join(conditions)}" if conditions else ""
            artist_index = "INDEXED BY idx_media_items_username_created" if username else ""
            with self.connect() as conn:
                return list(conn.execute(
                    f"""
                    WITH page AS (
                        SELECT m.tweet_id, m.tweet_created_at AS sort_at
                        FROM media_items AS m {artist_index}
                        WHERE m.media_index = (
                            SELECT media_index FROM media_items
                            WHERE tweet_id = m.tweet_id {matching}
                            ORDER BY media_index ASC LIMIT 1
                        ) {matching}
                        ORDER BY m.tweet_created_at DESC, m.tweet_id DESC
                        LIMIT ? OFFSET ?
                    )
                    SELECT media_items.*
                    FROM page CROSS JOIN media_items INDEXED BY sqlite_autoindex_media_items_1 USING (tweet_id)
                    {where_sql}
                    ORDER BY page.sort_at DESC, page.tweet_id DESC, media_index ASC
                    """,
                    [*params, *params, max(1, limit), max(0, offset), *params],
                ))
        if limit > 0:
            params.extend([limit, max(0, offset)])

        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM media_items
                    {where_sql}
                    ORDER BY tweet_created_at DESC, tweet_id DESC, media_index ASC
                    {limit_sql}
                    """,
                    params,
                )
            )

    def list_artist_media_storage_rows(self, username: str) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT tweet_id, media_index, username, local_path, bucket, object_key
                    FROM media_items
                    WHERE username = ?
                    ORDER BY tweet_id, media_index
                    """,
                    (username.lstrip("@"),),
                )
            )

    def delete_artist_records(self, username: str) -> bool:
        username = username.lstrip("@")
        with self.connect() as conn:
            artist = conn.execute(
                "SELECT username, user_id FROM artists WHERE username = ?",
                (username,),
            ).fetchone()
            if artist is None:
                return False

            conn.execute("DELETE FROM media_items WHERE username = ?", (username,))
            conn.execute("DELETE FROM tweets WHERE username = ?", (username,))
            conn.execute("DELETE FROM artist_username_history WHERE user_id = ?", (artist["user_id"],))
            conn.execute("DELETE FROM artist_list_memberships WHERE user_id = ?", (artist["user_id"],))
            cur = conn.execute("DELETE FROM artists WHERE username = ?", (username,))
            return cur.rowcount > 0

    def artist_list_ids(self, user_id: str) -> tuple[str, ...]:
        with self.connect() as conn:
            return tuple(r[0] for r in conn.execute(
                "SELECT list_id FROM artist_list_memberships WHERE user_id = ? ORDER BY list_id", (user_id,)
            ))

    def record_artist_list_members(self, list_id: str, user_ids: Iterable[str], *, complete: bool = False) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if complete:
                conn.execute("DELETE FROM artist_list_memberships WHERE list_id = ?", (list_id,))
            known = {row[0] for row in conn.execute("SELECT user_id FROM artists")}
            conn.executemany(
                "INSERT OR IGNORE INTO artist_list_memberships(list_id, user_id) VALUES (?, ?)",
                ((list_id, uid) for uid in known.intersection(user_ids)),
            )
            conn.commit()

    def record_pending_list_operation(
        self,
        *,
        operation: str,
        list_id: str,
        user_id: str,
        username: str,
        error: str | None,
    ) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO pending_list_operations(
                    operation, list_id, user_id, username, retry_count,
                    last_error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(operation, list_id, user_id) DO UPDATE SET
                    username = excluded.username,
                    retry_count = pending_list_operations.retry_count + 1,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    operation,
                    str(list_id),
                    str(user_id),
                    username.lstrip("@"),
                    error,
                    now,
                    now,
                ),
            )

    def clear_pending_list_operation(
        self,
        *,
        operation: str,
        list_id: str,
        user_id: str,
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM pending_list_operations
                WHERE operation = ? AND list_id = ? AND user_id = ?
                """,
                (operation, str(list_id), str(user_id)),
            )
            return cur.rowcount > 0

    def list_pending_list_operations(
        self,
        *,
        operation: str | None = None,
        list_id: str | None = None,
    ) -> list[sqlite3.Row]:
        conditions: list[str] = []
        params: list[str] = []
        if operation:
            conditions.append("operation = ?")
            params.append(operation)
        if list_id:
            conditions.append("list_id = ?")
            params.append(str(list_id))
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM pending_list_operations
                    {where_sql}
                    ORDER BY updated_at ASC
                    """,
                    params,
                )
            )

    def list_upload_candidates(
        self,
        *,
        username: str | None = None,
        limit: int = 50,
        include_uploaded: bool = False,
    ) -> list[sqlite3.Row]:
        conditions = ["status = 'done'", "local_path IS NOT NULL"]
        if not include_uploaded:
            conditions.append("uploaded_at IS NULL")
        params: list[object] = []
        if username:
            conditions.append("username = ?")
            params.append(username.lstrip("@"))
        limit_sql = "LIMIT ?" if limit > 0 else ""
        if limit > 0:
            params.append(limit)
        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM media_items
                    WHERE {' AND '.join(conditions)}
                    ORDER BY downloaded_at ASC, created_at ASC
                    {limit_sql}
                    """,
                    params,
                )
            )

    def mark_media_uploaded(
        self,
        tweet_id: str,
        media_index: int,
        *,
        storage_provider: str,
        bucket: str,
        object_key: str,
        etag: str | None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET storage_provider = ?,
                    bucket = ?,
                    object_key = ?,
                    etag = ?,
                    uploaded_at = ?
                WHERE tweet_id = ? AND media_index = ?
                """,
                (
                    storage_provider,
                    bucket,
                    object_key,
                    etag,
                    utc_now_iso(),
                    tweet_id,
                    media_index,
                ),
            )

    def clear_media_local_path(self, tweet_id: str, media_index: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET local_path = NULL
                WHERE tweet_id = ? AND media_index = ?
                """,
                (tweet_id, media_index),
            )

    def list_artist_username_history(self, user_id: str) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT user_id, username, first_seen_at, last_seen_at
                    FROM artist_username_history
                    WHERE user_id = ?
                    ORDER BY last_seen_at DESC
                    """,
                    (user_id,),
                )
            )

    # follow candidates (bulk import triage) ---------------------------------

    def get_follow_candidate(self, user_id: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM follow_candidates WHERE user_id = ?",
                (str(user_id),),
            ).fetchone()

    def upsert_follow_candidate(
        self,
        *,
        user_id: str,
        username: str,
        display_name: str | None,
        bio: str | None,
        media_count: int,
        followers_count: int,
        statuses_count: int,
        links: list[str],
        score: int,
        signals: str | None,
        source: str | None,
    ) -> None:
        """Insert/refresh a candidate. A decided (adopted/ignored) candidate
        keeps its status and decision time on re-import; only its profile
        snapshot and score are refreshed."""
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO follow_candidates(
                    user_id, username, display_name, bio, media_count,
                    followers_count, statuses_count, links, score, signals,
                    status, source, imported_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    display_name = excluded.display_name,
                    bio = excluded.bio,
                    media_count = excluded.media_count,
                    followers_count = excluded.followers_count,
                    statuses_count = excluded.statuses_count,
                    links = excluded.links,
                    score = excluded.score,
                    signals = excluded.signals,
                    source = excluded.source,
                    imported_at = excluded.imported_at
                """,
                (
                    str(user_id),
                    username.lstrip("@"),
                    display_name,
                    bio,
                    int(media_count),
                    int(followers_count),
                    int(statuses_count),
                    json.dumps(links, ensure_ascii=False),
                    int(score),
                    signals,
                    source,
                    now,
                ),
            )

    def list_follow_candidates(self, status: str = "new") -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT * FROM follow_candidates
                    WHERE status = ?
                    ORDER BY score DESC, media_count DESC, username
                    """,
                    (status,),
                )
            )

    def count_follow_candidates(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM follow_candidates GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def set_candidate_status(self, user_ids: list[str], status: str) -> int:
        if not user_ids:
            return 0
        now = utc_now_iso()
        placeholders = ",".join("?" for _ in user_ids)
        with self.connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE follow_candidates
                SET status = ?, decided_at = ?,
                    list_add_error = CASE WHEN ? = 'adopted' THEN NULL ELSE list_add_error END,
                    list_add_checked_at = CASE WHEN ? = 'adopted' THEN NULL ELSE list_add_checked_at END
                WHERE user_id IN ({placeholders})
                """,
                (status, now, status, status, *[str(uid) for uid in user_ids]),
            )
            return cur.rowcount

    def set_candidate_list_error(self, user_id: str, error: str | None) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE follow_candidates
                SET list_add_error = ?, list_add_checked_at = ?
                WHERE user_id = ?
                """,
                (error, utc_now_iso(), str(user_id)),
            )
            return cur.rowcount > 0

    def restore_candidates(self, user_ids: list[str]) -> int:
        """Move decided candidates back to the 'new' triage list (undo)."""
        if not user_ids:
            return 0
        placeholders = ",".join("?" for _ in user_ids)
        with self.connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE follow_candidates
                SET status = 'new', decided_at = NULL
                WHERE user_id IN ({placeholders})
                """,
                tuple(str(uid) for uid in user_ids),
            )
            return cur.rowcount

    def list_tweets(self, limit: int = 50) -> list[sqlite3.Row]:
        limit_sql = "LIMIT ?" if limit > 0 else ""
        params: tuple[int, ...] = (limit,) if limit > 0 else ()
        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM tweets
                    ORDER BY posted_at DESC
                    {limit_sql}
                    """,
                    params,
                )
            )

    def dashboard_summary(self) -> dict[str, object]:
        with self.connect() as conn:
            artist_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled,
                    SUM(CASE WHEN health_state = 'failing' THEN 1 ELSE 0 END) AS failing,
                    SUM(CASE WHEN health_state = 'auth_blocked' THEN 1 ELSE 0 END) AS auth_blocked,
                    SUM(CASE WHEN health_state = 'suspended' THEN 1 ELSE 0 END) AS suspended
                FROM artists
                """
            ).fetchone()
            media_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'missing' THEN 1 ELSE 0 END) AS missing
                FROM media_items
                """
            ).fetchone()
            account_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS managed,
                    SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled,
                    SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN locked_until IS NOT NULL THEN 1 ELSE 0 END) AS locked
                FROM accounts
                """
            ).fetchone()
            storage_counts = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'done' AND local_path IS NOT NULL THEN 1 ELSE 0 END) AS local_done,
                    SUM(CASE WHEN uploaded_at IS NOT NULL THEN 1 ELSE 0 END) AS oss_uploaded
                FROM media_items
                """
            ).fetchone()
            last_run = conn.execute(
                """
                SELECT *
                FROM runs
                ORDER BY started_at DESC
                LIMIT 1
                """
            ).fetchone()
            last_fetch = conn.execute(
                """
                SELECT finished_at
                FROM runs
                WHERE mode = 'scheduled_incremental' AND finished_at IS NOT NULL
                ORDER BY finished_at DESC
                LIMIT 1
                """
            ).fetchone()
            recent_failures = list(
                conn.execute(
                    """
                    SELECT tweet_id, media_index, username, media_type, tweet_url,
                           tweet_created_at, error, error_type, last_failed_at
                    FROM media_items
                    WHERE status = 'failed'
                    ORDER BY last_failed_at DESC, created_at DESC
                    LIMIT 5
                    """
                )
            )

        return {
            "artists": {
                "total": int(artist_counts["total"] or 0),
                "enabled": int(artist_counts["enabled"] or 0),
                "failing": int(artist_counts["failing"] or 0),
                "auth_blocked": int(artist_counts["auth_blocked"] or 0),
                "suspended": int(artist_counts["suspended"] or 0),
            },
            "media": {
                "total": int(media_counts["total"] or 0),
                "done": int(media_counts["done"] or 0),
                "failed": int(media_counts["failed"] or 0),
                "pending": int(media_counts["pending"] or 0),
                "missing": int(media_counts["missing"] or 0),
            },
            "accounts": {
                "managed": int(account_counts["managed"] or 0),
                "enabled": int(account_counts["enabled"] or 0),
                "active": int(account_counts["active"] or 0),
                "locked": int(account_counts["locked"] or 0),
            },
            "storage": {
                "local_done": int(storage_counts["local_done"] or 0),
                "oss_uploaded": int(storage_counts["oss_uploaded"] or 0),
            },
            "last_fetch_at": last_fetch["finished_at"] if last_fetch else None,
            "recent_failures": [dict(row) for row in recent_failures],
            "last_run": dict(last_run) if last_run else None,
        }

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, utc_now_iso()),
            )

    def get_setting(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def list_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings ORDER BY key")}

    def record_account_cooldown(
        self,
        *,
        account_username: str,
        queue: str,
        reason: str,
        locked_until: datetime,
        last_http_status: int | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO account_cooldowns(
                    account_username, queue, reason, locked_until, last_http_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_username, queue) DO UPDATE SET
                    reason = excluded.reason,
                    locked_until = excluded.locked_until,
                    last_http_status = excluded.last_http_status,
                    created_at = excluded.created_at
                """,
                (
                    account_username,
                    queue,
                    reason,
                    locked_until.astimezone(timezone.utc).isoformat(),
                    last_http_status,
                    utc_now_iso(),
                ),
            )

    def record_generic_cooldown(self, *, queue: str, reason: str, minutes: int = 15) -> None:
        self.record_account_cooldown(
            account_username="unknown",
            queue=queue,
            reason=reason,
            locked_until=datetime.now(timezone.utc) + timedelta(minutes=minutes),
            last_http_status=None,
        )

    def list_account_cooldowns(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT account_username, queue, reason, locked_until, last_http_status, created_at
                    FROM account_cooldowns
                    ORDER BY locked_until
                    """
                )
            )

    def upsert_account(
        self,
        *,
        username: str,
        auth_token: str | None,
        ct0: str | None,
        cookie_json: str | None = None,
        proxy: str | None = None,
        note: str | None = None,
        enabled: bool = True,
    ) -> None:
        username = username.lstrip("@").strip()
        now = utc_now_iso()
        has_auth_token = 1 if auth_token else 0
        has_ct0 = 1 if ct0 else 0
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts(
                    username, enabled, proxy, note, created_at, updated_at,
                    has_auth_token, has_ct0, active
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    enabled = excluded.enabled,
                    proxy = excluded.proxy,
                    note = excluded.note,
                    updated_at = excluded.updated_at,
                    has_auth_token = excluded.has_auth_token,
                    has_ct0 = excluded.has_ct0,
                    active = CASE WHEN excluded.enabled = 1 AND excluded.has_ct0 = 1 THEN active ELSE 0 END,
                    last_error = NULL
                """,
                (
                    username,
                    1 if enabled else 0,
                    proxy or None,
                    note or None,
                    now,
                    now,
                    has_auth_token,
                    has_ct0,
                    1 if enabled and has_ct0 else 0,
                ),
            )
            conn.execute(
                """
                INSERT INTO account_secrets(username, auth_token, ct0, cookie_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    auth_token = excluded.auth_token,
                    ct0 = excluded.ct0,
                    cookie_json = excluded.cookie_json,
                    updated_at = excluded.updated_at
                """,
                (username, auth_token, ct0, cookie_json, now),
            )

    def list_accounts(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT username, enabled, proxy, note, created_at, updated_at,
                           last_used_at, last_error, has_auth_token, has_ct0,
                           active, locked_until
                    FROM accounts
                    ORDER BY username
                    """
                )
            )

    def list_enabled_accounts_with_secrets(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT a.username, a.enabled, a.proxy, a.note, a.has_auth_token, a.has_ct0,
                           a.active, a.locked_until, s.auth_token, s.ct0, s.cookie_json
                    FROM accounts a
                    LEFT JOIN account_secrets s ON s.username = a.username
                    WHERE a.enabled = 1
                    ORDER BY a.username
                    """
                )
            )

    def get_account(self, username: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT username, enabled, proxy, note, created_at, updated_at,
                       last_used_at, last_error, has_auth_token, has_ct0,
                       active, locked_until
                FROM accounts
                WHERE username = ?
                """,
                (username.lstrip("@"),),
            ).fetchone()

    def get_account_secret(self, username: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT username, auth_token, ct0, cookie_json, updated_at
                FROM account_secrets
                WHERE username = ?
                """,
                (username.lstrip("@"),),
            ).fetchone()

    def set_account_enabled(self, username: str, enabled: bool) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE accounts
                SET enabled = ?,
                    active = CASE WHEN ? = 0 THEN 0 ELSE active END,
                    updated_at = ?
                WHERE username = ?
                """,
                (1 if enabled else 0, 1 if enabled else 0, utc_now_iso(), username.lstrip("@")),
            )
            return cur.rowcount > 0

    def delete_account(self, username: str) -> bool:
        username = username.lstrip("@")
        with self.connect() as conn:
            conn.execute("DELETE FROM account_secrets WHERE username = ?", (username,))
            cur = conn.execute("DELETE FROM accounts WHERE username = ?", (username,))
            return cur.rowcount > 0

    def mark_account_sync_result(
        self,
        username: str,
        *,
        active: bool,
        error: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE accounts
                SET active = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE username = ?
                """,
                (1 if active else 0, error[:1000] if error else None, utc_now_iso(), username.lstrip("@")),
            )

    def create_run(self, mode: str, run_id: str | None = None) -> str:
        run_id = run_id or str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO runs(run_id, mode, status, started_at)
                VALUES (?, ?, 'running', ?)
                """,
                (run_id, mode, utc_now_iso()),
            )
        return run_id

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        artists_processed: int,
        media_done: int,
        media_failed: int,
        error: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?,
                    finished_at = ?,
                    artists_processed = ?,
                    media_done = ?,
                    media_failed = ?,
                    error = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    utc_now_iso(),
                    artists_processed,
                    media_done,
                    media_failed,
                    error[:1000] if error else None,
                    run_id,
                ),
            )

    def get_run(self, run_id: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()

    def list_runs(self, limit: int = 20) -> list[sqlite3.Row]:
        limit_sql = "LIMIT ?" if limit > 0 else ""
        params: tuple[int, ...] = (limit,) if limit > 0 else ()
        with self.connect() as conn:
            return list(
                conn.execute(
                    f"""
                    SELECT *
                    FROM runs
                    ORDER BY started_at DESC
                    {limit_sql}
                    """,
                    params,
                )
            )

    def save_background_task(self, snapshot: dict) -> None:
        task_id = snapshot.get("task_id")
        if not task_id:
            raise ValueError("background task snapshot has no task_id")
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO background_tasks(
                    task_id, operation, label, active, phase, started_at,
                    finished_at, snapshot_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    operation = excluded.operation,
                    label = excluded.label,
                    active = excluded.active,
                    phase = excluded.phase,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    snapshot_json = excluded.snapshot_json,
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    snapshot.get("operation") or "unknown",
                    snapshot.get("label") or "后台任务",
                    1 if snapshot.get("active") else 0,
                    snapshot.get("phase") or "unknown",
                    snapshot.get("started_at"),
                    snapshot.get("finished_at"),
                    json.dumps(snapshot, ensure_ascii=False),
                    now,
                    now,
                ),
            )

    def list_background_task_snapshots(self, limit: int = 100) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT snapshot_json
                FROM background_tasks
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        snapshots: list[dict] = []
        for row in rows:
            try:
                value = json.loads(row["snapshot_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                snapshots.append(value)
        return snapshots

    def mark_background_tasks_interrupted(self) -> int:
        now = utc_now_iso()
        changed = 0
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT task_id, snapshot_json FROM background_tasks WHERE active = 1"
            ).fetchall()
            for row in rows:
                try:
                    snapshot = json.loads(row["snapshot_json"])
                except (TypeError, json.JSONDecodeError):
                    snapshot = {"task_id": row["task_id"]}
                snapshot.update(
                    {
                        "active": False,
                        "phase": "interrupted",
                        "finished_at": now,
                        "message": "后端重启，任务已中断",
                        "error": "后端进程在任务完成前重启",
                    }
                )
                conn.execute(
                    """
                    UPDATE background_tasks
                    SET active = 0, phase = 'interrupted', finished_at = ?,
                        snapshot_json = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (now, json.dumps(snapshot, ensure_ascii=False), now, row["task_id"]),
                )
                changed += 1
        return changed

    def prune_background_tasks(self, keep: int = 100) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM background_tasks
                WHERE active = 0
                  AND task_id NOT IN (
                      SELECT task_id
                      FROM background_tasks
                      ORDER BY updated_at DESC
                      LIMIT ?
                  )
                """,
                (max(1, keep),),
            )
            return cur.rowcount
