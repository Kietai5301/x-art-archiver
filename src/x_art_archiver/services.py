from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from .bot_notifier import BotNotifier
from .db import ArchiveDb
from .downloader import MediaDownloader
from .errors import HARD_ERROR_TYPES, classify_error

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchResult:
    username: str
    discovered: int = 0
    new_or_retry: int = 0
    skipped_existing: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0


@dataclass(frozen=True)
class WatchlistResult:
    artists_total: int = 0
    artists_processed: int = 0
    artists_failed: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0
    errors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RealtimeListResult:
    list_id: str
    since_at: str
    lookback_minutes: int
    until_at: str | None = None
    discovered: int = 0
    new_or_retry: int = 0
    skipped_existing: int = 0
    matched_artists: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0
    bot_pushed: int = 0
    bot_push_failed: int = 0
    individual_artists: int = 0
    individual_failed: int = 0
    pending_selected: int = 0
    pending_done: int = 0
    pending_skipped: int = 0
    pending_failed: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    lists: dict[str, dict] = field(default_factory=dict)
    list_failed: int = 0


@dataclass(frozen=True)
class RealtimeFollowingResult:
    source: str
    since_at: str
    lookback_minutes: int
    discovered: int = 0
    new_or_retry: int = 0
    skipped_existing: int = 0
    matched_artists: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0
    bot_pushed: int = 0
    bot_push_failed: int = 0
    pending_selected: int = 0
    pending_done: int = 0
    pending_skipped: int = 0
    pending_failed: int = 0


@dataclass(frozen=True)
class FullInitResult:
    username: str
    status: str
    pages_scanned: int = 0
    tweets_scanned: int = 0
    media_found: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0
    next_cursor: str | None = None
    oldest_tweet_at: str | None = None


@dataclass(frozen=True)
class RetryFailedResult:
    selected: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0


@dataclass(frozen=True)
class ScheduleRunResult:
    run_id: str
    status: str
    artists_total: int = 0
    artists_processed: int = 0
    artists_failed: int = 0
    media_done: int = 0
    media_skipped: int = 0
    media_failed: int = 0
    errors: dict[str, str] = field(default_factory=dict)


def _queue_is_blocked(client, queue: str = "UserMedia") -> bool:
    """Return True only if every account for ``queue`` is currently locked.

    Used to distinguish a real rate-limit block from reaching the end of the
    timeline. If the client cannot report availability, assume not blocked so we
    don't keep a stale cursor and mislabel a finished scan.
    """
    checker = getattr(client, "queue_has_available_account", None)
    if checker is None:
        return False
    try:
        return not bool(checker(queue))
    except Exception:
        return False


def _format_operation_error(client, exc: Exception, default_queue: str = "UserMedia") -> str:
    error = f"{exc.__class__.__name__}: {exc}"
    if exc.__class__.__name__ != "NoAccountError" and "No account available" not in error:
        return error

    match = re.search(r"queue\s+([A-Za-z0-9_]+)", error)
    queue = match.group(1) if match else default_queue
    locks: dict[str, str] = {}
    lock_reader = getattr(client, "queue_locks", None)
    if lock_reader is not None:
        try:
            locks = lock_reader(queue)
        except Exception:
            locks = {}

    if locks:
        return (
            f"{error} | X 抓取额度暂时不可用，等待队列解锁后重试。"
            f"locks={json.dumps(locks, ensure_ascii=False)}"
        )
    return f"{error} | X 抓取额度暂时不可用；当前没有可用账号可执行 {queue}。"


async def _resolve_identity(db: ArchiveDb, client, username: str) -> tuple[str, object]:
    """Resolve the live X user for an artist without changing the storage key.

    Returns ``(canonical_username, live_user)`` where ``canonical_username`` is
    the artist's stable key (the handle at first add) used for all stored media,
    and ``live_user`` carries the current handle/display name from X.

    For known artists, prefer the locally stored stable numeric id. Full-history
    scans can continue by user id without spending the UserByScreenName queue.
    """
    username = username.lstrip("@")
    artist = db.get_artist(username)
    if artist:
        canonical = artist["username"]
        expected_user_id = str(artist["user_id"])
        lookup_username = (artist["current_username"] or canonical).lstrip("@")
        user = SimpleNamespace(
            username=lookup_username,
            id_str=expected_user_id,
            id=int(expected_user_id),
            displayname=artist["display_name"],
        )
    else:
        user = await client.resolve_user(username)
        canonical = user.username
    db.upsert_artist(canonical, user.id_str, user.displayname, current_username=user.username)
    return canonical, user


