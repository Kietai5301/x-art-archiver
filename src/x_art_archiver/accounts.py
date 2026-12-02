from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .db import ArchiveDb


@dataclass(frozen=True)
class ImportAccountsResult:
    imported: int = 0
    skipped: int = 0
    errors: dict[str, str] | None = None


@dataclass(frozen=True)
class SyncAccountsResult:
    synced: int = 0
    skipped: int = 0
    failed: int = 0
    errors: dict[str, str] | None = None


def _normalize_username(username: str) -> str:
    username = (username or "").lstrip("@").strip()
    if not username:
        raise ValueError("username is required")
    return username


def _cookie_json(auth_token: str | None, ct0: str | None, cookie_json: str | None = None) -> str:
    if cookie_json:
        parsed = json.loads(cookie_json)
        if isinstance(parsed, dict) and "cookies" in parsed:
            parsed = parsed["cookies"]
        if isinstance(parsed, list):
            cookies = {str(item["name"]): str(item["value"]) for item in parsed}
        elif isinstance(parsed, dict):
            cookies = {str(key): str(value) for key, value in parsed.items()}
        else:
            raise ValueError("cookie_json must be a dict, a cookie list, or an object with cookies")
    else:
        cookies = {}

    if auth_token:
        cookies["auth_token"] = auth_token
    if ct0:
        cookies["ct0"] = ct0
    return json.dumps(cookies, ensure_ascii=True, separators=(",", ":"))


def add_cookie_account(
    db: ArchiveDb,
    *,
    username: str,
    auth_token: str | None,
    ct0: str | None,
    cookie_json: str | None = None,
    proxy: str | None = None,
    note: str | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    username = _normalize_username(username)
    cookie_payload = _cookie_json(auth_token, ct0, cookie_json)
    parsed = json.loads(cookie_payload)
    auth_token = auth_token or parsed.get("auth_token")
    ct0 = ct0 or parsed.get("ct0")
    db.upsert_account(
        username=username,
        auth_token=auth_token,
        ct0=ct0,
        cookie_json=cookie_payload,
        proxy=proxy,
        note=note,
        enabled=enabled,
    )
    row = db.get_account(username)
    return dict(row) if row else {}


def import_accounts_file(db: ArchiveDb, path: Path) -> ImportAccountsResult:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        records = _read_csv(path)
    elif suffix == ".json":
        records = _read_json(path)
    else:
        raise ValueError("account import file must be .csv or .json")

    imported = 0
    skipped = 0
    errors: dict[str, str] = {}
    for index, record in enumerate(records, start=1):
        label = str(record.get("username") or f"row-{index}")
        try:
            add_cookie_account(
                db,
                username=str(record.get("username") or ""),
                auth_token=_optional_str(record.get("auth_token")),
                ct0=_optional_str(record.get("ct0")),
                cookie_json=_optional_str(record.get("cookie_json")),
                proxy=_optional_str(record.get("proxy")),
                note=_optional_str(record.get("note")),
                enabled=_bool_value(record.get("enabled"), True),
            )
            imported += 1
        except Exception as exc:
            skipped += 1
            errors[label] = f"{exc.__class__.__name__}: {exc}"
    return ImportAccountsResult(imported=imported, skipped=skipped, errors=errors)


def _read_csv(path: Path) -> list[dict[str, Any]]:
    with path.open("r", newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def _read_json(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "accounts" in data:
        data = data["accounts"]
    if not isinstance(data, list):
        raise ValueError("JSON account import must be a list or an object with accounts")
    return [dict(item) for item in data]


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _bool_value(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off", "disabled"}


def set_account_enabled(db: ArchiveDb, username: str, enabled: bool) -> bool:
    return db.set_account_enabled(username, enabled)


def delete_account(db: ArchiveDb, username: str) -> bool:
    return db.delete_account(username)


def export_accounts_redacted(db: ArchiveDb, path: Path) -> Path:
    rows = []
    for row in db.list_accounts():
        item = dict(row)
        item.pop("last_error", None)
        rows.append(item)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def sync_twscrape_accounts(db: ArchiveDb, accounts_db: Path) -> SyncAccountsResult:
    try:
        from twscrape.accounts_pool import AccountsPool
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("twscrape is not installed") from exc

    accounts_db.parent.mkdir(parents=True, exist_ok=True)
    pool = AccountsPool(str(accounts_db))
    synced = 0
    skipped = 0
    failed = 0
    errors: dict[str, str] = {}
    enabled_usernames = set()

    for row in db.list_enabled_accounts_with_secrets():
        username = row["username"]
        enabled_usernames.add(username)
        cookie_json = row["cookie_json"] or _cookie_json(row["auth_token"], row["ct0"])
        cookies = json.loads(cookie_json)
        if not cookies.get("auth_token") or not cookies.get("ct0"):
            skipped += 1
            db.mark_account_sync_result(username, active=False, error="missing auth_token or ct0")
            continue

        try:
            await pool.delete_accounts(username)
            await pool.add_account_cookies(username, cookie_json)
            await pool.set_active(username, True)
            db.mark_account_sync_result(username, active=True)
            synced += 1
        except Exception as exc:
            failed += 1
            error = f"{exc.__class__.__name__}: {exc}"
            errors[username] = error
            db.mark_account_sync_result(username, active=False, error=error)

    for row in db.list_accounts():
        username = row["username"]
        if username in enabled_usernames:
            continue
        try:
            await pool.delete_accounts(username)
        except Exception:
            pass
        db.mark_account_sync_result(username, active=False)
        skipped += 1

    return SyncAccountsResult(synced=synced, skipped=skipped, failed=failed, errors=errors)
