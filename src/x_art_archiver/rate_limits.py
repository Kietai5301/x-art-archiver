from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import ArchiveDb


@dataclass(frozen=True)
class RateLimitItem:
    username: str
    queue: str
    source: str
    requests_used: int = 0
    remaining: int | None = None
    limit: int | None = None
    reset_at: str | None = None
    locked_until: str | None = None
    is_locked: bool = False
    active: bool | None = None
    last_used: str | None = None
    error_msg: str | None = None
    reason: str | None = None
    last_http_status: int | None = None


def list_rate_limits(db: ArchiveDb, twscrape_db: Path) -> list[dict[str, Any]]:
    items = read_twscrape_rate_limits(twscrape_db)
    items.extend(read_app_cooldowns(db))
    return [item.__dict__ for item in sorted(items, key=_sort_key)]


def read_twscrape_rate_limits(accounts_db: Path) -> list[RateLimitItem]:
    if not accounts_db.exists():
        return []

    try:
        with closing(sqlite3.connect(accounts_db)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT username, active, locks, stats, last_used, error_msg
                FROM accounts
                ORDER BY username
                """
            ).fetchall()
    except sqlite3.Error:
        return []

    items: list[RateLimitItem] = []
    now = datetime.now(timezone.utc)
    for row in rows:
        locks = _json_object(row["locks"])
        stats = _json_object(row["stats"])
        queues = sorted(set(locks) | set(stats))
        for queue in queues:
            locked_until = _parse_twscrape_datetime(locks.get(queue))
            is_locked = bool(locked_until and locked_until > now)
            items.append(
                RateLimitItem(
                    username=str(row["username"]),
                    queue=str(queue),
                    source="twscrape",
                    requests_used=_int_value(stats.get(queue)),
                    remaining=0 if is_locked else None,
                    limit=None,
                    reset_at=locked_until.isoformat() if locked_until else None,
                    locked_until=locked_until.isoformat() if locked_until else None,
                    is_locked=is_locked,
                    active=bool(row["active"]),
                    last_used=str(row["last_used"]) if row["last_used"] else None,
                    error_msg=str(row["error_msg"]) if row["error_msg"] else None,
                )
            )
    return items


def read_app_cooldowns(db: ArchiveDb) -> list[RateLimitItem]:
    items: list[RateLimitItem] = []
    now = datetime.now(timezone.utc)
    for row in db.list_account_cooldowns():
        locked_until = _parse_iso_datetime(row["locked_until"])
        is_locked = bool(locked_until and locked_until > now)
        items.append(
            RateLimitItem(
                username=row["account_username"],
                queue=row["queue"],
                source="app",
                remaining=0 if is_locked else None,
                reset_at=locked_until.isoformat() if locked_until else row["locked_until"],
                locked_until=locked_until.isoformat() if locked_until else row["locked_until"],
                is_locked=is_locked,
                reason=row["reason"],
                last_http_status=row["last_http_status"],
            )
        )
    return items


def _json_object(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _int_value(raw: Any) -> int:
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _parse_twscrape_datetime(raw: Any) -> datetime | None:
    if not raw:
        return None
    value = str(raw).strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = f"{value[:-1]}+00:00"
    if "T" not in value and " " in value:
        value = value.replace(" ", "T", 1)
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_iso_datetime(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sort_key(item: RateLimitItem) -> tuple[str, str, str]:
    return (item.username, item.queue, item.source)