async def import_following(
    *,
    db: ArchiveDb,
    client,
    source_username: str,
    limit: int = -1,
) -> dict[str, int]:
    """Pull the accounts ``source_username`` follows into the candidate triage
    list, scoring each as a likely artist. Idempotent: accounts already on the
    watchlist (by user_id) or already decided (adopted/ignored) are skipped."""
    from .candidates import score_candidate

    source_username = source_username.lstrip("@")
    imported = 0
    refreshed = 0
    skipped_existing = 0
    skipped_decided = 0
    total = 0

    async for cand in client.list_following(source_username=source_username, limit=limit):
        total += 1
        uid = str(cand["user_id"])
        if db.get_artist_by_user_id(uid) is not None:
            skipped_existing += 1
            continue
        existing = db.get_follow_candidate(uid)
        if existing is not None and existing["status"] in ("adopted", "ignored"):
            skipped_decided += 1
            continue

        signals = score_candidate(
            bio=cand.get("bio"),
            links=cand.get("links"),
            media_count=cand.get("media_count", 0),
            statuses_count=cand.get("statuses_count", 0),
        )
        db.upsert_follow_candidate(
            user_id=uid,
            username=cand["username"],
            display_name=cand.get("display_name"),
            bio=cand.get("bio"),
            media_count=cand.get("media_count", 0),
            followers_count=cand.get("followers_count", 0),
            statuses_count=cand.get("statuses_count", 0),
            links=cand.get("links", []),
            score=signals.score,
            signals=signals.to_json(),
            source=source_username,
        )
        if existing is None:
            imported += 1
        else:
            refreshed += 1

    return {
        "total": total,
        "imported": imported,
        "refreshed": refreshed,
        "skipped_existing": skipped_existing,
        "skipped_decided": skipped_decided,
    }


def adopt_candidates(db: ArchiveDb, user_ids: list[str]) -> int:
    """Promote candidates to enabled artists. Returns the number adopted."""
    adopted = 0
    for uid in user_ids:
        cand = db.get_follow_candidate(uid)
        if cand is None or cand["status"] == "adopted":
            continue
        db.upsert_artist(cand["username"], cand["user_id"], cand["display_name"])
        db.set_candidate_status([uid], "adopted")
        adopted += 1
    return adopted


def ignore_candidates(db: ArchiveDb, user_ids: list[str]) -> int:
    """Mark candidates ignored so they do not reappear on re-import."""
    return db.set_candidate_status([str(uid) for uid in user_ids], "ignored")


def restore_candidates(db: ArchiveDb, user_ids: list[str]) -> int:
    """Undo an adopt/ignore decision, moving candidates back to 'new'."""
    return db.restore_candidates([str(uid) for uid in user_ids])


async def fetch_latest(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    username: str,
    limit: int,
    include_videos: bool,
    stop_on_seen: bool = True,
) -> FetchResult:
    username = username.lstrip("@")
    try:
        canonical, _user = await _resolve_identity(db, client, username)

        items = [
            item
            async for item in client.latest_media(
                username=_user.username,
                limit=limit,
                include_videos=include_videos,
                stop_if_tweet_seen=db.tweet_seen if stop_on_seen else None,
                store_username=canonical,
            )
        ]

        new_items = []
        skipped_existing = 0
        for item in items:
            if db.media_exists_done(item.tweet_id, item.media_index):
                skipped_existing += 1
                continue
            db.add_pending_media(item)
            new_items.append(item)

        done, skipped_download, failed = await downloader.download_all(new_items)
        db.mark_artist_success(canonical)
        return FetchResult(
            username=canonical,
            discovered=len(items),
            new_or_retry=len(new_items),
            skipped_existing=skipped_existing,
            media_done=done,
            media_skipped=skipped_existing + skipped_download,
            media_failed=failed,
        )
    except Exception as exc:
        error = _format_operation_error(client, exc)
        error_type = classify_error(error)
        if error_type in HARD_ERROR_TYPES:
            db.record_generic_cooldown(queue="UserMedia", reason=error_type, minutes=15)
        db.mark_artist_error(username, error)
        raise


