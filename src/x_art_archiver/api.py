from __future__ import annotations

import hashlib
import json
import logging
import math
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any

from anyio import CapacityLimiter, to_thread
from botocore.config import Config
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from PIL import Image
from pydantic import BaseModel, Field

from . import __version__
from .accounts import (
    add_cookie_account,
    delete_account,
    import_accounts_file,
    set_account_enabled,
    sync_twscrape_accounts,
)
from .config import AppConfig
from .bot_notifier import BotNotifier
from .db import ArchiveDb
from .downloader import MediaDownloader
from .list_membership import ListMemberSnapshot, RealtimeListMembership
from .jobs import BackgroundJobManager, JobOutcome
from .ops import validate_config
from .progress import ProgressManager, ProgressTracker
from .rate_limits import list_rate_limits
from .services import (
    _format_operation_error,
    adopt_candidates,
    fetch_latest,
    fetch_realtime_following,
    fetch_realtime_list,
    fetch_watchlist,
    ignore_candidates,
    import_following,
    init_full,
    restore_candidates,
    retry_failed,
    retry_missing,
)
from .storage import create_s3_client, delete_artist_archive, upload_local_media
from .thumbnails import MAX_SOURCE_BYTES, ThumbnailCache, make_thumbnail, thumbnail_key
from .twitter_client import TwitterMediaClient
from .web_auth import install_web_auth

LOGGER = logging.getLogger(__name__)


def _row_to_dict(row) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def _db(config: AppConfig) -> ArchiveDb:
    return ArchiveDb(config.app_db)


def _client(config: AppConfig) -> TwitterMediaClient:
    return TwitterMediaClient(accounts_db=config.twscrape_db, proxy=config.proxy)


def _downloader(config: AppConfig, db: ArchiveDb, progress: ProgressTracker | None = None) -> MediaDownloader:
    return MediaDownloader(
        db=db,
        download_dir=config.download_dir,
        concurrency=config.download_concurrency,
        timeout_seconds=config.request_timeout_seconds,
        progress=progress,
    )


def _bot_notifier(config: AppConfig) -> BotNotifier | None:
    if not config.bot_push_enabled:
        return None
    return BotNotifier(
        url=config.bot_push_url,
        token=config.bot_push_token,
        max_items=config.bot_push_max_items,
        timeout_seconds=config.bot_push_timeout_seconds,
    )


def _job_key(operation: str, payload: Any = None) -> str:
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, default=str).encode("utf-8")
    return f"{operation}:{hashlib.sha256(encoded).hexdigest()}"


def _save_candidate_list_snapshot(config: AppConfig, snapshot: ListMemberSnapshot) -> None:
    filename = (
        f"candidate_list_snapshot_{int(snapshot.list_id)}.json" if len(config.configured_list_ids) > 1
        else "candidate_list_snapshot.json"
    )
    path = config.app_db.parent / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "list_id": snapshot.list_id,
        "member_ids": sorted(snapshot.member_ids),
        "pages": snapshot.pages,
        "reported_count": snapshot.reported_count,
        "scanned_at": snapshot.scanned_at,
        "complete": snapshot.complete,
    }
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _next_scheduled_fetch_at(daily_run_time: str) -> str | None:
    try:
        hour_raw, minute_raw = daily_run_time.split(":", 1)
        hour = int(hour_raw)
        minute = int(minute_raw)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
    except ValueError:
        return None

    now = datetime.now().astimezone()
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.isoformat()


class FetchLatestRequest(BaseModel):
    username: str
    limit: int | None = None
    include_videos: bool = False


class ArtistAddRequest(BaseModel):
    username: str


class ArtistDeleteRequest(BaseModel):
    confirm_username: str
    delete_local: bool = True
    delete_oss: bool = True


class CandidateImportRequest(BaseModel):
    source_username: str
    limit: int = -1


class CandidateDecisionRequest(BaseModel):
    user_ids: list[str] = Field(default_factory=list)
    list_id: str | None = None


class FetchWatchlistRequest(BaseModel):
    limit: int | None = None
    max_artists: int | None = None
    include_videos: bool = False
    delay_min: float = Field(default=0.0, ge=0)
    delay_max: float = Field(default=0.0, ge=0)


class RealtimeListRequest(BaseModel):
    list_id: str | None = None
    lookback_minutes: int = Field(default=20, ge=1)
    max_pages: int = Field(default=0, ge=0, le=20)
    include_videos: bool = False


class RealtimeListRangeRequest(BaseModel):
    list_id: str | None = None
    start_at: datetime
    end_at: datetime
    include_videos: bool = False


class RealtimeFollowingRequest(BaseModel):
    lookback_minutes: int = Field(default=20, ge=1)
    max_pages: int = Field(default=0, ge=0, le=20)
    include_videos: bool = False


class ArtistRealtimeSourceRequest(BaseModel):
    source: str


class InitFullRequest(BaseModel):
    username: str
    max_pages: int = 99
    max_tweets: int = 0
    include_videos: bool = False
    delay_min: float = Field(default=0.0, ge=0)
    delay_max: float = Field(default=0.0, ge=0)
    restart: bool = False


class InitFullBulkRequest(BaseModel):
    usernames: list[str] = Field(default_factory=list)
    page_step: int = Field(default=99, ge=1)
    max_tweets: int = 0
    include_videos: bool = False
    delay_min: float = Field(default=0.0, ge=0)
    delay_max: float = Field(default=0.0, ge=0)
    restart: bool = False


class RetryFailedRequest(BaseModel):
    username: str | None = None
    limit: int = Field(default=0, ge=0)
    error_type: str | None = None
    include_hard_failures: bool = False


class AccountCookieRequest(BaseModel):
    username: str
    auth_token: str | None = None
    ct0: str | None = None
    cookie_json: str | None = None
    proxy: str | None = None
    note: str | None = None
    enabled: bool = True


class AccountImportRequest(BaseModel):
    path: str


class OssUploadLocalRequest(BaseModel):
    username: str | None = None
    limit: int = Field(default=1000, ge=0)
    concurrency: int | None = Field(default=None, ge=1, le=64)
    dry_run: bool = True
    delete_local_after_upload: bool = False
    keep_thumbnail_only: bool = False
    reupload_uploaded: bool = False


