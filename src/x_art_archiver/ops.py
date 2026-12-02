from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import AppConfig
from .db import ArchiveDb


@dataclass(frozen=True)
class ConfigValidationResult:
    ok: bool
    errors: list[str]
    warnings: list[str]
    oss: dict[str, object]
    storage_mode: str


def validate_config(config: AppConfig) -> ConfigValidationResult:
    errors: list[str] = []
    warnings: list[str] = []
    allowed_modes = {
        "local_only",
        "local_then_upload",
        "upload_then_keep",
        "upload_then_delete",
        "thumbnail_only",
    }
    if config.storage_mode not in allowed_modes:
        errors.append(f"invalid storage mode: {config.storage_mode}")
    try:
        hour_raw, minute_raw = config.daily_run_time.split(":", 1)
        hour = int(hour_raw)
        minute = int(minute_raw)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError:
        errors.append("daily run time must be HH:MM")

    oss_values = {
        "endpoint_url": config.oss_endpoint_url,
        "access_key_id": config.oss_access_key_id,
        "secret_access_key": config.oss_secret_access_key,
        "bucket": config.oss_bucket,
    }
    provided = [name for name, value in oss_values.items() if value]
    if provided and len(provided) != len(oss_values):
        errors.append("OSS config is incomplete")
    if config.storage_mode != "local_only" and not config.oss.configured:
        errors.append("OSS config is required for non-local storage modes")
    if not config.oss.configured:
        warnings.append("OSS is not configured; local-only operation remains available")

    return ConfigValidationResult(
        ok=not errors,
        errors=errors,
        warnings=warnings,
        oss={
            "configured": config.oss.configured,
            "endpoint_url": config.oss_endpoint_url,
            "bucket": config.oss_bucket,
            "region": config.oss_region,
            "prefix": config.oss_prefix,
            "has_access_key_id": bool(config.oss_access_key_id),
            "has_secret_access_key": bool(config.oss_secret_access_key),
        },
        storage_mode=config.storage_mode,
    )


def backup_database(db_path: Path, output_dir: Path) -> Path:
    if not db_path.exists():
        raise FileNotFoundError(db_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = output_dir / f"{db_path.stem}-{stamp}{db_path.suffix}"
    shutil.copy2(db_path, target)
    return target


def export_artists(db: ArchiveDb, path: Path) -> Path:
    rows = []
    for row in db.list_artists():
        rows.append(
            {
                "username": row["username"],
                "user_id": row["user_id"],
                "display_name": row["display_name"],
                "enabled": bool(row["enabled"]),
            }
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def import_artists(db: ArchiveDb, path: Path) -> dict[str, int]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "artists" in data:
        data = data["artists"]
    if not isinstance(data, list):
        raise ValueError("artists import must be a list or an object with artists")

    imported = 0
    skipped = 0
    for item in data:
        try:
            username = str(item["username"]).lstrip("@")
            user_id = str(item.get("user_id") or username)
            display_name = item.get("display_name")
            db.upsert_artist(username, user_id, display_name)
            if "enabled" in item:
                db.set_artist_enabled(username, bool(item["enabled"]))
            imported += 1
        except Exception:
            skipped += 1
    return {"imported": imported, "skipped": skipped}