async def fetch_watchlist(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    limit: int,
    include_videos: bool,
    delay_min: float,
    delay_max: float,
    continue_on_error: bool,
    max_artists: int | None = None,
    stop_on_hard_error: bool = False,
) -> WatchlistResult:
    artists = db.list_incremental_ready_artists()
    selected_artists = artists[:max_artists] if max_artists and max_artists > 0 else artists
    errors: dict[str, str] = {}
    media_done = 0
    media_skipped = 0
    media_failed = 0
    processed = 0

    for index, artist in enumerate(selected_artists):
        username = artist["username"]
        if index > 0:
            delay = random.uniform(delay_min, delay_max) if delay_max > 0 else 0
            if delay > 0:
                await asyncio.sleep(delay)

        try:
            result = await fetch_latest(
                db=db,
                client=client,
                downloader=downloader,
                username=username,
                limit=limit,
                include_videos=include_videos,
                stop_on_seen=True,
            )
            processed += 1
            media_done += result.media_done
            media_skipped += result.media_skipped
            media_failed += result.media_failed
        except Exception as exc:
            processed += 1
            error = f"{exc.__class__.__name__}: {exc}"
            errors[username] = error
            error_type = classify_error(error)
            if not continue_on_error or (stop_on_hard_error and error_type in HARD_ERROR_TYPES):
                break

    return WatchlistResult(
        artists_total=len(artists),
        artists_processed=processed,
        artists_failed=len(errors),
        media_done=media_done,
        media_skipped=media_skipped,
        media_failed=media_failed,
        errors=errors,
    )


async def _drain_bot_push_queue(
    *,
    db: ArchiveDb,
    notifier: BotNotifier | None,
    include_videos: bool,
    push_backlog_minutes: int,
    source: str,
    push_since_at: datetime | None = None,
    push_until_at: datetime | None = None,
    queue_limit: int = 200,
) -> tuple[int, int]:
    """Push downloaded-but-unpushed media from the durable DB queue.

    Shared by the following/list realtime pipelines. Pushes from the DB queue
    (status=done, bot_pushed_at IS NULL, within the tweet-time backlog window)
    rather than a single pass's items, so it also drains anything left over by
    a failed push, a previous batch cap, or a bulk/watchlist scan. Marks each
    batch pushed only after it reaches the bot; on bot-unreachable it stops and
    leaves the rest queued for the next pass. Per-item bot results ensure an
    image failure is not hidden by a successful HTTP response or text send.
    """
    if notifier is None:
        return 0, 0
    push_since = push_since_at or datetime.now(timezone.utc) - timedelta(minutes=push_backlog_minutes)
    queue = db.pending_bot_push(
        since_iso=push_since.isoformat(),
        until_iso=push_until_at.isoformat() if push_until_at else None,
        include_videos=include_videos,
        limit=queue_limit,
    )
    if queue:
        _log.info("Realtime %s bot push started: queued=%s", source, len(queue))
    bot_pushed = 0
    bot_push_failed = 0
    for start in range(0, len(queue), notifier.max_items):
        chunk = queue[start : start + notifier.max_items]
        chunk_items = [candidate for candidate, _ in chunk]
        chunk_paths = {
            (candidate.tweet_id, candidate.media_index): str(Path(path).resolve())
            for candidate, path in chunk
            if path
        }
        push_result = await notifier.notify_media(chunk_items, local_paths=chunk_paths)
        if push_result.error is None:
            # Explicit media failures are returned only after the source-post
            # text was sent. Treat that URL notification as handled so a bad
            # QQ rich-media upload cannot resend the text every poll.
            handled_keys = tuple(dict.fromkeys(push_result.delivered_keys + push_result.failed_keys))
            db.mark_bot_pushed(list(handled_keys))
            bot_pushed += push_result.pushed
            bot_push_failed += push_result.failed
        else:
            # Bot unreachable: keep the rest queued for the next pass.
            bot_push_failed += len(chunk_items)
            break
    if queue:
        _log.info(
            "Realtime %s bot push finished: pushed=%s failed=%s",
            source,
            bot_pushed,
            bot_push_failed,
        )
    return bot_pushed, bot_push_failed