def create_app(
    config: AppConfig | None = None,
    list_membership: RealtimeListMembership | None = None,
) -> FastAPI:
    config = config or AppConfig.from_env()
    list_membership = list_membership or RealtimeListMembership(config)
    configured_ids = config.configured_list_ids
    default_id = config.default_list_id

    def selected_list(value: str | None) -> int | None:
        if value is None:
            return default_id
        for list_id in configured_ids:
            if str(list_id) == value:
                return list_id
        raise HTTPException(422, "List ID is not configured")

    def membership_for(list_id: int | None):
        if list_id is None or list_id == default_id:
            return list_membership
        return RealtimeListMembership(config, list_id=list_id)

    def polling_ids(value: str | None) -> tuple[int, ...]:
        if value is not None:
            list_id = selected_list(value)
            assert list_id is not None
            return (list_id,)
        if not configured_ids:
            raise HTTPException(400, "List ID is required")
        return configured_ids

    def list_options() -> dict[str, Any]:
        return {
            "list_ids": list(map(str, configured_ids)),
            "default_list_id": str(default_id) if default_id is not None else None,
        }
    task_db = _db(config)
    task_db.mark_background_tasks_interrupted()
    task_db.prune_background_tasks()
    progress = ProgressManager()
    progress.restore_many(task_db.list_background_task_snapshots(limit=100))
    jobs = BackgroundJobManager(task_db, progress)
    thumbnails = ThumbnailCache(config.app_db.parent / "gallery-thumbnails")
    thumbnail_workers = CapacityLimiter(2)

    @lru_cache(maxsize=1)
    def thumbnail_s3():
        return create_s3_client(
            config.oss, client_config=Config(connect_timeout=4, read_timeout=10, retries={"total_max_attempts": 1})
        )

    app = FastAPI(title="x-art-archiver API", version=__version__)
    install_web_auth(app, config)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(config.api_cors_origins),
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=True,
    )

    @app.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        summary = _db(config).dashboard_summary()
        summary["next_scheduled_fetch_at"] = _next_scheduled_fetch_at(config.daily_run_time)
        summary["daily_run_time"] = config.daily_run_time
        summary["storage_mode"] = config.storage_mode
        summary["oss_configured"] = config.oss.configured
        return summary

    @app.get("/api/setup/status")
    def setup_status() -> dict[str, Any]:
        db = _db(config)
        dashboard_data = db.dashboard_summary()
        account_configured = dashboard_data["accounts"]["enabled"] > 0
        artist_configured = dashboard_data["artists"]["enabled"] > 0
        return {
            "version": __version__,
            "ready_for_incremental": bool(account_configured and artist_configured),
            "checklist": {
                "account_configured": account_configured,
                "artist_configured": artist_configured,
                "daily_run_time_configured": _next_scheduled_fetch_at(config.daily_run_time) is not None,
                "local_storage_ready": Path(config.download_dir).exists() or Path(config.download_dir).parent.exists(),
                "oss_optional": True,
            },
            "counts": {
                "accounts_enabled": dashboard_data["accounts"]["enabled"],
                "artists_enabled": dashboard_data["artists"]["enabled"],
                "media_done": dashboard_data["media"]["done"],
            },
            "next_scheduled_fetch_at": _next_scheduled_fetch_at(config.daily_run_time),
        }

    @app.get("/api/artists")
    def artists(
        search: str = "",
        init_status: str = "",
        sort_by: str = "username",
        sort_dir: str = "asc",
        page: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        if page < 1:
            raise HTTPException(status_code=400, detail="page must be at least 1")
        if not 1 <= page_size <= 500:
            raise HTTPException(status_code=400, detail="page_size must be between 1 and 500")
        try:
            rows, total = _db(config).list_artist_page(
                search=search,
                init_status=init_status,
                sort_by=sort_by,
                sort_dir=sort_dir,
                limit=page_size,
                offset=(page - 1) * page_size,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "items": [_row_to_dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": math.ceil(total / page_size) if total else 0,
        }

    @app.post("/api/artists")
    async def artist_add(request: ArtistAddRequest) -> dict[str, Any]:
        db = _db(config)
        user = await _client(config).resolve_user(request.username)
        existing = db.get_artist_by_user_id(user.id_str)
        if existing is not None:
            canonical = existing["username"]
            current = existing["current_username"] or canonical
            detail = f"画师已存在：@{canonical}"
            if current != canonical:
                detail += f"（现用名 @{current}）"
            raise HTTPException(status_code=409, detail=detail)
        db.upsert_artist(user.username, user.id_str, user.displayname)
        results = await list_membership.add_members({user.id_str: user.username})
        membership = results[user.id_str]
        db.set_artist_realtime_membership(
            user.username,
            in_list=membership.success,
            error=membership.error,
        )
        if membership.success and default_id is not None:
            db.record_artist_list_members(str(default_id), [user.id_str])
        row = db.get_artist(user.username)
        return _row_to_dict(row)

    @app.get("/api/candidates")
    def candidates(status: str = "new") -> dict[str, Any]:
        db = _db(config)
        return {
            "items": [_row_to_dict(row) for row in db.list_follow_candidates(status)],
            "counts": db.count_follow_candidates(),
        }

    @app.post("/api/candidates/import", status_code=202)
    async def candidates_import(request: CandidateImportRequest) -> dict[str, Any]:
        async def run(task: ProgressTracker) -> JobOutcome:
            result = await import_following(
                db=_db(config),
                client=_client(config),
                source_username=request.source_username,
                limit=request.limit,
            )
            return JobOutcome(result, message=f"候选导入完成：新增 {result['imported']}，更新 {result['refreshed']}")

        return jobs.submit(
            operation="candidates_import",
            label="导入关注候选",
            message="等待导入关注列表",
            dedupe_key=_job_key(
                "candidates_import",
                {"source": request.source_username.lstrip("@").lower(), "limit": request.limit},
            ),
            job=run,
        )

    @app.get("/api/realtime/lists")
    def realtime_lists() -> dict[str, Any]:
        return list_options()

    @app.post("/api/candidates/adopt", status_code=202, include_in_schema=False)
    @app.post("/api/candidates/submit-list", status_code=202)
    async def candidates_submit_list(request: CandidateDecisionRequest) -> dict[str, Any]:
        list_id = selected_list(request.list_id)
        user_ids = [str(value) for value in request.user_ids]

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            candidates_to_add: dict[str, str] = {}
            for user_id in user_ids:
                candidate = db.get_follow_candidate(user_id)
                if candidate is not None and candidate["status"] != "adopted":
                    candidates_to_add[str(candidate["user_id"])] = candidate["username"]
            task.set_progress(total=len(candidates_to_add), message="正在提交加入 X List 请求")
            results = await membership_for(list_id).submit_members(candidates_to_add)
            request_ok = 0
            warnings: dict[str, str] = {}
            for index, (user_id, username) in enumerate(candidates_to_add.items(), start=1):
                result = results.get(user_id)
                if result is None:
                    warning = "加入 X List 请求未返回结果"
                    db.set_candidate_list_error(user_id, warning)
                    warnings[username] = warning
                elif result.success:
                    request_ok += 1
                    db.set_candidate_list_error(user_id, None)
                else:
                    warning = result.error or "加入 X List 请求结果不确定"
                    if "OverCapacity" in warning:
                        warning += "（如该 List 已达 5000 人，请选择其他 List 后提交）"
                    db.set_candidate_list_error(user_id, warning)
                    warnings[username] = warning
                task.set_progress(completed=index, done=index)

            payload = {
                "submitted": len(candidates_to_add),
                "request_ok": request_ok,
                "pending_confirmation": len(candidates_to_add),
                "warnings": warnings,
            }
            if list_id is not None:
                payload["list_id"] = str(list_id)
            return JobOutcome(
                payload,
                message=(
                    f"List 请求已提交 {len(candidates_to_add)} 个，"
                    f"等待人工确认 {len(candidates_to_add)} 个，请求提示 {len(warnings)} 个"
                ),
            )

        return jobs.submit(
            operation="candidates_submit_list",
            label="提交候选加入 List",
            message=f"等待提交 {len(user_ids)} 个候选",
            dedupe_key=_job_key("candidates_submit_list", [list_id, sorted(user_ids)]),
            job=run,
        )

    @app.post("/api/candidates/confirm-list", status_code=202)
    def candidates_confirm_list(request: CandidateDecisionRequest) -> dict[str, Any]:
        list_id = selected_list(request.list_id)
        user_ids = [str(value) for value in request.user_ids]

        def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            candidates: dict[str, str] = {}
            for user_id in user_ids:
                candidate = db.get_follow_candidate(user_id)
                if candidate is not None and candidate["status"] != "adopted":
                    candidates[str(candidate["user_id"])] = candidate["username"]
            task.set_progress(total=len(candidates), message="正在记录人工确认结果")
            adopted = adopt_candidates(db, list(candidates))
            for index, username in enumerate(candidates.values(), start=1):
                db.set_artist_realtime_membership(username, in_list=True)
                task.set_progress(completed=index, done=index)
            if list_id is not None:
                db.record_artist_list_members(str(list_id), candidates)
            return JobOutcome(
                {"confirmed": adopted, "adopted": adopted},
                message=f"已人工确认并采纳 {adopted} 个画师",
            )

        return jobs.submit(
            operation="candidates_confirm_list",
            label="确认候选已在 List",
            message=f"等待确认 {len(user_ids)} 个候选",
            dedupe_key=_job_key("candidates_confirm_list", [list_id, sorted(user_ids)]),
            job=run,
        )

    def submit_list_reconciliation(*, full: bool) -> dict[str, Any]:
        ids = (default_id, *(lid for lid in configured_ids if lid != default_id))
        operation = "candidates_reconcile_list" if full else "candidates_reconcile_current"
        label = "候选与 List 完整对账" if full else "当前候选对账"

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            pending = {str(row["user_id"]): row["username"] for row in db.list_follow_candidates("new")}
            outstanding = set(pending)
            task.set_phase("discovering", message=f"正在对账 {len(pending)} 个候选")
            snapshots: list[ListMemberSnapshot] = []
            failures: dict[str, str] = {}
            for list_id in ids:
                if not full and not outstanding:
                    break

                def update_progress(pages: int, members: int, expected: int) -> None:
                    task.set_progress(total=expected, completed=members, done=members,
                                      message=f"List {list_id}：第 {pages} 页，已读 {members}/{expected}")

                try:
                    membership = membership_for(list_id)
                    snapshot = await (
                        membership.list_member_snapshot(update_progress) if full
                        else membership.list_member_snapshot(update_progress, stop_when_found=outstanding)
                    )
                    if full and not snapshot.complete:
                        raise RuntimeError("List snapshot is incomplete")
                except Exception as exc:
                    if len(ids) == 1:
                        raise
                    failures[str(list_id)] = f"{type(exc).__name__}: {exc}"
                    continue
                snapshots.append(snapshot)
                outstanding.difference_update(snapshot.member_ids)

            if failures and not snapshots:
                raise RuntimeError("；".join(f"{lid}: {error}" for lid, error in failures.items()))
            matched = set(pending) - outstanding
            task.set_phase("running", message=f"正在自动采纳 {len(matched)} 个已确认候选")
            adopted = adopt_candidates(db, sorted(matched))
            for uid in matched:
                db.set_artist_enabled(pending[uid], True)
                db.set_artist_realtime_membership(pending[uid], in_list=True)
            for snapshot in snapshots:
                if full:
                    _save_candidate_list_snapshot(config, snapshot)
                db.record_artist_list_members(
                    snapshot.list_id, snapshot.member_ids, complete=snapshot.complete
                )
            seen = set().union(*(snapshot.member_ids for snapshot in snapshots))
            full_scan = len(snapshots) == len(ids) and all(snapshot.complete for snapshot in snapshots)
            counts = {
                snapshot.list_id: {
                    "scanned": len(snapshot.member_ids), "reported_count": snapshot.reported_count,
                    "pages": snapshot.pages, "complete": snapshot.complete, "error": None,
                }
                for snapshot in snapshots
            }
            counts.update({lid: {"error": error} for lid, error in failures.items()})
            payload = {
                "list_id": ",".join(snapshot.list_id for snapshot in snapshots),
                "list_count": len(seen),
                "targets": len(pending),
                "candidates_checked": len(pending),
                "matched": len(matched),
                "adopted": adopted,
                "remaining": len(outstanding),
                "pages": sum(snapshot.pages for snapshot in snapshots),
                "members_scanned": len(seen),
                "reported_count": sum(snapshot.reported_count for snapshot in snapshots),
                "full_scan": full_scan,
                "lists": counts,
                "scanned_at": snapshots[-1].scanned_at if snapshots else None,
            }
            return JobOutcome(
                payload, status="partial" if failures else "success",
                message=f"{label}完成：自动采纳 {adopted} 个，仍待定 {len(outstanding)} 个"
                        + (f"；{len(failures)} 个 List 未核验" if failures else ""),
            )

        return jobs.submit(
            operation=operation, label=label, message=f"等待{label}",
            dedupe_key=_job_key(operation, ids), job=run,
        )

    @app.post("/api/candidates/reconcile-list", status_code=202)
    def candidates_reconcile_list() -> dict[str, Any]:
        return submit_list_reconciliation(full=True)

    @app.post("/api/candidates/reconcile-current", status_code=202)
    def candidates_reconcile_current() -> dict[str, Any]:
        return submit_list_reconciliation(full=False)

    @app.post("/api/candidates/adopt-individual", status_code=202)
    def candidates_adopt_individual(request: CandidateDecisionRequest) -> dict[str, Any]:
        user_ids = [str(value) for value in request.user_ids]

        def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            candidates: dict[str, str] = {}
            for user_id in user_ids:
                candidate = db.get_follow_candidate(user_id)
                if candidate is not None and candidate["status"] != "adopted":
                    candidates[str(candidate["user_id"])] = candidate["username"]
            task.set_progress(total=len(candidates), message="正在按个人抓取模式采纳候选")
            adopted = adopt_candidates(db, list(candidates))
            for index, username in enumerate(candidates.values(), start=1):
                db.set_artist_realtime_source(username, "individual")
                task.set_progress(completed=index, done=index)
            return JobOutcome(
                {"adopted": adopted, "individual": adopted},
                message=f"已按个人模式采纳 {adopted} 个画师",
            )

        return jobs.submit(
            operation="candidates_adopt_individual",
            label="个人模式采纳候选",
            message=f"等待采纳 {len(user_ids)} 个候选",
            dedupe_key=_job_key("candidates_adopt_individual", sorted(user_ids)),
            job=run,
        )

    @app.post("/api/candidates/ignore", status_code=202)
    def candidates_ignore(request: CandidateDecisionRequest) -> dict[str, Any]:
        user_ids = [str(value) for value in request.user_ids]

        def run(task: ProgressTracker) -> JobOutcome:
            task.set_progress(total=len(user_ids), message="正在忽略候选")
            ignored = ignore_candidates(_db(config), user_ids)
            task.set_progress(completed=len(user_ids), done=ignored, skipped=len(user_ids) - ignored)
            return JobOutcome({"ignored": ignored}, message=f"已忽略 {ignored} 个候选")

        return jobs.submit(
            operation="candidates_ignore",
            label="忽略候选",
            message=f"等待忽略 {len(user_ids)} 个候选",
            dedupe_key=_job_key("candidates_ignore", sorted(user_ids)),
            job=run,
        )

    @app.post("/api/candidates/restore", status_code=202)
    def candidates_restore(request: CandidateDecisionRequest) -> dict[str, Any]:
        user_ids = [str(value) for value in request.user_ids]

        def run(task: ProgressTracker) -> JobOutcome:
            task.set_progress(total=len(user_ids), message="正在恢复候选")
            restored = restore_candidates(_db(config), user_ids)
            task.set_progress(completed=len(user_ids), done=restored, skipped=len(user_ids) - restored)
            return JobOutcome({"restored": restored}, message=f"已恢复 {restored} 个候选")

        return jobs.submit(
            operation="candidates_restore",
            label="恢复候选",
            message=f"等待恢复 {len(user_ids)} 个候选",
            dedupe_key=_job_key("candidates_restore", sorted(user_ids)),
            job=run,
        )

    @app.get("/api/artists/{username}")
    def artist(username: str) -> dict[str, Any]:
        row = _db(config).get_artist(username)
        if row is None:
            raise HTTPException(status_code=404, detail="artist not found")
        return _row_to_dict(row)

    @app.delete("/api/artists/{username}", status_code=202)
    async def artist_delete(username: str, request: ArtistDeleteRequest) -> dict[str, Any]:
        normalized = username.lstrip("@")
        if request.confirm_username.lstrip("@") != normalized:
            raise HTTPException(status_code=400, detail="confirm_username must match artist username")
        artist_row = _db(config).get_artist(normalized)
        if artist_row is None:
            raise HTTPException(status_code=404, detail="artist not found")
        user_id = str(artist_row["user_id"])

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            removal_ids = tuple(lid for lid in db.artist_list_ids(user_id) if lid in set(map(str, configured_ids)))
            if not removal_ids and len(configured_ids) == 1:
                removal_ids = (str(configured_ids[0]),)
            result = delete_artist_archive(
                db=db,
                username=normalized,
                download_dir=config.download_dir,
                oss=config.oss,
                delete_local=request.delete_local,
                delete_oss=request.delete_oss,
            )
            payload = result.__dict__
            outcomes = []
            for lid in removal_ids:
                task.set_phase("removing_list_member", message=f"正在从 X List {lid} 移除画师")
                error = None
                try:
                    service = membership_for(int(lid))
                    result_by_user = await (
                        service.remove_members({user_id: normalized}, verify=False) if len(configured_ids) > 1
                        else service.remove_members({user_id: normalized})
                    )
                    removal = result_by_user.get(user_id)
                    if removal is None:
                        raise RuntimeError("ListRemoveMember did not return this member")
                    if not removal.success:
                        error = removal.error or "Unable to remove List member"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                if error is None:
                    db.clear_pending_list_operation(operation="remove", list_id=lid, user_id=user_id)
                else:
                    db.record_pending_list_operation(
                        operation="remove", list_id=lid, user_id=user_id, username=normalized, error=error,
                    )
                outcomes.append({"list_id": lid, "success": error is None, "error": error})

            errors = [f"{item['list_id']}: {item['error']}" for item in outcomes if item["error"]]
            unknown = bool(configured_ids) and artist_row["realtime_source"] == "list" and not removal_ids
            list_removal: dict[str, Any] = {
                "attempted": bool(outcomes),
                "success": not errors and not unknown,
                "pending_retry": bool(errors),
                "list_id": removal_ids[0] if len(removal_ids) == 1 else None,
                "user_id": user_id,
                "error": (outcomes[0]["error"] if len(configured_ids) == 1 and outcomes else
                          "；".join(errors) or ("未记录画师的 List 归属，未向 X 发起移除" if unknown else None)),
            }
            if len(configured_ids) > 1:
                list_removal["lists"] = outcomes
            payload["list_removal"] = list_removal
            has_errors = bool(result.errors) or not list_removal["success"]
            return JobOutcome(
                payload,
                status="partial" if has_errors else "success",
                message=f"已删除 @{normalized}" if not has_errors else f"@{normalized} 删除完成，但存在待处理错误",
            )

        return jobs.submit(
            operation="artist_delete",
            label=f"删除画师 @{normalized}",
            message="等待删除画师数据",
            dedupe_key=_job_key("artist_delete", {"user_id": user_id, **request.model_dump()}),
            job=run,
        )

    @app.get("/api/artists/{username}/usernames")
    def artist_usernames(username: str) -> list[dict[str, Any]]:
        db = _db(config)
        row = db.get_artist(username)
        if row is None:
            raise HTTPException(status_code=404, detail="artist not found")
        return [_row_to_dict(r) for r in db.list_artist_username_history(row["user_id"])]

    @app.get("/api/artists/{username}/health")
    def artist_health(username: str) -> dict[str, Any]:
        row = _db(config).get_artist(username)
        if row is None:
            raise HTTPException(status_code=404, detail="artist not found")
        return {
            "username": row["username"],
            "current_username": row["current_username"],
            "health_state": row["health_state"],
            "health_reason": row["health_reason"],
            "realtime_source": row["realtime_source"],
            "realtime_list_error": row["realtime_list_error"],
            "realtime_list_checked_at": row["realtime_list_checked_at"],
            "consecutive_failures": row["consecutive_failures"],
            "latest_known_tweet_at": row["latest_known_tweet_at"],
            "latest_successful_fetch_at": row["latest_successful_fetch_at"],
            "last_health_checked_at": row["last_health_checked_at"],
        }

    @app.post("/api/artists/{username}/enable")
    def artist_enable(username: str) -> dict[str, Any]:
        db = _db(config)
        if not db.set_artist_enabled(username, True):
            raise HTTPException(status_code=404, detail="artist not found")
        return _row_to_dict(db.get_artist(username))

    @app.post("/api/artists/{username}/disable")
    def artist_disable(username: str) -> dict[str, Any]:
        db = _db(config)
        if not db.set_artist_enabled(username, False):
            raise HTTPException(status_code=404, detail="artist not found")
        return _row_to_dict(db.get_artist(username))

    @app.post("/api/artists/{username}/realtime-source")
    def artist_realtime_source(username: str, request: ArtistRealtimeSourceRequest) -> dict[str, Any]:
        db = _db(config)
        try:
            updated = db.set_artist_realtime_source(username, request.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="artist not found")
        return _row_to_dict(db.get_artist(username))

    @app.post("/api/artists/{username}/fetch-latest", status_code=202)
    async def artist_fetch_latest(username: str, request: FetchLatestRequest | None = None) -> dict[str, Any]:
        payload = request or FetchLatestRequest(username=username)
        normalized = username.lstrip("@")

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await fetch_latest(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                username=normalized,
                limit=payload.limit or config.fetch_limit,
                include_videos=payload.include_videos,
            )
            return JobOutcome(result.__dict__, message=f"完成：下载 {result.media_done}，失败 {result.media_failed}")

        return jobs.submit(
            operation="fetch_latest",
            label=f"抓取 @{normalized} 最新媒体",
            message="等待发现最新媒体",
            dedupe_key=_job_key("fetch_latest", {"username": normalized.lower(), **payload.model_dump()}),
            job=run,
        )

    @app.post("/api/artists/{username}/init-full", status_code=202)
    async def artist_init_full(username: str, request: InitFullRequest | None = None) -> dict[str, Any]:
        payload = request or InitFullRequest(username=username)
        normalized = username.lstrip("@")

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await init_full(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                username=normalized,
                max_pages=payload.max_pages,
                max_tweets=payload.max_tweets,
                include_videos=payload.include_videos,
                delay_min=payload.delay_min,
                delay_max=payload.delay_max,
                restart=payload.restart,
            )
            return JobOutcome(
                result.__dict__,
                status=result.status,
                message=f"扫描{result.status}：页数 {result.pages_scanned}，媒体 {result.media_found}",
            )

        return jobs.submit(
            operation="init_full",
            label=f"历史全量扫描 @{normalized}",
            message="等待沿媒体时间线向更早历史扫描",
            dedupe_key=_job_key("init_full", {"username": normalized.lower(), **payload.model_dump()}),
            job=run,
        )

    @app.get("/api/runs")
    def runs(limit: int = 20) -> list[dict[str, Any]]:
        return [_row_to_dict(row) for row in _db(config).list_runs(limit=limit)]

    @app.get("/api/runs/{run_id}")
    def run(run_id: str) -> dict[str, Any]:
        row = _db(config).get_run(run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="run not found")
        return _row_to_dict(row)

    @app.get("/api/media/failed")
    def failed_media(limit: int = 50) -> list[dict[str, Any]]:
        return [_row_to_dict(row) for row in _db(config).list_failed_media_rows(limit=limit)]

    @app.get("/api/media/missing")
    def missing_media(limit: int = 50) -> list[dict[str, Any]]:
        return [_row_to_dict(row) for row in _db(config).list_missing_media_rows(limit=limit)]

    def gallery_media_item(db: ArchiveDb, row, storage: str | None, *, cleanup: bool = False):
        item = _row_to_dict(row)
        has_local_file = bool(item.get("local_path") and Path(item["local_path"]).is_file())
        if item.get("local_path") and not has_local_file:
            if cleanup:
                db.clear_media_local_path(item["tweet_id"], int(item["media_index"]))
            item["local_path"] = None
        if storage == "local" and not has_local_file:
            return None
        item["preview_url"] = (
            f"/api/media/file/{item['tweet_id']}/{item['media_index']}"
            if item.get("status") == "done" and has_local_file else None
        )
        item["oss_url"] = None
        item["oss_preview_url"] = None
        if item.get("object_key") and config.oss_endpoint_url and item.get("bucket"):
            endpoint = config.oss_endpoint_url.rstrip("/")
            item["oss_url"] = f"{endpoint}/{item['bucket']}/{item['object_key']}"
            item["oss_preview_url"] = f"/api/media/oss/{item['tweet_id']}/{item['media_index']}"
        return item

    @app.get("/api/media/tweets")
    def media_tweets(
        username: str | None = None,
        storage: str = "stored",
        media_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = Query(60, ge=1, le=120),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        if storage not in ("local", "oss", "stored"):
            raise HTTPException(422, "Unknown gallery storage filter")
        db = _db(config)
        rows = db.list_media_rows(
            username=username, status="done", storage=storage, media_type=media_type,
            date_from=date_from, date_to=date_to, limit=limit + 1, offset=offset, group_by_tweet=True,
        )
        groups: dict[str, list[dict[str, Any]]] = {}
        has_more = False
        for row in rows:
            tweet_id = row["tweet_id"]
            if tweet_id not in groups and len(groups) == limit:
                has_more = True
                break
            items = groups.setdefault(tweet_id, [])
            item = gallery_media_item(db, row, storage)
            if item and (item["preview_url"] or item["oss_preview_url"]):
                if item["media_type"] == "photo":
                    item["thumbnail_url"] = f"/api/media/thumbnail/{tweet_id}/{item['media_index']}"
                items.append(item)
        return {
            "groups": [{"tweet_id": tweet_id, "items": items} for tweet_id, items in groups.items() if items],
            "has_more": has_more,
        }

    @app.get("/api/media")
    def media(
        username: str | None = None,
        status: str | None = None,
        storage: str | None = None,
        media_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 60,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        db = _db(config)
        if storage == "local":
            cleanup_limit = max(limit + offset + 200, 500) if limit > 0 else 0
            cleanup_rows = db.list_media_rows(
                username=username,
                status=status or "done",
                storage="local",
                media_type=media_type,
                date_from=date_from,
                date_to=date_to,
                limit=cleanup_limit,
                offset=0,
            )
            for cleanup_row in cleanup_rows:
                cleanup_item = _row_to_dict(cleanup_row)
                if cleanup_item.get("local_path") and not Path(cleanup_item["local_path"]).is_file():
                    db.clear_media_local_path(cleanup_item["tweet_id"], int(cleanup_item["media_index"]))

        rows = db.list_media_rows(
            username=username,
            status=status or "done",
            storage=storage,
            media_type=media_type,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
        )
        return [item for row in rows if (item := gallery_media_item(db, row, storage, cleanup=True)) is not None]

    @app.get("/api/media/file/{tweet_id}/{media_index}")
    def media_file(tweet_id: str, media_index: int):
        row = _db(config).get_media_item(tweet_id, media_index)
        if row is None or not row["local_path"]:
            raise HTTPException(status_code=404, detail="media file not found")
        path = Path(row["local_path"])
        if not path.exists() or not path.is_file():
            raise HTTPException(status_code=404, detail="media file not found")
        return FileResponse(path)

    def thumbnail_response(tweet_id: str, media_index: int, if_none_match: str):
        row = task_db.get_media_item(tweet_id, media_index)
        if row is None or row["status"] != "done" or row["media_type"] != "photo":
            raise HTTPException(404, "Image preview not found")
        path = Path(row["local_path"]) if row["local_path"] else None
        try:
            stat = path.stat() if path and path.is_file() else None
        except OSError:
            stat = None
        if stat:
            version = ("local", str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        elif row["bucket"] and row["object_key"] and config.oss.configured:
            version = ("oss", config.oss.endpoint_url, row["bucket"], row["object_key"], row["etag"], row["uploaded_at"])
        else:
            raise HTTPException(404, "Image preview not found")
        key = thumbnail_key(tweet_id, media_index, row["sha256"], *version)
        etag = f'"{key}"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Cookie"}
        validators = {value.strip().removeprefix("W/") for value in if_none_match.split(",")}
        if etag in validators or "*" in validators:
            return Response(status_code=304, headers=headers)

        def render() -> bytes:
            if stat:
                assert path is not None
                if stat.st_size > MAX_SOURCE_BYTES:
                    raise ValueError("image exceeds preview byte limit")
                return make_thumbnail(path)
            try:
                obj = thumbnail_s3().get_object(Bucket=row["bucket"], Key=row["object_key"])
                with closing(obj["Body"]) as body:
                    if (obj.get("ContentLength") or 0) > MAX_SOURCE_BYTES:
                        raise ValueError("image exceeds preview byte limit")
                    data = body.read(MAX_SOURCE_BYTES + 1)
            except ValueError:
                raise
            except Exception as exc:
                LOGGER.warning("Thumbnail source unavailable: %s", type(exc).__name__)
                raise HTTPException(502, "Image preview source unavailable") from exc
            if len(data) > MAX_SOURCE_BYTES:
                raise ValueError("image exceeds preview byte limit")
            return make_thumbnail(BytesIO(data))

        try:
            data = thumbnails.get(key, render)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, "Thumbnail unavailable") from exc
        return Response(data, media_type="image/webp", headers=headers)

    @app.get("/api/media/thumbnail/{tweet_id}/{media_index}")
    async def media_thumbnail(tweet_id: str, media_index: int, request: Request):
        return await to_thread.run_sync(
            thumbnail_response, tweet_id, media_index, request.headers.get("if-none-match", ""),
            limiter=thumbnail_workers,
        )

    @app.get("/api/media/oss/{tweet_id}/{media_index}")
    def media_oss_file(tweet_id: str, media_index: int):
        row = _db(config).get_media_item(tweet_id, media_index)
        if row is None or not row["object_key"] or not row["bucket"]:
            raise HTTPException(status_code=404, detail="oss media object not found")
        if not config.oss.configured:
            raise HTTPException(status_code=400, detail="OSS is not fully configured")
        try:
            client = create_s3_client(config.oss)
            obj = client.get_object(Bucket=row["bucket"], Key=row["object_key"])
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"failed to load OSS object: {exc}") from exc
        content_type = obj.get("ContentType") or row["content_type"] or "application/octet-stream"
        return StreamingResponse(obj["Body"].iter_chunks(), media_type=content_type)

    @app.get("/api/accounts/status")
    def accounts_status() -> dict[str, Any]:
        db = _db(config)
        return {
            "accounts_db_exists": Path(config.twscrape_db).exists(),
            "managed_accounts": [_row_to_dict(row) for row in db.list_accounts()],
            "cooldowns": [_row_to_dict(row) for row in db.list_account_cooldowns()],
            "rate_limits": list_rate_limits(db, config.twscrape_db),
        }

    @app.get("/api/accounts")
    def accounts() -> list[dict[str, Any]]:
        return [_row_to_dict(row) for row in _db(config).list_accounts()]

    @app.post("/api/accounts/cookie")
    def account_cookie(request: AccountCookieRequest) -> dict[str, Any]:
        try:
            return add_cookie_account(
                _db(config),
                username=request.username,
                auth_token=request.auth_token,
                ct0=request.ct0,
                cookie_json=request.cookie_json,
                proxy=request.proxy,
                note=request.note,
                enabled=request.enabled,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/accounts/import")
    def account_import(request: AccountImportRequest) -> dict[str, Any]:
        try:
            result = import_accounts_file(_db(config), Path(request.path))
            return result.__dict__
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/accounts/{username}/enable")
    def account_enable(username: str) -> dict[str, Any]:
        if not set_account_enabled(_db(config), username, True):
            raise HTTPException(status_code=404, detail="account not found")
        return _row_to_dict(_db(config).get_account(username))

    @app.post("/api/accounts/{username}/disable")
    def account_disable(username: str) -> dict[str, Any]:
        if not set_account_enabled(_db(config), username, False):
            raise HTTPException(status_code=404, detail="account not found")
        return _row_to_dict(_db(config).get_account(username))

    @app.delete("/api/accounts/{username}")
    def account_delete(username: str) -> dict[str, Any]:
        if not delete_account(_db(config), username):
            raise HTTPException(status_code=404, detail="account not found")
        return {"deleted": True, "username": username.lstrip("@")}

    @app.post("/api/accounts/sync-twscrape", status_code=202)
    async def account_sync_twscrape() -> dict[str, Any]:
        async def run(task: ProgressTracker) -> JobOutcome:
            result = await sync_twscrape_accounts(_db(config), config.twscrape_db)
            return JobOutcome(result.__dict__, message="twscrape 账号同步完成")

        return jobs.submit(
            operation="accounts_sync",
            label="同步 twscrape 账号",
            message="等待同步账号池",
            dedupe_key="accounts_sync",
            job=run,
        )

    @app.get("/api/rate-limits")
    def rate_limits() -> dict[str, Any]:
        db = _db(config)
        return {
            "items": list_rate_limits(db, config.twscrape_db),
            "cooldowns": [_row_to_dict(row) for row in db.list_account_cooldowns()],
        }

    @app.get("/api/progress/current")
    def progress_current() -> dict[str, Any]:
        return progress.snapshot()

    @app.get("/api/progress")
    def progress_all() -> dict[str, Any]:
        return progress.snapshot_all()

    @app.get("/api/progress/{task_id}")
    def progress_task(task_id: str) -> dict[str, Any]:
        tracker = progress.get(task_id)
        if tracker is None:
            raise HTTPException(status_code=404, detail="task not found")
        return tracker.snapshot()

    @app.get("/api/settings")
    def settings() -> dict[str, Any]:
        return {
            "app_db": str(config.app_db),
            "download_dir": str(config.download_dir),
            "twscrape_db": str(config.twscrape_db),
            "fetch_limit": config.fetch_limit,
            "download_concurrency": config.download_concurrency,
            "oss_upload_concurrency": config.oss_upload_concurrency,
            "request_timeout_seconds": config.request_timeout_seconds,
            "api_host": "127.0.0.1",
            "api_port": 8010,
            "include_videos_default": False,
            "init_full_max_pages_default": 99,
            "daily_run_time": config.daily_run_time,
            "next_scheduled_fetch_at": _next_scheduled_fetch_at(config.daily_run_time),
            "realtime": {
                "list_id": str(configured_ids[0]) if configured_ids else None,
                **list_options(),
                "interval_minutes": config.realtime_interval_minutes,
                "lookback_minutes": config.realtime_lookback_minutes,
                "max_pages": config.realtime_max_pages,
                "individual_limit": config.realtime_individual_limit,
            },
            "bot_push": {
                "enabled": config.bot_push_enabled,
                "url": config.bot_push_url,
                "max_items": config.bot_push_max_items,
            },
            "artist_delay_min_default": 0,
            "artist_delay_max_default": 0,
            "page_delay_min_default": 0,
            "page_delay_max_default": 0,
            "storage_mode": config.storage_mode,
            "oss": {
                "configured": config.oss.configured,
                "endpoint_url": config.oss_endpoint_url,
                "bucket": config.oss_bucket,
                "region": config.oss_region,
                "prefix": config.oss_prefix,
                "has_access_key_id": bool(config.oss_access_key_id),
                "has_secret_access_key": bool(config.oss_secret_access_key),
            },
        }

    @app.get("/api/config/validate")
    def config_validate() -> dict[str, Any]:
        return validate_config(config).__dict__

    @app.post("/api/oss/upload-local", status_code=202)
    def oss_upload_local(request: OssUploadLocalRequest) -> dict[str, Any]:
        if not config.oss.configured:
            raise HTTPException(status_code=400, detail="OSS is not fully configured")

        def run(task: ProgressTracker) -> JobOutcome:
            result = upload_local_media(
                db=_db(config),
                oss=config.oss,
                dry_run=request.dry_run,
                username=request.username,
                limit=request.limit,
                concurrency=request.concurrency or config.oss_upload_concurrency,
                delete_local_after_upload=request.delete_local_after_upload,
                keep_thumbnail_only=request.keep_thumbnail_only,
                include_uploaded=request.reupload_uploaded,
                progress=task,
            )
            status = "success" if result.failed == 0 else "partial"
            return JobOutcome(
                result.__dict__,
                status=status,
                message=f"上传完成：成功 {result.uploaded}，跳过 {result.skipped}，失败 {result.failed}",
            )

        return jobs.submit(
            operation="oss_upload",
            label="OSS 上传",
            message="等待准备上传队列",
            dedupe_key=_job_key("oss_upload", request.model_dump()),
            job=run,
        )

    @app.post("/api/actions/fetch-latest", status_code=202)
    async def action_fetch_latest(request: FetchLatestRequest) -> dict[str, Any]:
        normalized = request.username.lstrip("@")

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await fetch_latest(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                username=normalized,
                limit=request.limit or config.fetch_limit,
                include_videos=request.include_videos,
            )
            return JobOutcome(result.__dict__, message=f"完成：下载 {result.media_done}，失败 {result.media_failed}")

        return jobs.submit(
            operation="fetch_latest",
            label=f"抓取 @{normalized} 最新媒体",
            message="等待发现最新媒体",
            dedupe_key=_job_key("fetch_latest", {"username": normalized.lower(), **request.model_dump()}),
            job=run,
        )

    @app.post("/api/actions/fetch-watchlist", status_code=202)
    async def action_fetch_watchlist(request: FetchWatchlistRequest) -> dict[str, Any]:
        if request.delay_max < request.delay_min:
            raise HTTPException(status_code=400, detail="delay_max must be >= delay_min")
        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await fetch_watchlist(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                limit=request.limit or config.fetch_limit,
                max_artists=request.max_artists,
                include_videos=request.include_videos,
                delay_min=request.delay_min,
                delay_max=request.delay_max,
                continue_on_error=True,
            )
            return JobOutcome(
                result.__dict__,
                message=f"完成：画师 {result.artists_processed}，下载 {result.media_done}，失败 {result.media_failed}",
            )

        return jobs.submit(
            operation="fetch_watchlist",
            label="抓取启用画师",
            message="等待按画师列表增量抓取",
            dedupe_key=_job_key("fetch_watchlist", request.model_dump()),
            job=run,
        )

    @app.post("/api/actions/realtime-list", status_code=202)
    async def action_realtime_list(request: RealtimeListRequest) -> dict[str, Any]:
        ids = polling_ids(request.list_id)
        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await fetch_realtime_list(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                list_ids=ids,
                list_timeout_seconds=config.realtime_pass_timeout_seconds if len(ids) > 1 else None,
                lookback_minutes=request.lookback_minutes,
                max_pages=request.max_pages,
                include_videos=request.include_videos,
                individual_limit=config.realtime_individual_limit,
                notifier=_bot_notifier(config),
                push_backlog_minutes=config.bot_push_backlog_minutes,
            )
            return JobOutcome(
                result.__dict__,
                status="partial" if result.media_failed or result.individual_failed or result.list_failed else "success",
                message=f"List 抓取完成：发现 {result.discovered}，新增 {result.new_or_retry}，下载 {result.media_done}，媒体失败 {result.media_failed}，个人抓取失败 {result.individual_failed}",
            )

        return jobs.submit(
            operation="realtime_list",
            label=f"实时 List 抓取（{len(ids)} 个）",
            message="等待扫描 List 最新时间线",
            dedupe_key=_job_key("realtime_list", [ids, request.model_dump()]),
            job=run,
        )

    @app.post("/api/actions/realtime-list-range", status_code=202)
    async def action_realtime_list_range(request: RealtimeListRangeRequest) -> dict[str, Any]:
        ids = polling_ids(request.list_id)
        if request.start_at.tzinfo is None or request.end_at.tzinfo is None:
            raise HTTPException(status_code=400, detail="start_at and end_at must include a timezone")

        start_at = request.start_at.astimezone(timezone.utc)
        end_at = request.end_at.astimezone(timezone.utc)
        if end_at <= start_at:
            raise HTTPException(status_code=400, detail="end_at must be later than start_at")
        duration_minutes = max(1, math.ceil((end_at - start_at).total_seconds() / 60))

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await fetch_realtime_list(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                list_ids=ids,
                lookback_minutes=duration_minutes,
                max_pages=0,
                include_videos=request.include_videos,
                individual_limit=config.realtime_individual_limit,
                notifier=_bot_notifier(config),
                push_backlog_minutes=config.bot_push_backlog_minutes,
                since_at=start_at,
                until_at=end_at,
            )
            return JobOutcome(
                result.__dict__,
                status="partial" if result.media_failed or result.individual_failed or result.list_failed else "success",
                message=f"区间补抓完成：发现 {result.discovered}，新增 {result.new_or_retry}，下载 {result.media_done}，推送 {result.bot_pushed}，失败 {result.media_failed + result.individual_failed}",
            )

        payload = {
            "list_ids": ids,
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "include_videos": request.include_videos,
        }
        return jobs.submit(
            operation="realtime_list_range",
            label=f"List 时间区间补抓 {start_at.isoformat()} - {end_at.isoformat()}",
            message="等待按时间区间扫描 List",
            dedupe_key=_job_key("realtime_list_range", payload),
            job=run,
        )

    @app.post("/api/actions/realtime-following", status_code=202)
    async def action_realtime_following(request: RealtimeFollowingRequest) -> dict[str, Any]:
        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await fetch_realtime_following(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                lookback_minutes=request.lookback_minutes,
                max_pages=request.max_pages,
                include_videos=request.include_videos,
                notifier=_bot_notifier(config),
                push_backlog_minutes=config.bot_push_backlog_minutes,
            )
            return JobOutcome(
                result.__dict__,
                status="success" if result.media_failed == 0 else "partial",
                message=f"关注抓取完成：发现 {result.discovered}，新增 {result.new_or_retry}，下载 {result.media_done}，失败 {result.media_failed}",
            )

        return jobs.submit(
            operation="realtime_following",
            label="实时关注抓取",
            message="等待扫描关注账号媒体搜索",
            dedupe_key=_job_key("realtime_following", request.model_dump()),
            job=run,
        )

    @app.post("/api/actions/init-full", status_code=202)
    async def action_init_full(request: InitFullRequest) -> dict[str, Any]:
        if request.delay_max < request.delay_min:
            raise HTTPException(status_code=400, detail="delay_max must be >= delay_min")
        normalized = request.username.lstrip("@")

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await init_full(
                db=db,
                client=_client(config),
                downloader=_downloader(config, db, task),
                username=normalized,
                max_pages=request.max_pages,
                max_tweets=request.max_tweets,
                include_videos=request.include_videos,
                delay_min=request.delay_min,
                delay_max=request.delay_max,
                restart=request.restart,
            )
            return JobOutcome(
                result.__dict__,
                status=result.status,
                message=f"扫描{result.status}：页数 {result.pages_scanned}，媒体 {result.media_found}",
            )

        return jobs.submit(
            operation="init_full",
            label=f"历史全量扫描 @{normalized}",
            message="等待沿媒体时间线向更早历史扫描",
            dedupe_key=_job_key("init_full", {"username": normalized.lower(), **request.model_dump()}),
            job=run,
        )

    @app.post("/api/actions/init-full-bulk", status_code=202)
    async def action_init_full_bulk(request: InitFullBulkRequest) -> dict[str, Any]:
        if request.delay_max < request.delay_min:
            raise HTTPException(status_code=400, detail="delay_max must be >= delay_min")
        usernames = []
        seen = set()
        for raw in request.usernames:
            username = raw.lstrip("@").strip()
            if username and username not in seen:
                usernames.append(username)
                seen.add(username)
        if not usernames:
            raise HTTPException(status_code=400, detail="no artists selected")

        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            client = _client(config)
            task.set_progress(total=len(usernames), completed=0, done=0, skipped=0, failed=0)
            results: list[dict[str, Any]] = []
            errors: dict[str, str] = {}
            media_done = 0
            media_skipped = 0
            media_failed = 0

            for index, username in enumerate(usernames, start=1):
                task.set_phase("scanning", message=f"正在扫描 @{username} ({index}/{len(usernames)})")
                try:
                    artist = db.get_artist(username)
                    current_pages = int(artist["init_pages_scanned"] or 0) if artist and not request.restart else 0
                    result = await init_full(
                        db=db,
                        client=client,
                        downloader=_downloader(config, db, None),
                        username=username,
                        max_pages=current_pages + request.page_step,
                        max_tweets=request.max_tweets,
                        include_videos=request.include_videos,
                        delay_min=request.delay_min,
                        delay_max=request.delay_max,
                        restart=request.restart,
                    )
                    results.append(result.__dict__)
                    media_done += result.media_done
                    media_skipped += result.media_skipped
                    media_failed += result.media_failed
                except Exception as exc:
                    errors[username] = _format_operation_error(client, exc)
                task.set_progress(
                    total=len(usernames),
                    completed=index,
                    done=len(results),
                    failed=len(errors),
                    message=f"已处理 {index}/{len(usernames)} 个画师",
                )

            status = "success" if not errors else "partial"
            payload = {
                "selected": len(usernames),
                "processed": len(results),
                "failed_artists": len(errors),
                "media_done": media_done,
                "media_skipped": media_skipped,
                "media_failed": media_failed,
                "results": results,
                "errors": errors,
            }
            return JobOutcome(
                payload,
                status=status,
                message=f"批量扫描{status}：画师 {len(results)}/{len(usernames)}，失败 {len(errors)}",
            )

        return jobs.submit(
            operation="init_full_bulk",
            label="批量历史全量扫描",
            message=f"等待扫描 {len(usernames)} 个画师",
            dedupe_key=_job_key("init_full_bulk", {"usernames": usernames, **request.model_dump(exclude={"usernames"})}),
            job=run,
        )

    @app.post("/api/actions/retry-failed", status_code=202)
    async def action_retry_failed(request: RetryFailedRequest) -> dict[str, Any]:
        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await retry_failed(
                db=db,
                downloader=_downloader(config, db, task),
                username=request.username,
                limit=request.limit,
                error_type=request.error_type,
                include_hard_failures=request.include_hard_failures,
                respect_retry_schedule=False,
            )
            return JobOutcome(
                result.__dict__,
                status="success" if result.media_failed == 0 else "partial",
                message=f"重试完成：选中 {result.selected}，成功 {result.media_done}，失败 {result.media_failed}",
            )

        return jobs.submit(
            operation="retry_failed",
            label="重试失败队列",
            message="等待选择可重试的失败媒体",
            dedupe_key=_job_key("retry_failed", request.model_dump()),
            job=run,
        )

    @app.post("/api/actions/retry-missing", status_code=202)
    async def action_retry_missing(request: RetryFailedRequest) -> dict[str, Any]:
        async def run(task: ProgressTracker) -> JobOutcome:
            db = _db(config)
            result = await retry_missing(
                db=db,
                downloader=_downloader(config, db, task),
                username=request.username,
                limit=request.limit,
            )
            return JobOutcome(
                result.__dict__,
                status="success" if result.media_failed == 0 else "partial",
                message=f"重试完成：选中 {result.selected}，成功 {result.media_done}，仍跳过 {result.media_skipped}，失败 {result.media_failed}",
            )

        return jobs.submit(
            operation="retry_missing",
            label="重试跳过媒体",
            message="等待选择缺失媒体",
            dedupe_key=_job_key("retry_missing", request.model_dump()),
            job=run,
        )

    return app
