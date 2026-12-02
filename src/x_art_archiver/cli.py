from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
from pathlib import Path

from . import __version__
from .accounts import (
    add_cookie_account,
    delete_account,
    export_accounts_redacted,
    import_accounts_file,
    set_account_enabled,
    sync_twscrape_accounts,
)
from .config import AppConfig
from .bot_notifier import BotNotifier
from .db import ArchiveDb
from .downloader import MediaDownloader
from .ops import backup_database, export_artists, import_artists, validate_config
from .services import (
    fetch_latest,
    fetch_realtime_following,
    fetch_realtime_list,
    fetch_watchlist,
    init_full,
    retry_failed,
    schedule_run_once,
)
from .storage import upload_local_media
from .twitter_client import TwitterMediaClient


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="x-art-archiver")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    subparsers = parser.add_subparsers(dest="command", required=True)

    auth = subparsers.add_parser("auth", help="Manage the single web administrator")
    auth.add_argument("auth_command", choices=["set-password", "revoke-sessions", "status"])

    fetch = subparsers.add_parser("fetch", help="Fetch latest media for one X/Twitter user")
    fetch.add_argument("username", help="Artist username, with or without @")
    fetch.add_argument("--limit", type=int, default=None, help="Maximum media timeline tweets to inspect")
    fetch.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    fetch.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    fetch.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    fetch.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    fetch.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    fetch.add_argument("--concurrency", type=int, default=None, help="Download concurrency")
    fetch.add_argument(
        "--no-stop-on-seen",
        action="store_true",
        help="Keep scanning older media even after an already-seen tweet is found",
    )

    artists = subparsers.add_parser("artists", help="Manage tracked artists")
    artist_subparsers = artists.add_subparsers(dest="artists_command", required=True)

    artist_add = artist_subparsers.add_parser("add", help="Add or update an artist")
    artist_add.add_argument("username", help="Artist username, with or without @")
    artist_add.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    artist_add.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    artist_add.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")

    artist_list = artist_subparsers.add_parser("list", help="List tracked artists")
    artist_list.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    artist_enable = artist_subparsers.add_parser("enable", help="Enable an artist")
    artist_enable.add_argument("username", help="Artist username, with or without @")
    artist_enable.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    artist_disable = artist_subparsers.add_parser("disable", help="Disable an artist")
    artist_disable.add_argument("username", help="Artist username, with or without @")
    artist_disable.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    artist_export = artist_subparsers.add_parser("export", help="Export tracked artists to JSON")
    artist_export.add_argument("path", type=Path, help="Output JSON path")
    artist_export.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    artist_import = artist_subparsers.add_parser("import", help="Import tracked artists from JSON")
    artist_import.add_argument("path", type=Path, help="Input JSON path")
    artist_import.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    watchlist = subparsers.add_parser("fetch-watchlist", help="Fetch latest media for enabled artists")
    watchlist.add_argument("--limit", type=int, default=None, help="Maximum media timeline tweets per artist")
    watchlist.add_argument("--max-artists", type=int, default=None, help="Maximum enabled artists to process")
    watchlist.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    watchlist.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    watchlist.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    watchlist.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    watchlist.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    watchlist.add_argument("--concurrency", type=int, default=None, help="Download concurrency")
    watchlist.add_argument("--delay-min", type=float, default=0.0, help="Minimum delay between artists")
    watchlist.add_argument("--delay-max", type=float, default=0.0, help="Maximum delay between artists")
    watchlist.add_argument(
        "--continue-on-error",
        action="store_true",
        default=True,
        help="Continue with the next artist if one artist fails (default)",
    )
    watchlist.add_argument(
        "--stop-on-error",
        action="store_true",
        help="Stop batch processing after the first artist failure",
    )

    init = subparsers.add_parser("init-full", help="Manually crawl historical media for one artist")
    init.add_argument("username", help="Artist username, with or without @")
    init.add_argument("--max-pages", type=int, default=99, help="Maximum total pages to scan before pausing")
    init.add_argument("--max-tweets", type=int, default=0, help="Maximum tweets to scan in this run; 0 disables")
    init.add_argument("--delay-min", type=float, default=0.0, help="Minimum delay between pages")
    init.add_argument("--delay-max", type=float, default=0.0, help="Maximum delay between pages")
    init.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    init.add_argument("--restart", action="store_true", help="Clear existing init progress and start from latest")
    init.add_argument("--resume", action="store_true", help="Resume from saved progress; this is the default")
    init.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    init.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    init.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    init.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    init.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    retry = subparsers.add_parser("retry-failed", help="Retry failed media downloads")
    retry.add_argument("--username", default=None, help="Only retry media for one artist")
    retry.add_argument("--limit", type=int, default=0, help="Maximum failed media items to retry; 0 retries all")
    retry.add_argument("--error-type", default=None, help="Only retry one error type")
    retry.add_argument(
        "--include-hard-failures",
        action="store_true",
        help="Also retry x_auth/x_rate_limit failures",
    )
    retry.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    retry.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    retry.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    schedule = subparsers.add_parser("schedule", help="Run scheduled jobs")
    schedule_subparsers = schedule.add_subparsers(dest="schedule_command", required=True)

    run_once = schedule_subparsers.add_parser("run-once", help="Run one scheduled incremental watchlist pass")
    run_once.add_argument("--limit", type=int, default=None, help="Maximum media timeline tweets per artist")
    run_once.add_argument("--max-artists", type=int, default=None, help="Maximum enabled artists to process")
    run_once.add_argument("--delay-min", type=float, default=0.0, help="Minimum delay between artists")
    run_once.add_argument("--delay-max", type=float, default=0.0, help="Maximum delay between artists")
    run_once.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    run_once.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    run_once.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    run_once.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    run_once.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    run_once.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    realtime = subparsers.add_parser("realtime-list", help="Fetch recent media from an X private List")
    realtime_subparsers = realtime.add_subparsers(dest="realtime_command", required=True)

    realtime_once = realtime_subparsers.add_parser("run-once", help="Run one realtime List discovery pass")
    realtime_once.add_argument("--list-id", type=int, default=None, help="X List id; defaults to REALTIME_LIST_ID")
    realtime_once.add_argument("--lookback-minutes", type=int, default=None, help="Only process tweets newer than this window")
    realtime_once.add_argument("--max-pages", type=int, default=None, help="Maximum List pages to inspect")
    realtime_once.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    realtime_once.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    realtime_once.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    realtime_once.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    realtime_once.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    realtime_once.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    realtime_watch = realtime_subparsers.add_parser("watch", help="Continuously run realtime List discovery")
    realtime_watch.add_argument("--list-id", type=int, default=None, help="X List id; defaults to REALTIME_LIST_ID")
    realtime_watch.add_argument("--interval-minutes", type=int, default=None, help="Polling interval; defaults to REALTIME_INTERVAL_MINUTES")
    realtime_watch.add_argument("--lookback-minutes", type=int, default=None, help="Only process tweets newer than this window")
    realtime_watch.add_argument("--max-pages", type=int, default=None, help="Maximum List pages to inspect")
    realtime_watch.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    realtime_watch.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    realtime_watch.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    realtime_watch.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    realtime_watch.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    realtime_watch.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    realtime_following = subparsers.add_parser(
        "realtime-following",
        help="Fetch recent media from followed accounts and filter by local artists",
    )
    realtime_following_subparsers = realtime_following.add_subparsers(
        dest="realtime_following_command",
        required=True,
    )

    following_once = realtime_following_subparsers.add_parser("run-once", help="Run one following discovery pass")
    following_once.add_argument("--lookback-minutes", type=int, default=None, help="Only process tweets newer than this window")
    following_once.add_argument("--max-pages", type=int, default=None, help="Maximum search pages to inspect")
    following_once.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    following_once.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    following_once.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    following_once.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    following_once.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    following_once.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    following_watch = realtime_following_subparsers.add_parser("watch", help="Continuously run following discovery")
    following_watch.add_argument("--interval-minutes", type=int, default=None, help="Polling interval; defaults to REALTIME_INTERVAL_MINUTES")
    following_watch.add_argument("--lookback-minutes", type=int, default=None, help="Only process tweets newer than this window")
    following_watch.add_argument("--max-pages", type=int, default=None, help="Maximum search pages to inspect")
    following_watch.add_argument("--include-videos", action="store_true", help="Download videos and animated GIFs too")
    following_watch.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    following_watch.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")
    following_watch.add_argument("--download-dir", type=Path, default=None, help="Local download directory")
    following_watch.add_argument("--proxy", default=None, help="Proxy for X GraphQL requests")
    following_watch.add_argument("--concurrency", type=int, default=None, help="Download concurrency")

    serve = subparsers.add_parser("serve", help="Start the local FastAPI backend")
    serve.add_argument("--host", default="127.0.0.1", help="Bind host")
    serve.add_argument("--port", type=int, default=8010, help="Bind port")
    serve.add_argument("--reload", action="store_true", help="Enable Uvicorn reload")

    accounts = subparsers.add_parser("accounts", help="Manage local X account pool")
    account_subparsers = accounts.add_subparsers(dest="accounts_command", required=True)

    account_add = account_subparsers.add_parser("add-cookie", help="Add or update a cookie account")
    account_add.add_argument("username", help="Account username, with or without @")
    account_add.add_argument("--auth-token", required=True, help="X auth_token cookie value")
    account_add.add_argument("--ct0", required=True, help="X ct0 cookie value")
    account_add.add_argument("--proxy", default=None, help="Optional per-account proxy")
    account_add.add_argument("--note", default=None, help="Optional local note")
    account_add.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    account_import = account_subparsers.add_parser("import", help="Import accounts from CSV or JSON")
    account_import.add_argument("path", type=Path, help="CSV or JSON import file")
    account_import.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    account_list = account_subparsers.add_parser("list", help="List managed accounts")
    account_list.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    account_enable = account_subparsers.add_parser("enable", help="Enable a managed account")
    account_enable.add_argument("username", help="Account username, with or without @")
    account_enable.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    account_disable = account_subparsers.add_parser("disable", help="Disable a managed account")
    account_disable.add_argument("username", help="Account username, with or without @")
    account_disable.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    account_delete = account_subparsers.add_parser("delete", help="Delete a managed account")
    account_delete.add_argument("username", help="Account username, with or without @")
    account_delete.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    account_sync = account_subparsers.add_parser("sync-twscrape", help="Sync enabled accounts into twscrape DB")
    account_sync.add_argument("--db", type=Path, default=None, help="SQLite app database path")
    account_sync.add_argument("--accounts-db", type=Path, default=None, help="twscrape accounts database path")

    account_export = account_subparsers.add_parser("export-redacted", help="Export managed accounts without secrets")
    account_export.add_argument("path", type=Path, help="Output JSON path")
    account_export.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    upload = subparsers.add_parser("upload-local", help="Upload local downloaded media to S3-compatible OSS")
    upload.add_argument("--dry-run", action="store_true", default=True, help="Plan upload without sending files (default)")
    upload.add_argument("--execute", action="store_true", help="Perform upload; use only after checking dry-run")
    upload.add_argument("--username", default=None, help="Only upload one artist")
    upload.add_argument("--limit", type=int, default=1000, help="Maximum media files to consider; 0 uploads all")
    upload.add_argument(
        "--upload-concurrency",
        type=int,
        default=None,
        help="Concurrent OSS uploads (default: OSS_UPLOAD_CONCURRENCY, maximum: 64)",
    )
    upload.add_argument("--delete-local-after-upload", action="store_true", help="Delete local file after successful upload")
    upload.add_argument("--keep-thumbnail-only", action="store_true", help="Reserved for future thumbnail retention")
    upload.add_argument(
        "--reupload-uploaded",
        action="store_true",
        help="Include media already marked uploaded; useful after changing object key layout",
    )
    upload.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    config_cmd = subparsers.add_parser("config", help="Inspect configuration")
    config_subparsers = config_cmd.add_subparsers(dest="config_command", required=True)
    config_subparsers.add_parser("validate", help="Validate local configuration")

    db_cmd = subparsers.add_parser("db", help="Database maintenance")
    db_subparsers = db_cmd.add_subparsers(dest="db_command", required=True)
    db_backup = db_subparsers.add_parser("backup", help="Backup the app database")
    db_backup.add_argument("--output-dir", type=Path, default=Path("data/backups"), help="Backup output directory")
    db_backup.add_argument("--db", type=Path, default=None, help="SQLite app database path")

    return parser