async def _recover_pending_media(
    *,
    db: ArchiveDb,
    downloader: MediaDownloader,
    source: str,
) -> tuple[list, int, int, int]:
    """Download all media left pending by interrupted bulk operations."""
    items = db.list_pending_media_candidates()
    if not items:
        return items, 0, 0, 0
    _log.info("Realtime %s pending recovery started: selected=%s", source, len(items))
    done, skipped, failed = await downloader.download_all(items)
    _log.info(
        "Realtime %s pending recovery finished: selected=%s done=%s skipped=%s failed=%s remaining=%s",
        source,
        len(items),
        done,
        skipped,
        failed,
        db.count_pending_media(),
    )
    return items, done, skipped, failed


async def fetch_realtime_list(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    list_id: int | None = None,
    list_ids: tuple[int, ...] = (),
    lookback_minutes: int,
    max_pages: int,
    include_videos: bool,
    individual_limit: int = 50,
    notifier: BotNotifier | None = None,
    push_backlog_minutes: int = 1440,
    since_at: datetime | None = None,
    until_at: datetime | None = None,
    list_timeout_seconds: int | None = None,
) -> RealtimeListResult:
    ids = tuple(dict.fromkeys(list_ids or ((list_id,) if list_id else ())))
    if not ids:
        raise ValueError("At least one List ID is required")
    since = since_at or datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
    if until_at is not None and until_at < since:
        raise ValueError("until_at must be greater than or equal to since_at")
    pending_items, pending_done, pending_skipped, pending_failed = await _recover_pending_media(
        db=db,
        downloader=downloader,
        source="list",
    )
    bot_pushed = 0
    bot_push_failed = 0
    canonical_by_user_id = _enabled_artist_user_map(db)
    _log.info(
        "Realtime list scan started: list_id=%s since=%s artists=%s max_pages=%s include_videos=%s",
        ",".join(map(str, ids)),
        since.isoformat(),
        len(canonical_by_user_id),
        max_pages,
        include_videos,
    )
    discovered = 0
    skipped_existing = 0
    new_items = []
    seen_keys: set[tuple[str, int]] = {
        (item.tweet_id, item.media_index) for item in pending_items
    }
    matched_artists: set[str] = set()

    async def scan_one(target_id: int):
        nonlocal discovered, skipped_existing
        if not canonical_by_user_id:
            return
        list_kwargs = {
            "list_id": target_id,
            "since": since,
            "max_pages": max_pages,
            "include_videos": include_videos,
            "canonical_by_user_id": canonical_by_user_id,
        }
        if until_at is not None:
            list_kwargs["until"] = until_at
        async for event in client.latest_list_media(**list_kwargs):
            item = event.item
            discovered += 1
            matched_artists.add(item.username)
            db.upsert_artist(
                item.username,
                event.user_id,
                event.display_name,
                current_username=event.live_username,
            )
            key = (item.tweet_id, item.media_index)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if db.media_exists_done(item.tweet_id, item.media_index):
                skipped_existing += 1
                continue
            # May already exist as pending/failed from an interrupted pass;
            # still hand it to the downloader so it cannot stay stuck forever.
            db.add_pending_media(item)
            new_items.append(item)

    list_results: dict[str, dict] = {}
    for target_id in ids:
        before = discovered
        failure = None
        try:
            async with asyncio.timeout(list_timeout_seconds):
                await scan_one(target_id)
        except Exception as exc:
            if len(ids) == 1:
                raise
            failure = _format_operation_error(client, exc, "ListLatestTweetsTimeline")
            _log.warning("Realtime List scan failed: list_id=%s error=%s", target_id, failure)
        list_results[str(target_id)] = {"discovered": discovered - before, "error": failure}
        _log.info("Realtime List scan result: list_id=%s discovered=%s success=%s",
                  target_id, discovered - before, failure is None)

    _log.info(
        "Realtime list discovery finished: discovered=%s new=%s skipped=%s",
        discovered,
        len(new_items),
        skipped_existing,
    )
    discovered_done, skipped_download, discovered_failed = await downloader.download_all(new_items)
    done = pending_done + discovered_done
    failed = pending_failed + discovered_failed
    new_or_retry = len(pending_items) + len(new_items)
    media_skipped = pending_skipped + skipped_existing + skipped_download
    _log.info(
        "Realtime list download finished: done=%s skipped=%s failed=%s",
        discovered_done,
        skipped_download,
        discovered_failed,
    )

    # List media is the latency-sensitive path. Drain it before scanning
    # individual artists so an unavailable UserMedia queue cannot delay pushes.
    discovered_pushed, discovered_push_failed = await _drain_bot_push_queue(
        db=db,
        notifier=notifier if len(ids) == 1 else None,
        include_videos=include_videos,
        push_backlog_minutes=push_backlog_minutes,
        source="list",
        push_since_at=since if until_at is not None else None,
        push_until_at=until_at,
        queue_limit=0 if until_at is not None else 200,
    )
    bot_pushed += discovered_pushed
    bot_push_failed += discovered_push_failed

    individual_artists = db.list_realtime_individual_artists()
    individual_errors: dict[str, str] = {}
    for artist in individual_artists:
        username = artist["username"]
        try:
            if until_at is None:
                result = await fetch_latest(
                    db=db,
                    client=client,
                    downloader=downloader,
                    username=username,
                    limit=individual_limit,
                    include_videos=include_videos,
                    stop_on_seen=True,
                )
            else:
                result = await fetch_media_range(
                    db=db,
                    client=client,
                    downloader=downloader,
                    username=username,
                    since=since,
                    until=until_at,
                    include_videos=include_videos,
                )
            discovered += result.discovered
            new_or_retry += result.new_or_retry
            skipped_existing += result.skipped_existing
            done += result.media_done
            media_skipped += result.media_skipped
            failed += result.media_failed
            matched_artists.add(username)
        except Exception as exc:
            individual_errors[username] = _format_operation_error(client, exc)
    if individual_artists:
        _log.info(
            "Realtime individual scan finished: artists=%s failed=%s",
            len(individual_artists),
            len(individual_errors),
        )

    individual_pushed, individual_push_failed = await _drain_bot_push_queue(
        db=db,
        notifier=notifier,
        include_videos=include_videos,
        push_backlog_minutes=push_backlog_minutes,
        source="list-individual",
        push_since_at=since if until_at is not None else None,
        push_until_at=until_at,
        queue_limit=0 if until_at is not None else 200,
    )
    bot_pushed += individual_pushed
    bot_push_failed += individual_push_failed
    for username in matched_artists:
        db.mark_artist_success(username)
    return RealtimeListResult(
        list_id=",".join(map(str, ids)),
        since_at=since.isoformat(),
        lookback_minutes=lookback_minutes,
        until_at=until_at.isoformat() if until_at else None,
        discovered=discovered,
        new_or_retry=new_or_retry,
        skipped_existing=skipped_existing,
        matched_artists=len(matched_artists),
        media_done=done,
        media_skipped=media_skipped,
        media_failed=failed,
        bot_pushed=bot_pushed,
        bot_push_failed=bot_push_failed,
        individual_artists=len(individual_artists),
        individual_failed=len(individual_errors),
        pending_selected=len(pending_items),
        pending_done=pending_done,
        pending_skipped=pending_skipped,
        pending_failed=pending_failed,
        errors=individual_errors,
        lists=list_results,
        list_failed=sum(entry["error"] is not None for entry in list_results.values()),
    )


