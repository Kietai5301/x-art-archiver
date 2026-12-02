from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from .config import OssConfig
from .db import ArchiveDb
from .progress import ProgressTracker


@dataclass(frozen=True)
class UploadLocalResult:
    selected: int = 0
    uploaded: int = 0
    skipped: int = 0
    failed: int = 0
    deleted_local: int = 0
    planned_keys: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DeleteArtistArchiveResult:
    username: str
    media_rows: int = 0
    deleted_local: int = 0
    missing_local: int = 0
    deleted_oss: int = 0
    deleted_db: bool = False
    errors: dict[str, str] = field(default_factory=dict)


def build_object_key(row, prefix: str = "") -> str:
    ext = row["file_ext"] or Path(row["local_path"] or "").suffix or ".jpg"
    ext = "." + ext.lstrip(".")
    created_date = str(row["tweet_created_at"] or "")[:10]
    if len(created_date) != 10 or created_date[4] != "-" or created_date[7] != "-":
        created_date = "unknown-date"
    month = created_date[:7] if created_date != "unknown-date" else "unknown-date"
    media_type = str(row["media_type"] or "media").replace("/", "_")
    filename = f"{created_date}_{row['tweet_id']}_{row['media_index']}_{media_type}{ext}"
    parts = [part.strip("/") for part in [prefix, row["username"], month] if part]
    return "/".join([*parts, filename])


def create_s3_client(oss: OssConfig, *, client_config=None):
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("boto3 is required for real OSS upload") from exc

    return boto3.client(
        "s3",
        endpoint_url=oss.endpoint_url,
        aws_access_key_id=oss.access_key_id,
        aws_secret_access_key=oss.secret_access_key,
        region_name=oss.region,
        config=client_config,
    )


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _delete_empty_parent_dirs(path: Path, root: Path) -> None:
    current = path.parent
    while current != root and _is_relative_to(current, root):
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def delete_artist_archive(
    *,
    db: ArchiveDb,
    username: str,
    download_dir: Path,
    oss: OssConfig,
    delete_local: bool = True,
    delete_oss: bool = True,
    s3_client=None,
) -> DeleteArtistArchiveResult:
    username = username.lstrip("@")
    if db.get_artist(username) is None:
        raise KeyError("artist not found")

    rows = db.list_artist_media_storage_rows(username)
    errors: dict[str, str] = {}
    deleted_local = 0
    missing_local = 0
    deleted_oss = 0

    object_groups: dict[str, list[str]] = {}
    for row in rows:
        object_key = row["object_key"]
        if not object_key:
            continue
        bucket = row["bucket"] or oss.bucket
        if not bucket:
            errors[f"{row['tweet_id']}:{row['media_index']}:oss"] = "missing OSS bucket"
            continue
        object_groups.setdefault(bucket, []).append(object_key)
    if delete_oss and object_groups and not oss.configured:
        errors["oss"] = "OSS is not fully configured"
    if errors:
        return DeleteArtistArchiveResult(
            username=username,
            media_rows=len(rows),
            errors=errors,
        )

    if delete_local:
        download_root = download_dir.resolve()
        for row in rows:
            raw_path = row["local_path"]
            if not raw_path:
                continue
            path = Path(raw_path)
            resolved = path.resolve(strict=False)
            label = f"{row['tweet_id']}:{row['media_index']}:local"
            if not _is_relative_to(resolved, download_root):
                errors[label] = f"refusing to delete outside download_dir: {raw_path}"
                continue
            if not resolved.exists():
                missing_local += 1
                continue
            if not resolved.is_file():
                errors[label] = f"not a file: {raw_path}"
                continue
            try:
                resolved.unlink()
                deleted_local += 1
                _delete_empty_parent_dirs(resolved, download_root)
            except OSError as exc:
                errors[label] = f"{exc.__class__.__name__}: {exc}"

    if delete_oss and object_groups:
        client = s3_client or create_s3_client(oss)
        for bucket, keys in object_groups.items():
            for start in range(0, len(keys), 1000):
                batch = keys[start : start + 1000]
                try:
                    response = client.delete_objects(
                        Bucket=bucket,
                        Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
                    )
                except Exception as exc:
                    errors[f"oss:{bucket}:{start}"] = f"{exc.__class__.__name__}: {exc}"
                    continue
                for item in response.get("Errors", []):
                    key = item.get("Key", "")
                    code = item.get("Code", "unknown")
                    message = item.get("Message", "")
                    errors[f"oss:{bucket}:{key}"] = f"{code}: {message}".strip()
                deleted_oss += len(batch) - len(response.get("Errors", []))

    if errors:
        return DeleteArtistArchiveResult(
            username=username,
            media_rows=len(rows),
            deleted_local=deleted_local,
            missing_local=missing_local,
            deleted_oss=deleted_oss,
            deleted_db=False,
            errors=errors,
        )

    deleted_db = db.delete_artist_records(username)
    return DeleteArtistArchiveResult(
        username=username,
        media_rows=len(rows),
        deleted_local=deleted_local,
        missing_local=missing_local,
        deleted_oss=deleted_oss,
        deleted_db=deleted_db,
    )