async def run_fetch(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    download_dir = args.download_dir or config.download_dir
    proxy = args.proxy if args.proxy is not None else config.proxy
    limit = args.limit or config.fetch_limit
    concurrency = args.concurrency or config.download_concurrency

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )

    username = args.username.lstrip("@")
    logging.info("Fetching latest media: user=@%s limit=%s", username, limit)
    result = await fetch_latest(
        db=db,
        client=client,
        downloader=downloader,
        username=username,
        limit=limit,
        include_videos=args.include_videos,
        stop_on_seen=not args.no_stop_on_seen,
    )
    logging.info(
        "Download finished: done=%s skipped=%s failed=%s db=%s dir=%s",
        result.media_done,
        result.media_skipped,
        result.media_failed,
        app_db_path,
        download_dir,
    )
    return 1 if result.media_failed else 0


async def run_artist_add(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    proxy = args.proxy if args.proxy is not None else config.proxy

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    user = await client.resolve_user(args.username)
    db.upsert_artist(user.username, user.id_str, user.displayname)
    db.set_artist_enabled(user.username, True)
    logging.info("Artist added: @%s user_id=%s", user.username, user.id_str)
    return 0


def run_artist_list(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    db = ArchiveDb(app_db_path)
    rows = db.list_artists()
    if not rows:
        print("No artists tracked.")
        return 0

    print("username\tuser_id\tenabled\tinit_status\tlast_checked_at\tlast_success_at\tlast_error")
    for row in rows:
        print(
            "\t".join(
                [
                    str(row["username"]),
                    str(row["user_id"]),
                    "yes" if row["enabled"] else "no",
                    str(row["init_status"] or "not_started"),
                    str(row["last_checked_at"] or ""),
                    str(row["last_success_at"] or ""),
                    str(row["last_error"] or ""),
                ]
            )
        )
    return 0


def run_artist_enablement(args: argparse.Namespace, config: AppConfig, enabled: bool) -> int:
    app_db_path = args.db or config.app_db
    db = ArchiveDb(app_db_path)
    ok = db.set_artist_enabled(args.username, enabled)
    if not ok:
        logging.error("Artist not found: @%s", args.username.lstrip("@"))
        return 1
    logging.info("Artist %s: @%s", "enabled" if enabled else "disabled", args.username.lstrip("@"))
    return 0


def run_artists_export(args: argparse.Namespace, config: AppConfig) -> int:
    db = ArchiveDb(args.db or config.app_db)
    path = export_artists(db, args.path)
    logging.info("Artists exported: %s", path)
    return 0


def run_artists_import(args: argparse.Namespace, config: AppConfig) -> int:
    db = ArchiveDb(args.db or config.app_db)
    result = import_artists(db, args.path)
    logging.info("Artists imported: imported=%s skipped=%s", result["imported"], result["skipped"])
    return 1 if result["skipped"] else 0


async def run_fetch_watchlist(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    download_dir = args.download_dir or config.download_dir
    proxy = args.proxy if args.proxy is not None else config.proxy
    limit = args.limit or config.fetch_limit
    concurrency = args.concurrency or config.download_concurrency

    if args.delay_max < args.delay_min:
        raise ValueError("--delay-max must be greater than or equal to --delay-min")

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )
    result = await fetch_watchlist(
        db=db,
        client=client,
        downloader=downloader,
        limit=limit,
        max_artists=args.max_artists,
        include_videos=args.include_videos,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        continue_on_error=not args.stop_on_error,
    )
    logging.info(
        "Watchlist finished: artists=%s processed=%s failed_artists=%s done=%s skipped=%s failed_media=%s",
        result.artists_total,
        result.artists_processed,
        result.artists_failed,
        result.media_done,
        result.media_skipped,
        result.media_failed,
    )
    for username, error in result.errors.items():
        logging.error("Artist failed: @%s %s", username, error)
    return 1 if result.artists_failed or result.media_failed else 0


async def run_init_full(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    download_dir = args.download_dir or config.download_dir
    proxy = args.proxy if args.proxy is not None else config.proxy
    concurrency = args.concurrency or config.download_concurrency

    if args.delay_max < args.delay_min:
        raise ValueError("--delay-max must be greater than or equal to --delay-min")

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )

    result = await init_full(
        db=db,
        client=client,
        downloader=downloader,
        username=args.username,
        max_pages=args.max_pages,
        max_tweets=args.max_tweets,
        include_videos=args.include_videos,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        restart=args.restart,
    )
    logging.info(
        "Full init %s: user=@%s pages=%s tweets=%s media_found=%s done=%s skipped=%s failed=%s next_cursor=%s",
        result.status,
        result.username,
        result.pages_scanned,
        result.tweets_scanned,
        result.media_found,
        result.media_done,
        result.media_skipped,
        result.media_failed,
        "yes" if result.next_cursor else "no",
    )
    return 1 if result.status == "failed" or result.media_failed else 0


async def run_retry_failed(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    download_dir = args.download_dir or config.download_dir
    concurrency = args.concurrency or config.download_concurrency
    db = ArchiveDb(app_db_path)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )
    result = await retry_failed(
        db=db,
        downloader=downloader,
        username=args.username,
        limit=args.limit,
        error_type=args.error_type,
        include_hard_failures=args.include_hard_failures,
        respect_retry_schedule=False,
    )
    logging.info(
        "Retry finished: selected=%s done=%s skipped=%s failed=%s",
        result.selected,
        result.media_done,
        result.media_skipped,
        result.media_failed,
    )
    return 1 if result.media_failed else 0


async def run_schedule_once(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    download_dir = args.download_dir or config.download_dir
    proxy = args.proxy if args.proxy is not None else config.proxy
    limit = args.limit or config.fetch_limit
    concurrency = args.concurrency or config.download_concurrency

    if args.delay_max < args.delay_min:
        raise ValueError("--delay-max must be greater than or equal to --delay-min")

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )

    result = await schedule_run_once(
        db=db,
        client=client,
        downloader=downloader,
        limit=limit,
        max_artists=args.max_artists,
        include_videos=args.include_videos,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
    )
    logging.info(
        "Scheduled run finished: run_id=%s status=%s artists=%s processed=%s failed_artists=%s done=%s skipped=%s failed_media=%s",
        result.run_id,
        result.status,
        result.artists_total,
        result.artists_processed,
        result.artists_failed,
        result.media_done,
        result.media_skipped,
        result.media_failed,
    )
    for username, error in result.errors.items():
        logging.error("Artist failed: @%s %s", username, error)
    return 1 if result.status != "success" else 0


async def run_realtime_list_once(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    download_dir = args.download_dir or config.download_dir
    proxy = args.proxy if args.proxy is not None else config.proxy
    concurrency = args.concurrency or config.download_concurrency
    list_ids = (int(args.list_id),) if args.list_id else config.configured_list_ids
    if not list_ids:
        raise ValueError("--list-id or REALTIME_LIST_IDS is required")
    lookback_minutes = args.lookback_minutes or config.realtime_lookback_minutes
    max_pages = args.max_pages if args.max_pages is not None else config.realtime_max_pages

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )
    notifier = (
        BotNotifier(
            url=config.bot_push_url,
            token=config.bot_push_token,
            max_items=config.bot_push_max_items,
            timeout_seconds=config.bot_push_timeout_seconds,
        )
        if config.bot_push_enabled
        else None
    )

    result = await asyncio.wait_for(
        fetch_realtime_list(
            db=db,
            client=client,
            downloader=downloader,
            list_ids=list_ids,
            list_timeout_seconds=config.realtime_pass_timeout_seconds if len(list_ids) > 1 else None,
            lookback_minutes=lookback_minutes,
            max_pages=max_pages,
            include_videos=args.include_videos,
            individual_limit=config.realtime_individual_limit,
            notifier=notifier,
            push_backlog_minutes=config.bot_push_backlog_minutes,
        ),
        timeout=config.realtime_pass_timeout_seconds * (len(list_ids) + 1 if len(list_ids) > 1 else 1),
    )
    logging.info(
        "Realtime List finished: list_id=%s since=%s discovered=%s new=%s skipped=%s artists=%s done=%s failed=%s individual_artists=%s individual_failed=%s bot_pushed=%s bot_failed=%s",
        result.list_id,
        result.since_at,
        result.discovered,
        result.new_or_retry,
        result.skipped_existing,
        result.matched_artists,
        result.media_done,
        result.media_failed,
        result.individual_artists,
        result.individual_failed,
        result.bot_pushed,
        result.bot_push_failed,
    )
    return 1 if result.media_failed or result.individual_failed or result.list_failed else 0


async def run_realtime_list_watch(args: argparse.Namespace, config: AppConfig) -> int:
    interval_minutes = args.interval_minutes or config.realtime_interval_minutes
    if interval_minutes <= 0:
        raise ValueError("--interval-minutes must be positive")
    logging.info("Starting realtime List watch: interval=%s minutes", interval_minutes)
    while True:
        try:
            await run_realtime_list_once(args, config)
        except Exception as exc:
            logging.error("Realtime List pass failed: %s: %s", exc.__class__.__name__, exc)
        await asyncio.sleep(interval_minutes * 60)


async def run_realtime_following_once(args: argparse.Namespace, config: AppConfig) -> int:
    app_db_path = args.db or config.app_db
    accounts_db = args.accounts_db or config.twscrape_db
    download_dir = args.download_dir or config.download_dir
    proxy = args.proxy if args.proxy is not None else config.proxy
    concurrency = args.concurrency or config.download_concurrency
    lookback_minutes = args.lookback_minutes or config.realtime_lookback_minutes
    max_pages = args.max_pages if args.max_pages is not None else config.realtime_max_pages

    db = ArchiveDb(app_db_path)
    client = TwitterMediaClient(accounts_db=accounts_db, proxy=proxy)
    downloader = MediaDownloader(
        db=db,
        download_dir=download_dir,
        concurrency=concurrency,
        timeout_seconds=config.request_timeout_seconds,
    )
    notifier = (
        BotNotifier(
            url=config.bot_push_url,
            token=config.bot_push_token,
            max_items=config.bot_push_max_items,
            timeout_seconds=config.bot_push_timeout_seconds,
        )
        if config.bot_push_enabled
        else None
    )

    result = await asyncio.wait_for(
        fetch_realtime_following(
            db=db,
            client=client,
            downloader=downloader,
            lookback_minutes=lookback_minutes,
            max_pages=max_pages,
            include_videos=args.include_videos,
            notifier=notifier,
            push_backlog_minutes=config.bot_push_backlog_minutes,
        ),
        timeout=config.realtime_pass_timeout_seconds,
    )
    logging.info(
        "Realtime following finished: since=%s discovered=%s new=%s skipped=%s artists=%s done=%s failed=%s bot_pushed=%s bot_failed=%s",
        result.since_at,
        result.discovered,
        result.new_or_retry,
        result.skipped_existing,
        result.matched_artists,
        result.media_done,
        result.media_failed,
        result.bot_pushed,
        result.bot_push_failed,
    )
    return 1 if result.media_failed else 0


async def run_realtime_following_watch(args: argparse.Namespace, config: AppConfig) -> int:
    interval_minutes = args.interval_minutes or config.realtime_interval_minutes
    if interval_minutes <= 0:
        raise ValueError("--interval-minutes must be positive")
    logging.info("Starting realtime following watch: interval=%s minutes", interval_minutes)
    while True:
        try:
            await run_realtime_following_once(args, config)
        except Exception as exc:
            logging.error("Realtime following pass failed: %s: %s", exc.__class__.__name__, exc)
        await asyncio.sleep(interval_minutes * 60)


def run_serve(args: argparse.Namespace, config: AppConfig) -> int:
    import uvicorn

    _ = config
    uvicorn.run(
        "x_art_archiver.api:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def _accounts_db(args: argparse.Namespace, config: AppConfig) -> ArchiveDb:
    return ArchiveDb(args.db or config.app_db)


def run_accounts_add_cookie(args: argparse.Namespace, config: AppConfig) -> int:
    row = add_cookie_account(
        _accounts_db(args, config),
        username=args.username,
        auth_token=args.auth_token,
        ct0=args.ct0,
        proxy=args.proxy,
        note=args.note,
    )
    logging.info(
        "Account saved: @%s enabled=%s has_auth_token=%s has_ct0=%s",
        row["username"],
        row["enabled"],
        row["has_auth_token"],
        row["has_ct0"],
    )
    return 0


def run_accounts_import(args: argparse.Namespace, config: AppConfig) -> int:
    result = import_accounts_file(_accounts_db(args, config), args.path)
    logging.info(
        "Accounts imported: imported=%s skipped=%s",
        result.imported,
        result.skipped,
    )
    for username, error in (result.errors or {}).items():
        logging.error("Account import failed: %s %s", username, error)
    return 1 if result.skipped else 0


def run_accounts_list(args: argparse.Namespace, config: AppConfig) -> int:
    rows = _accounts_db(args, config).list_accounts()
    if not rows:
        print("No accounts managed.")
        return 0
    print("username\tenabled\tactive\thas_auth_token\thas_ct0\tproxy\tnote\tlast_error")
    for row in rows:
        print(
            "\t".join(
                [
                    str(row["username"]),
                    "yes" if row["enabled"] else "no",
                    "yes" if row["active"] else "no",
                    "yes" if row["has_auth_token"] else "no",
                    "yes" if row["has_ct0"] else "no",
                    str(row["proxy"] or ""),
                    str(row["note"] or ""),
                    str(row["last_error"] or ""),
                ]
            )
        )
    return 0


def run_accounts_enablement(args: argparse.Namespace, config: AppConfig, enabled: bool) -> int:
    ok = set_account_enabled(_accounts_db(args, config), args.username, enabled)
    if not ok:
        logging.error("Account not found: @%s", args.username.lstrip("@"))
        return 1
    logging.info("Account %s: @%s", "enabled" if enabled else "disabled", args.username.lstrip("@"))
    return 0


def run_accounts_delete(args: argparse.Namespace, config: AppConfig) -> int:
    ok = delete_account(_accounts_db(args, config), args.username)
    if not ok:
        logging.error("Account not found: @%s", args.username.lstrip("@"))
        return 1
    logging.info("Account deleted: @%s", args.username.lstrip("@"))
    return 0


async def run_accounts_sync(args: argparse.Namespace, config: AppConfig) -> int:
    app_db = _accounts_db(args, config)
    accounts_db = args.accounts_db or config.twscrape_db
    result = await sync_twscrape_accounts(app_db, accounts_db)
    logging.info(
        "twscrape sync finished: synced=%s skipped=%s failed=%s db=%s",
        result.synced,
        result.skipped,
        result.failed,
        accounts_db,
    )
    for username, error in (result.errors or {}).items():
        logging.error("Account sync failed: @%s %s", username, error)
    return 1 if result.failed else 0


def run_accounts_export_redacted(args: argparse.Namespace, config: AppConfig) -> int:
    path = export_accounts_redacted(_accounts_db(args, config), args.path)
    logging.info("Redacted accounts exported: %s", path)
    return 0


def run_upload_local(args: argparse.Namespace, config: AppConfig) -> int:
    db = ArchiveDb(args.db or config.app_db)
    dry_run = not args.execute
    result = upload_local_media(
        db=db,
        oss=config.oss,
        dry_run=dry_run,
        username=args.username,
        limit=args.limit,
        concurrency=args.upload_concurrency or config.oss_upload_concurrency,
        delete_local_after_upload=args.delete_local_after_upload,
        keep_thumbnail_only=args.keep_thumbnail_only,
        include_uploaded=args.reupload_uploaded,
    )
    logging.info(
        "Upload %s: selected=%s uploaded=%s skipped=%s failed=%s deleted_local=%s",
        "dry-run" if dry_run else "finished",
        result.selected,
        result.uploaded,
        result.skipped,
        result.failed,
        result.deleted_local,
    )
    for key in result.planned_keys[:20]:
        logging.info("Upload candidate: %s", key)
    for label, error in result.errors.items():
        logging.error("Upload failed: %s %s", label, error)
    return 1 if result.failed else 0


def run_config_validate(config: AppConfig) -> int:
    result = validate_config(config)
    print(
        json.dumps(
            {
                "ok": result.ok,
                "errors": result.errors,
                "warnings": result.warnings,
                "oss": result.oss,
                "storage_mode": result.storage_mode,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if result.ok else 1


def run_db_backup(args: argparse.Namespace, config: AppConfig) -> int:
    path = backup_database(args.db or config.app_db, args.output_dir)
    logging.info("Database backup created: %s", path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(levelname)s %(message)s")
    config = AppConfig.from_env()

    if args.command == "auth":
        from .web_auth import WebAuthStore, auth_db_path, validate_password

        store = WebAuthStore(auth_db_path(config))
        if args.auth_command == "set-password":
            try:
                password = getpass.getpass("New administrator password (12-256 characters): ")
                validate_password(password)
                if password != getpass.getpass("Confirm password: "):
                    parser.error("Passwords do not match")
                store.set_password(password)
            except (ValueError, EOFError, KeyboardInterrupt) as exc:
                parser.error(str(exc) or "Password setup cancelled")
            print("Administrator password saved. All web sessions revoked.")
        elif args.auth_command == "revoke-sessions":
            store.revoke()
            print("All web sessions revoked.")
        else:
            print(f"Web authentication enabled: {config.web_auth_enabled}")
            print(f"Administrator configured: {bool(store.password_hash())}")
        return 0

    if args.command == "fetch":
        return asyncio.run(run_fetch(args, config))
    if args.command == "artists":
        if args.artists_command == "add":
            return asyncio.run(run_artist_add(args, config))
        if args.artists_command == "list":
            return run_artist_list(args, config)
        if args.artists_command == "enable":
            return run_artist_enablement(args, config, True)
        if args.artists_command == "disable":
            return run_artist_enablement(args, config, False)
        if args.artists_command == "export":
            return run_artists_export(args, config)
        if args.artists_command == "import":
            return run_artists_import(args, config)
    if args.command == "fetch-watchlist":
        return asyncio.run(run_fetch_watchlist(args, config))
    if args.command == "init-full":
        return asyncio.run(run_init_full(args, config))
    if args.command == "retry-failed":
        return asyncio.run(run_retry_failed(args, config))
    if args.command == "schedule":
        if args.schedule_command == "run-once":
            return asyncio.run(run_schedule_once(args, config))
    if args.command == "realtime-list":
        if args.realtime_command == "run-once":
            return asyncio.run(run_realtime_list_once(args, config))
        if args.realtime_command == "watch":
            return asyncio.run(run_realtime_list_watch(args, config))
    if args.command == "realtime-following":
        if args.realtime_following_command == "run-once":
            return asyncio.run(run_realtime_following_once(args, config))
        if args.realtime_following_command == "watch":
            return asyncio.run(run_realtime_following_watch(args, config))
    if args.command == "serve":
        return run_serve(args, config)
    if args.command == "accounts":
        if args.accounts_command == "add-cookie":
            return run_accounts_add_cookie(args, config)
        if args.accounts_command == "import":
            return run_accounts_import(args, config)
        if args.accounts_command == "list":
            return run_accounts_list(args, config)
        if args.accounts_command == "enable":
            return run_accounts_enablement(args, config, True)
        if args.accounts_command == "disable":
            return run_accounts_enablement(args, config, False)
        if args.accounts_command == "delete":
            return run_accounts_delete(args, config)
        if args.accounts_command == "sync-twscrape":
            return asyncio.run(run_accounts_sync(args, config))
        if args.accounts_command == "export-redacted":
            return run_accounts_export_redacted(args, config)
    if args.command == "upload-local":
        return run_upload_local(args, config)
    if args.command == "config":
        if args.config_command == "validate":
            return run_config_validate(config)
    if args.command == "db":
        if args.db_command == "backup":
            return run_db_backup(args, config)

    parser.error(f"unknown command: {args.command}")
    return 2