async def fetch_media_range(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    username: str,
    since: datetime,
    until: datetime,
    include_videos: bool,
) -> FetchResult:
    """Download one artist's media in an inclusive time interval."""
    username = username.lstrip("@")
    try:
        canonical, user = await _resolve_identity(db, client, username)
        items = [
            item
            async for item in client.media_between(
                user.username,
                since=since,
                until=until,
                include_videos=include_videos,
                store_username=canonical,
            )
        ]
        new_items = []
        skipped_existing = 0
        for item in items:
            if db.media_exists_done(item.tweet_id, item.media_index):
                skipped_existing += 1
                continue
            db.add_pending_media(item)
            new_items.append(item)

        done, skipped_download, failed = await downloader.download_all(new_items)
        db.mark_artist_success(canonical)
        return FetchResult(
            username=canonical,
            discovered=len(items),
            new_or_retry=len(new_items),
            skipped_existing=skipped_existing,
            media_done=done,
            media_skipped=skipped_existing + skipped_download,
            media_failed=failed,
        )
    except Exception as exc:
        error = _format_operation_error(client, exc)
        error_type = classify_error(error)
        if error_type in HARD_ERROR_TYPES:
            db.record_generic_cooldown(queue="UserMedia", reason=error_type, minutes=15)
        db.mark_artist_error(username, error)
        raise