def upload_local_media(
    *,
    db: ArchiveDb,
    oss: OssConfig,
    dry_run: bool,
    username: str | None = None,
    limit: int = 50,
    concurrency: int = 8,
    delete_local_after_upload: bool = False,
    keep_thumbnail_only: bool = False,
    include_uploaded: bool = False,
    s3_client=None,
    progress: ProgressTracker | None = None,
) -> UploadLocalResult:
    if not oss.configured:
        raise ValueError("OSS is not fully configured")
    if keep_thumbnail_only:
        raise NotImplementedError("thumbnail-only retention is planned but not implemented in v1.0")

    if limit < 0:
        raise ValueError("upload limit must be 0 or greater")
    concurrency = min(64, max(1, concurrency))
    rows = db.list_upload_candidates(username=username, limit=limit, include_uploaded=include_uploaded)
    preview_pairs = [(row, build_object_key(row, oss.prefix)) for row in rows[:100]]
    planned_keys = [object_key for _, object_key in preview_pairs]
    if progress:
        progress.set_upload_queue(preview_pairs, total=len(rows))
    if dry_run:
        return UploadLocalResult(selected=len(rows), planned_keys=planned_keys)

    client = s3_client or create_s3_client(oss)
    uploaded = 0
    skipped = 0
    failed = 0
    deleted_local = 0
    errors: dict[str, str] = {}

    def upload_one(row, object_key: str):
        path = Path(row["local_path"])
        if not path.exists() or not path.is_file():
            return row, object_key, path, "skipped", None, "local file missing"
        try:
            if progress:
                progress.upload_started(row, object_key)
            extra_args = {}
            if row["content_type"]:
                extra_args["ContentType"] = row["content_type"]
            kwargs = {"ExtraArgs": extra_args} if extra_args else {}
            client.upload_file(str(path), oss.bucket, object_key, **kwargs)
            etag = None
            try:
                head = client.head_object(Bucket=oss.bucket, Key=object_key)
                etag = str(head.get("ETag", "")).strip('"') or None
            except Exception:
                etag = None

            return row, object_key, path, "uploaded", etag, None
        except Exception as exc:
            return row, object_key, path, "failed", None, f"{exc.__class__.__name__}: {exc}"

    batch_size = concurrency * 4
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="oss-upload") as executor:
        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            futures = [
                executor.submit(upload_one, row, build_object_key(row, oss.prefix))
                for row in batch
            ]
            for future in as_completed(futures):
                row, object_key, path, status, etag, error = future.result()
                label = f"{row['tweet_id']}:{row['media_index']}"
                if status == "skipped":
                    skipped += 1
                    errors[label] = error or "local file missing"
                    if progress:
                        progress.upload_finished(row, object_key, "skipped")
                    continue
                if status == "failed":
                    failed += 1
                    errors[label] = error or "upload failed"
                    if progress:
                        progress.upload_finished(row, object_key, "failed")
                    continue

                try:
                    db.mark_media_uploaded(
                        row["tweet_id"],
                        int(row["media_index"]),
                        storage_provider="s3",
                        bucket=oss.bucket or "",
                        object_key=object_key,
                        etag=etag,
                    )
                    uploaded += 1
                    if delete_local_after_upload:
                        try:
                            path.unlink()
                            db.clear_media_local_path(row["tweet_id"], int(row["media_index"]))
                            deleted_local += 1
                        except OSError as exc:
                            errors[label] = f"delete failed after upload: {exc}"
                    if progress:
                        progress.upload_finished(row, object_key, "done")
                except Exception as exc:
                    failed += 1
                    errors[label] = f"{exc.__class__.__name__}: {exc}"
                    if progress:
                        progress.upload_finished(row, object_key, "failed")

    return UploadLocalResult(
        selected=len(rows),
        uploaded=uploaded,
        skipped=skipped,
        failed=failed,
        deleted_local=deleted_local,
        planned_keys=planned_keys,
        errors=errors,
    )