async def fetch_realtime_following(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    lookback_minutes: int,
    max_pages: int,
    include_videos: bool,
    notifier: BotNotifier | None = None,
    push_backlog_minutes: int = 1440,
) -> RealtimeFollowingResult:
    since = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
    pending_items, pending_done, pending_skipped, pending_failed = await _recover_pending_media(
        db=db,
        downloader=downloader,
        source="following",
    )
    bot_pushed = 0
    bot_push_failed = 0
    canonical_by_user_id = _enabled_artist_user_map(db)
    _log.info(
        "Realtime following scan started: since=%s artists=%s max_pages=%s include_videos=%s",
        since.isoformat(),
        len(canonical_by_user_id),
        max_pages,
        include_videos,
    )
    if not canonical_by_user_id:
        bot_pushed, bot_push_failed = await _drain_bot_push_queue(
            db=db,
            notifier=notifier,
            include_videos=include_videos,
            push_backlog_minutes=push_backlog_minutes,
            source="following",
        )
        return RealtimeFollowingResult(
            source="following",
            since_at=since.isoformat(),
            lookback_minutes=lookback_minutes,
            new_or_retry=len(pending_items),
            media_done=pending_done,
            media_skipped=pending_skipped,
            media_failed=pending_failed,
            bot_pushed=bot_pushed,
            bot_push_failed=bot_push_failed,
            pending_selected=len(pending_items),
            pending_done=pending_done,
            pending_skipped=pending_skipped,
            pending_failed=pending_failed,
        )

    discovered = 0
    skipped_existing = 0
    new_items = []
    seen_keys: set[tuple[str, int]] = {
        (item.tweet_id, item.media_index) for item in pending_items
    }
    matched_artists: set[str] = set()

    async for event in client.latest_following_media(
        since=since,
        max_pages=max_pages,
        include_videos=include_videos,
        canonical_by_user_id=canonical_by_user_id,
    ):
        item = event.item
        discovered += 1
        matched_artists.add(item.username)
        db.upsert_artist(
            item.username,
            event.user_id,
            event.display_name,
            current_username=event.live_username,
        )
        key = (item.tweet_id, item.media_index)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        if db.media_exists_done(item.tweet_id, item.media_index):
            skipped_existing += 1
            continue
        # The row may already exist as pending/failed from an earlier
        # interrupted pass; still hand it to the downloader so it cannot
        # stay stuck forever.
        db.add_pending_media(item)
        new_items.append(item)

    _log.info(
        "Realtime following discovery finished: discovered=%s new=%s skipped=%s",
        discovered,
        len(new_items),
        skipped_existing,
    )
    discovered_done, skipped_download, discovered_failed = await downloader.download_all(new_items)
    done = pending_done + discovered_done
    failed = pending_failed + discovered_failed
    _log.info(
        "Realtime following download finished: done=%s skipped=%s failed=%s",
        discovered_done,
        skipped_download,
        discovered_failed,
    )
    discovered_pushed, discovered_push_failed = await _drain_bot_push_queue(
        db=db,
        notifier=notifier,
        include_videos=include_videos,
        push_backlog_minutes=push_backlog_minutes,
        source="following",
    )
    bot_pushed += discovered_pushed
    bot_push_failed += discovered_push_failed
    for username in matched_artists:
        db.mark_artist_success(username)
    return RealtimeFollowingResult(
        source="following",
        since_at=since.isoformat(),
        lookback_minutes=lookback_minutes,
        discovered=discovered,
        new_or_retry=len(pending_items) + len(new_items),
        skipped_existing=skipped_existing,
        matched_artists=len(matched_artists),
        media_done=done,
        media_skipped=pending_skipped + skipped_existing + skipped_download,
        media_failed=failed,
        bot_pushed=bot_pushed,
        bot_push_failed=bot_push_failed,
        pending_selected=len(pending_items),
        pending_done=pending_done,
        pending_skipped=pending_skipped,
        pending_failed=pending_failed,
    )


def _enabled_artist_user_map(db: ArchiveDb) -> dict[str, str]:
    return db.enabled_artist_user_map()


def _schedule_status(result: WatchlistResult) -> str:
    if result.artists_failed or result.media_failed:
        return "partial" if result.artists_processed > 0 else "failed"
    return "success"


def _format_run_error(errors: dict[str, str]) -> str | None:
    if not errors:
        return None
    parts = [f"@{username}: {error}" for username, error in errors.items()]
    return "; ".join(parts)


async def schedule_run_once(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    limit: int,
    max_artists: int | None,
    include_videos: bool,
    delay_min: float,
    delay_max: float,
) -> ScheduleRunResult:
    run_id = db.create_run("scheduled_incremental")
    try:
        result = await fetch_watchlist(
            db=db,
            client=client,
            downloader=downloader,
            limit=limit,
            max_artists=max_artists,
            include_videos=include_videos,
            delay_min=delay_min,
            delay_max=delay_max,
            continue_on_error=True,
            stop_on_hard_error=True,
        )
        status = _schedule_status(result)
        db.finish_run(
            run_id,
            status=status,
            artists_processed=result.artists_processed,
            media_done=result.media_done,
            media_failed=result.media_failed,
            error=_format_run_error(result.errors),
        )
        return ScheduleRunResult(
            run_id=run_id,
            status=status,
            artists_total=result.artists_total,
            artists_processed=result.artists_processed,
            artists_failed=result.artists_failed,
            media_done=result.media_done,
            media_skipped=result.media_skipped,
            media_failed=result.media_failed,
            errors=result.errors,
        )
    except Exception as exc:
        error = f"{exc.__class__.__name__}: {exc}"
        db.finish_run(
            run_id,
            status="failed",
            artists_processed=0,
            media_done=0,
            media_failed=0,
            error=error,
        )
        raise


async def init_full(
    *,
    db: ArchiveDb,
    client,
    downloader: MediaDownloader,
    username: str,
    max_pages: int,
    max_tweets: int,
    include_videos: bool,
    delay_min: float,
    delay_max: float,
    restart: bool,
) -> FullInitResult:
    username = username.lstrip("@")
    canonical, user = await _resolve_identity(db, client, username)

    if restart:
        start_cursor = None
        pages_scanned = 0
        media_found = 0
    else:
        artist = db.get_artist(canonical)
        if (
            artist
            and artist["init_status"] == "completed"
            and not artist["init_last_cursor"]
            and int(artist["init_pages_scanned"] or 0) > 0
        ):
            return FullInitResult(
                username=canonical,
                status="completed",
                pages_scanned=int(artist["init_pages_scanned"] or 0),
                media_found=int(artist["init_media_found"] or 0),
                next_cursor=None,
                oldest_tweet_at=artist["oldest_known_tweet_at"],
            )
        start_cursor = artist["init_last_cursor"] if artist else None
        pages_scanned = int(artist["init_pages_scanned"] or 0) if artist else 0
        media_found = int(artist["init_media_found"] or 0) if artist else 0

    db.start_init_full(canonical, restart=restart)

    tweets_scanned = 0
    media_done = 0
    media_skipped = 0
    media_failed = 0
    next_cursor = start_cursor
    status = "paused"
    pages_this_run = 0
    seen_cursors = {start_cursor} if start_cursor else set()

    try:
        if max_pages > 0 and pages_scanned >= max_pages:
            db.finish_init_full(canonical, "paused")
            return FullInitResult(
                username=canonical,
                status="paused",
                pages_scanned=pages_scanned,
                tweets_scanned=0,
                media_found=media_found,
                next_cursor=start_cursor,
                oldest_tweet_at=db.get_artist(canonical)["oldest_known_tweet_at"],
            )

        async for page in client.media_pages(
            username=None,
            cursor=start_cursor,
            include_videos=include_videos,
            user_id=user.id_str,
            store_username=canonical,
        ):
            pages_this_run += 1
            page_new_items = []
            page_skipped = 0
            for item in page.items:
                if db.media_exists_done(item.tweet_id, item.media_index):
                    page_skipped += 1
                    continue
                db.add_pending_media(item)
                page_new_items.append(item)

            done, skipped_download, failed = await downloader.download_all(page_new_items)

            pages_scanned += 1
            tweets_scanned += page.tweet_count
            media_found += len(page.items)
            media_done += done
            media_skipped += page_skipped + skipped_download
            media_failed += failed
            page_next_cursor = page.next_cursor
            reached_terminal_page = False
            if not page_next_cursor:
                reached_terminal_page = getattr(page, "terminal", False)
            elif page_next_cursor in seen_cursors:
                reached_terminal_page = True
            elif page.tweet_count == 0 and not page.items:
                reached_terminal_page = True

            next_cursor = None if reached_terminal_page else page_next_cursor
            if page_next_cursor:
                seen_cursors.add(page_next_cursor)

            db.update_init_full_progress(
                canonical,
                cursor=next_cursor,
                pages_scanned=pages_scanned,
                media_found=media_found,
            )

            reached_max_pages = max_pages > 0 and pages_scanned >= max_pages
            reached_max_tweets = max_tweets > 0 and tweets_scanned >= max_tweets
            if reached_terminal_page:
                status = "completed"
                break
            if not next_cursor:
                status = "completed" if getattr(page, "terminal", False) else "cursor_lost"
                break
            if reached_max_pages or reached_max_tweets:
                status = "paused"
                break

            delay = random.uniform(delay_min, delay_max) if delay_max > 0 else 0
            if delay > 0:
                await asyncio.sleep(delay)
        else:
            # The saved cursor produced no further pages this run. Because the
            # client runs with raise_when_no_account=True, a genuinely empty
            # account pool would have raised (handled below as "failed") rather
            # than silently yielding nothing. So reaching here usually means X
            # returned no more data (end of timeline). Only call it "blocked" if
            # the UserMedia queue is actually rate-limited/locked right now;
            # otherwise treat it as completed so the cursor is cleared.
            if pages_this_run == 0 and start_cursor:
                status = "blocked" if _queue_is_blocked(client) else "completed"
            else:
                status = "paused" if next_cursor else "completed"

        blocked_error = (
            "No page was returned for the saved cursor and every UserMedia account is "
            "currently rate-limited/locked. Try again after the rate-limit window resets "
            "or add another account."
            if status == "blocked"
            else None
        )
        db.finish_init_full(canonical, status, blocked_error)
        artist_after = db.get_artist(canonical)
        return FullInitResult(
            username=canonical,
            status=status,
            pages_scanned=pages_scanned,
            tweets_scanned=tweets_scanned,
            media_found=media_found,
            media_done=media_done,
            media_skipped=media_skipped,
            media_failed=media_failed,
            next_cursor=next_cursor,
            oldest_tweet_at=artist_after["oldest_known_tweet_at"] if artist_after else None,
        )
    except Exception as exc:
        error = _format_operation_error(client, exc)
        error_type = classify_error(error)
        if error_type in HARD_ERROR_TYPES:
            db.record_generic_cooldown(queue="UserMedia", reason=error_type, minutes=15)
        db.finish_init_full(canonical, "failed", error)
        db.mark_artist_error(canonical, error)
        raise


async def retry_failed(
    *,
    db: ArchiveDb,
    downloader: MediaDownloader,
    username: str | None,
    limit: int,
    error_type: str | None,
    include_hard_failures: bool,
    respect_retry_schedule: bool = True,
) -> RetryFailedResult:
    items = db.list_retryable_media(
        username=username,
        limit=limit,
        error_type=error_type,
        include_hard_failures=include_hard_failures,
        respect_retry_schedule=respect_retry_schedule,
    )
    done, skipped, failed = await downloader.download_all(items)
    return RetryFailedResult(
        selected=len(items),
        media_done=done,
        media_skipped=skipped,
        media_failed=failed,
    )


async def retry_missing(
    *,
    db: ArchiveDb,
    downloader: MediaDownloader,
    username: str | None,
    limit: int,
) -> RetryFailedResult:
    items = db.list_missing_media_candidates(username=username, limit=limit)
    db.reset_missing_media_for_retry(items)
    done, skipped, failed = await downloader.download_all(items)
    return RetryFailedResult(
        selected=len(items),
        media_done=done,
        media_skipped=skipped,
        media_failed=failed,
    )
