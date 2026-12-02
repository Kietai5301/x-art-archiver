from __future__ import annotations

import logging
import json
import re
import sqlite3
from contextlib import aclosing, closing
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import SimpleNamespace

from .media import MediaCandidate, original_image_url

_log = logging.getLogger(__name__)


def _patch_twscrape_module_pagination() -> None:
    """Teach twscrape's pagination end-detection about ``moduleItems``.

    X's UserMedia timeline returns the first page of media inside top-level
    ``entries`` (a TimelineTimelineModule), but every *continuation* page
    delivers its tweets via ``TimelineAddToModule.moduleItems`` instead. twscrape
    (<=0.18.1) only inspects ``entries`` / ``items_results`` in ``_gql_entries``,
    so every page after the first looks empty and ``_gql_items`` bails out after
    3 "empty" pages. The visible symptom is that a full historical scan only ever
    captures the first page no matter how many times you resume.

    This patch makes ``_gql_entries`` fall back to ``moduleItems`` when the
    standard containers are empty, so module-based timelines paginate to the end.
    It is idempotent and a no-op on twscrape builds that already handle this.
    """
    try:
        from twscrape.api import API
        from twscrape.utils import get_by_path
    except ImportError:  # pragma: no cover - environment dependent
        return

    original = getattr(API, "_gql_entries", None)
    if original is None or getattr(API, "_module_items_pagination_patched", False):
        return

    def _gql_entries_with_module_items(self, obj: dict) -> list:
        els = original(self, obj)
        if els:
            return els
        # Continuation pages of UserMedia (and other module timelines) carry
        # their items here rather than in top-level "entries".
        return get_by_path(obj, "moduleItems") or []

    API._gql_entries = _gql_entries_with_module_items
    API._module_items_pagination_patched = True


def _patch_twscrape_xclid_source_url() -> None:
    """Legacy fallback for twscrape <=0.18.1 x-client-transaction-id parsing.

    twscrape 0.19.0 includes the upstream parser for X's current ``x-web``
    bundles. Do not override it: the old local workaround only changed the
    source URL and would obscure upstream fixes. Keep the fallback for operators
    running an older editable checkout despite the project dependency pin.
    """
    try:
        import inspect

        from twscrape import xclid
    except ImportError:  # pragma: no cover - environment dependent
        return
    try:
        major, minor, *_ = (int(part) for part in version("twscrape").split(".")[:2])
    except (PackageNotFoundError, ValueError):  # pragma: no cover - editable/unknown version
        major, minor = 0, 0
    if (major, minor) >= (0, 19):
        return

    create = getattr(xclid.XClIdGen, "create", None)
    if create is None or getattr(xclid.XClIdGen, "_root_url_patched", False):
        return
    try:
        if "x.com/tesla" not in inspect.getsource(create):
            return
    except (OSError, TypeError):  # pragma: no cover - source unavailable
        return

    @staticmethod  # type: ignore[misc]
    async def _create_from_root() -> "xclid.XClIdGen":
        clt = xclid._make_client()
        try:
            text = await xclid.get_tw_page_text("https://x.com/", clt)
            soup = xclid.bs4.BeautifulSoup(text, "html.parser")
            vk_bytes, anim_key = await xclid.load_keys(soup, clt)
            return xclid.XClIdGen(vk_bytes, anim_key)
        finally:
            await clt.aclose()

    xclid.XClIdGen.create = _create_from_root
    xclid.XClIdGen._root_url_patched = True


@dataclass(frozen=True)
class MediaPage:
    items: list[MediaCandidate]
    next_cursor: str | None
    tweet_count: int
    terminal: bool = False


@dataclass(frozen=True)
class ListMediaEvent:
    item: MediaCandidate
    user_id: str
    live_username: str
    display_name: str | None


class TwitterMediaClient:
    def __init__(self, accounts_db: Path, proxy: str | None = None):
        try:
            from twscrape import API
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise RuntimeError("twscrape is not installed. Install x-art-archiver with pip.") from exc

        _patch_twscrape_module_pagination()
        _patch_twscrape_xclid_source_url()
        self._accounts_db = Path(accounts_db)
        self.api = API(str(accounts_db), proxy=proxy, raise_when_no_account=True)

    def queue_has_available_account(self, queue: str = "UserMedia") -> bool:
        """Read-only check: is at least one active account currently unlocked for ``queue``?

        Mirrors twscrape's own account-selection predicate without the lock
        side-effect of ``pool.get_for_queue``. Used to tell a genuine rate-limit
        block (all accounts locked) apart from "reached the end of the timeline"
        when a resume yields no further pages. On any error we assume an account
        is available so we never falsely report a block.
        """
        try:
            with closing(sqlite3.connect(self._accounts_db)) as conn:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM accounts
                    WHERE active = 1 AND (
                        locks IS NULL
                        OR json_extract(locks, '$."' || ? || '"') IS NULL
                        OR json_extract(locks, '$."' || ? || '"') < datetime('now')
                    )
                    """,
                    (queue, queue),
                ).fetchone()
            return bool(row and row[0] > 0)
        except sqlite3.Error:
            return True

    def queue_locks(self, queue: str | None = None) -> dict[str, str]:
        """Return active twscrape queue locks formatted in local China time.

        twscrape stores lock timestamps as naive UTC strings. Operators need the
        reset time in the local timezone, especially when a batch scan fails with
        ``NoAccountError`` and the raw exception does not include the lock data.
        """
        locks_by_queue: dict[str, list[datetime]] = {}
        try:
            with closing(sqlite3.connect(self._accounts_db)) as conn:
                rows = conn.execute("SELECT locks FROM accounts WHERE active = 1").fetchall()
        except sqlite3.Error:
            return {}

        now = datetime.now(timezone.utc)
        for (raw_locks,) in rows:
            if not raw_locks:
                continue
            try:
                locks = json.loads(raw_locks)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(locks, dict):
                continue
            for name, raw_until in locks.items():
                if queue is not None and name != queue:
                    continue
                if not isinstance(raw_until, str):
                    continue
                try:
                    until = datetime.strptime(raw_until, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if until > now:
                    locks_by_queue.setdefault(name, []).append(until)

        china_tz = timezone(timedelta(hours=8))
        return {
            name: min(values).astimezone(china_tz).strftime("%Y-%m-%d %H:%M:%S")
            for name, values in sorted(locks_by_queue.items())
            if values
        }

    async def resolve_user(self, username: str):
        try:
            user = await self.api.user_by_login(username.lstrip("@"))
        except Exception as exc:
            if exc.__class__.__name__ == "NoAccountError":
                raise RuntimeError(
                    "No active twscrape account is available. Import cookies into the accounts DB "
                    "and make sure TWSCRAPE_DB points to that file."
                ) from exc
            raise
        if user is None:
            raise RuntimeError(f"X user not found: {username}")
        return user

    async def resolve_user_by_id(self, user_id: str | int):
        """Resolve a user by the stable numeric id.

        X usernames (handles) can change, but the numeric id never does.
        twscrape 0.19 removed the UserByRestId helper because X no longer
        supports that endpoint, but timeline endpoints still accept a user id.
        Return a minimal user-like object for fetch paths that only need the id.
        """
        return SimpleNamespace(
            id=int(user_id),
            id_str=str(user_id),
            username=str(user_id),
            displayname=None,
        )

    async def _resolve(self, username: str | None, user_id: str | int | None):
        if user_id is not None:
            return await self.resolve_user_by_id(user_id)
        if username is None:
            raise ValueError("resolve requires a username or user_id")
        return await self.resolve_user(username)

    async def list_following(
        self,
        source_username: str | None = None,
        *,
        source_user_id: str | int | None = None,
        limit: int = -1,
    ) -> AsyncIterator[dict]:
        """Yield the accounts followed by ``source_username``.

        Each yielded dict carries enough profile data (bio, link list, media and
        status counts) to triage the account as a likely artist without any
        further per-account requests.
        """
        source = await self._resolve(source_username, source_user_id)
        async for user in self.api.following(source.id, limit=limit):
            links = [
                link.url
                for link in getattr(user, "descriptionLinks", []) or []
                if getattr(link, "url", None)
            ]
            yield {
                "user_id": user.id_str,
                "username": user.username,
                "display_name": user.displayname,
                "bio": getattr(user, "rawDescription", "") or "",
                "media_count": int(getattr(user, "mediaCount", 0) or 0),
                "followers_count": int(getattr(user, "followersCount", 0) or 0),
                "statuses_count": int(getattr(user, "statusesCount", 0) or 0),
                "links": links,
            }

    def _tweet_media_candidates(
        self,
        tweet,
        *,
        username: str,
        include_videos: bool,
    ) -> list[MediaCandidate]:
        candidates: list[MediaCandidate] = []
        index = 0
        nested_media_urls = _nested_media_urls(tweet)
        media = getattr(tweet, "media", None)
        if media is None:
            return []

        for photo in media.photos:
            if photo.url in nested_media_urls:
                continue
            index += 1
            candidates.append(
                MediaCandidate(
                    username=username,
                    tweet_id=tweet.id_str,
                    tweet_url=tweet.url,
                    tweet_created_at=tweet.date,
                    media_index=index,
                    media_type="photo",
                    source_url=photo.url,
                    download_url=original_image_url(photo.url),
                )
            )

        if not include_videos:
            return candidates

        for video in media.videos:
            if _video_media_key(video) in nested_media_urls:
                continue
            if not video.variants:
                continue
            index += 1
            variant = sorted(video.variants, key=lambda item: item.bitrate)[-1]
            candidates.append(
                MediaCandidate(
                    username=username,
                    tweet_id=tweet.id_str,
                    tweet_url=tweet.url,
                    tweet_created_at=tweet.date,
                    media_index=index,
                    media_type="video",
                    source_url=video.thumbnailUrl,
                    download_url=variant.url,
                )
            )

        for animated in media.animated:
            if _animated_media_key(animated) in nested_media_urls:
                continue
            index += 1
            candidates.append(
                MediaCandidate(
                    username=username,
                    tweet_id=tweet.id_str,
                    tweet_url=tweet.url,
                    tweet_created_at=tweet.date,
                    media_index=index,
                    media_type="animated_gif",
                    source_url=animated.thumbnailUrl,
                    download_url=animated.videoUrl,
                )
            )

        return candidates

    async def latest_media(
        self,
        username: str | None = None,
        limit: int = -1,
        include_videos: bool = False,
        stop_if_tweet_seen: Callable[[str, str], bool] | None = None,
        *,
        user_id: str | int | None = None,
        store_username: str | None = None,
    ) -> AsyncIterator[MediaCandidate]:
        user = await self._resolve(username, user_id)
        # Always attribute media to the caller-supplied canonical username (the
        # artist's stable key) rather than the current live handle, so a rename
        # does not split an artist's archive.
        normalized_username = store_username or user.username
        seen_tweets = 0

        async for tweet in self.api.user_media(user.id, limit=limit):
            if stop_if_tweet_seen is not None and stop_if_tweet_seen(normalized_username, tweet.id_str):
                break

            seen_tweets += 1
            if seen_tweets > limit:
                break

            for item in self._tweet_media_candidates(
                tweet,
                username=normalized_username,
                include_videos=include_videos,
            ):
                yield item

    async def media_between(
        self,
        username: str,
        *,
        since: datetime,
        until: datetime,
        include_videos: bool = False,
        store_username: str | None = None,
    ) -> AsyncIterator[MediaCandidate]:
        """Yield a user's media whose tweet time falls in an inclusive interval."""
        user = await self._resolve(username, None)
        normalized_username = store_username or user.username

        async for tweet in self.api.user_media(user.id, limit=-1):
            tweet_date = getattr(tweet, "date", None)
            if tweet_date is None:
                continue
            if tweet_date > until:
                continue
            if tweet_date < since:
                break
            for item in self._tweet_media_candidates(
                tweet,
                username=normalized_username,
                include_videos=include_videos,
            ):
                yield item

    async def latest_list_media(
        self,
        *,
        list_id: int,
        since: datetime,
        until: datetime | None = None,
        max_pages: int,
        include_videos: bool = False,
        canonical_by_user_id: dict[str, str],
    ) -> AsyncIterator[ListMediaEvent]:
        """Yield recent media from an X List latest timeline.

        The List timeline is used as a realtime discovery layer: it aggregates
        many artists into one feed, then this method filters it to project
        watchlist members by stable user id. Pure retweets are skipped; quote
        tweets keep only the List member's own attached media via
        ``_tweet_media_candidates``.
        """
        pages = 0
        top_level_tweets = 0
        in_window = 0
        watchlist_matched = 0
        seen_tweet_ids: set[str] = set()
        raw_pages = self.api.list_timeline_raw(int(list_id), limit=-1)
        async with aclosing(raw_pages) as responses:
            async for response in responses:
                pages += 1
                page_dates: list[datetime] = []
                for tweet in _parse_list_timeline_page(response):
                    tweet_id = str(getattr(tweet, "id_str", "") or getattr(tweet, "id", ""))
                    if not tweet_id or tweet_id in seen_tweet_ids:
                        continue
                    seen_tweet_ids.add(tweet_id)
                    top_level_tweets += 1

                    tweet_date = getattr(tweet, "date", None)
                    if tweet_date is None:
                        continue
                    page_dates.append(tweet_date)

                    user = getattr(tweet, "user", None)
                    if user is None:
                        continue
                    user_id = str(getattr(user, "id_str", "") or getattr(user, "id", ""))
                    canonical = canonical_by_user_id.get(user_id)
                    if not canonical:
                        continue
                    if tweet_date < since or (until is not None and tweet_date > until):
                        continue
                    in_window += 1
                    if getattr(tweet, "retweetedTweet", None) is not None:
                        continue
                    watchlist_matched += 1

                    for item in self._tweet_media_candidates(
                        tweet,
                        username=canonical,
                        include_videos=include_videos,
                    ):
                        yield ListMediaEvent(
                            item=item,
                            user_id=user_id,
                            live_username=getattr(user, "username", canonical),
                            display_name=getattr(user, "displayname", None),
                        )

                if max_pages > 0 and pages >= max_pages:
                    break
                # X can mix old quoted/retweeted objects into a recent response.
                # Only a complete top-level timeline page outside the window is
                # evidence that pagination has crossed the requested boundary.
                if page_dates and all(tweet_date < since for tweet_date in page_dates):
                    break

        _log.info(
            "list timeline scan: pages=%s top_level=%s in_window=%s watchlist_tweets=%s since=%s until=%s",
            pages,
            top_level_tweets,
            in_window,
            watchlist_matched,
            since.isoformat(),
            until.isoformat() if until else "-",
        )

    async def latest_following_media(
        self,
        *,
        since: datetime,
        max_pages: int,
        include_videos: bool = False,
        canonical_by_user_id: dict[str, str],
    ) -> AsyncIterator[ListMediaEvent]:
        """Yield recent media from accounts followed by the logged-in account.

        This uses X search's ``filter:follows`` operator as a stable aggregate
        discovery source. It is not the exact Home UI timeline, but it avoids
        issuing one request per artist and still limits processing to locally
        enabled watchlist artists by stable user id.
        """
        limit = max_pages * 20 if max_pages > 0 else -1
        # Push the time window down into the X query: without since_time the
        # search ranks by relevance/recency mix and a fresh tweet can sit
        # beyond the scanned pages or be crowded out by older results.
        query = (
            "filter:follows filter:media -filter:retweets"
            f" since_time:{int(since.timestamp())}"
        )
        scanned = 0
        in_window = 0
        watchlist_matched = 0
        async for tweet in self.api.search(query, limit=limit):
            scanned += 1
            if limit > 0 and scanned > limit:
                break
            if tweet.date < since:
                # since_time is advisory; X still mixes in older tweets.
                if limit > 0:
                    continue
                break
            in_window += 1
            if getattr(tweet, "retweetedTweet", None) is not None:
                continue
            user = getattr(tweet, "user", None)
            if user is None:
                continue
            user_id = str(getattr(user, "id_str", "") or getattr(user, "id", ""))
            canonical = canonical_by_user_id.get(user_id)
            if not canonical:
                continue
            watchlist_matched += 1

            for item in self._tweet_media_candidates(
                tweet,
                username=canonical,
                include_videos=include_videos,
            ):
                yield ListMediaEvent(
                    item=item,
                    user_id=user_id,
                    live_username=getattr(user, "username", canonical),
                    display_name=getattr(user, "displayname", None),
                )
        _log.info(
            "following search scan: raw=%s in_window=%s watchlist_tweets=%s since=%s",
            scanned,
            in_window,
            watchlist_matched,
            since.isoformat(),
        )

    async def media_pages(
        self,
        username: str | None = None,
        cursor: str | None = None,
        include_videos: bool = False,
        *,
        user_id: str | int | None = None,
        store_username: str | None = None,
    ) -> AsyncIterator[MediaPage]:
        try:
            from twscrape.models import parse_tweets
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise RuntimeError("twscrape models are not available") from exc

        if user_id is not None:
            user = SimpleNamespace(
                id=int(user_id),
                id_str=str(user_id),
                username=store_username or username or str(user_id),
            )
        else:
            user = await self._resolve(username, user_id)
        normalized_username = store_username or user.username
        kv = {"cursor": cursor} if cursor else None

        async with aclosing(self.api.user_media_raw(user.id, limit=-1, kv=kv)) as gen:
            async for response in gen:
                tweets = list(parse_tweets(response, -1))
                items: list[MediaCandidate] = []
                for tweet in tweets:
                    candidates = self._tweet_media_candidates(
                        tweet,
                        username=normalized_username,
                        include_videos=include_videos,
                    )
                    if not candidates:
                        continue
                    items.extend(candidates)

                next_cursor = _extract_bottom_cursor(response.json())
                yield MediaPage(
                    items=items,
                    next_cursor=next_cursor,
                    tweet_count=len(tweets),
                    terminal=False,
                )


def _extract_bottom_cursor(obj: dict) -> str | None:
    for current in _walk_dicts(obj):
        cursor_type = current.get("cursorType") or current.get("cursor_type")
        entry_id = str(current.get("entryId") or "")
        entry_type = current.get("entryType") or current.get("__typename") or current.get("type")
        value = current.get("value") or current.get("cursor")
        if value and (
            cursor_type == "Bottom"
            or entry_id.startswith("cursor-bottom")
            or (entry_type == "TimelineTimelineCursor" and cursor_type == "Bottom")
        ):
            return str(value)

    for current in _walk_dicts(obj):
        value = current.get("next_cursor") or current.get("nextCursor")
        if value:
            return str(value)
    return None


def _walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_dicts(value)


def _list_entry_tweet_result(entry: dict) -> dict:
    content = entry.get("content") or entry.get("item") or {}
    item_content = content.get("itemContent") or content.get("content", {}).get("itemContent") or {}
    result = (item_content.get("tweet_results") or item_content.get("tweetResult") or {}).get("result")
    if isinstance(result, dict) and isinstance(result.get("tweet"), dict):
        result = result["tweet"]
    return result if isinstance(result, dict) else {}


def _list_timeline_tweet_entries(obj: dict):
    """Yield only top-level List timeline tweet entries.

    twscrape's general parser recursively collects every ``Tweet`` object in a
    GraphQL response. For List timelines that also promotes quoted and retweeted
    context to standalone results, destroying the timeline's time ordering.
    X also groups a tweet and its direct replies into ``list-conversation``
    modules, whose immediate items are still top-level timeline results.
    """
    seen_ids: set[str] = set()
    for current in _walk_dicts(obj):
        entry_id = str(current.get("entryId", ""))
        if entry_id.startswith("tweet-"):
            candidates = [current]
        elif entry_id.startswith("list-conversation-"):
            content = current.get("content") or {}
            items = content.get("items") or []
            candidates = [item for item in items if isinstance(item, dict)]
        else:
            continue

        for candidate in candidates:
            result = _list_entry_tweet_result(candidate)
            tweet_id = str(result.get("rest_id", ""))
            if not tweet_id and candidate is current:
                suffix = entry_id.removeprefix("tweet-")
                tweet_id = suffix if suffix.isdigit() else ""
            if not tweet_id or tweet_id in seen_ids:
                continue
            seen_ids.add(tweet_id)
            yield tweet_id, candidate


def _filter_list_root_media(tweet, result: dict) -> None:
    legacy = result.get("legacy") or {}
    tweet_id = str(result.get("rest_id") or legacy.get("id_str") or "")
    own_status_ids = {tweet_id}
    own_status_ids.update(str(value) for value in (result.get("edit_control") or {}).get("edit_tweet_ids", []))
    author = (
        ((result.get("core") or {}).get("user_results") or {}).get("result")
        or (result.get("author_results") or {}).get("result")
        or {}
    )
    author_id = str(author.get("rest_id") or legacy.get("user_id_str") or "")
    is_retweet = any(
        source.get(key)
        for source in (legacy, result)
        for key in ("retweeted_status_id_str", "retweeted_status_result")
    )
    borrowed_media = False
    excluded_urls: set[str] = set()
    for container in ("entities", "extended_entities"):
        for item in (legacy.get(container) or {}).get("media", []):
            source_status = str(item.get("source_status_id_str") or "")
            source_user = str(item.get("source_user_id_str") or "")
            other_status = bool(source_status and source_status not in own_status_ids)
            other_user = bool(source_user and author_id and source_user != author_id)
            borrowed_media |= other_status or other_user
            # Same-author media reuse is not itself a retweet. Edited posts may
            # also point at one of their previous revision ids.
            if other_user or (other_status and not (source_user and source_user == author_id)):
                url = item.get("media_url_https") or item.get("media_url")
                if url:
                    excluded_urls.add(url)

    # List payloads can omit the entire retweeted_status_result object. Require
    # source metadata as well as RT text, so ordinary text alone is not blocked.
    text = legacy.get("full_text") or ""
    is_retweet |= borrowed_media and re.match(r"^RT @[A-Za-z0-9_]{1,15}:\s", text) is not None
    media = getattr(tweet, "media", None)
    if media is None:
        return
    # Keep the root tweet and timestamp: pagination still needs dates from
    # retweet-only pages to stop at the requested time boundary.
    media.photos[:] = [] if is_retweet else [p for p in media.photos if p.url not in excluded_urls]
    media.videos[:] = [] if is_retweet else [v for v in media.videos if _video_media_key(v) not in excluded_urls]
    media.animated[:] = [] if is_retweet else [a for a in media.animated if _animated_media_key(a) not in excluded_urls]


def _parse_list_timeline_page(response):
    """Parse List timeline roots without yielding nested quote/retweet tweets."""
    try:
        from twscrape.models import parse_tweet
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError("twscrape models are not available") from exc

    obj = response if isinstance(response, dict) else response.json()
    for tweet_id, entry in _list_timeline_tweet_entries(obj):
        tweet = parse_tweet(entry, int(tweet_id))
        if tweet is not None:
            _filter_list_root_media(tweet, _list_entry_tweet_result(entry))
            yield tweet


def _nested_media_urls(tweet) -> set[str]:
    urls: set[str] = set()
    for nested_name in ("quotedTweet", "retweetedTweet"):
        nested = getattr(tweet, nested_name, None)
        if nested is None:
            continue
        urls.update(_tweet_media_urls(nested))
    return urls


def _tweet_media_urls(tweet) -> set[str]:
    media = getattr(tweet, "media", None)
    if media is None:
        return set()

    urls = {photo.url for photo in getattr(media, "photos", [])}
    urls.update(_video_media_key(video) for video in getattr(media, "videos", []))
    urls.update(_animated_media_key(animated) for animated in getattr(media, "animated", []))
    return {url for url in urls if url}


def _video_media_key(video) -> str:
    return getattr(video, "thumbnailUrl", "") or _best_video_variant_url(video)


def _animated_media_key(animated) -> str:
    return getattr(animated, "thumbnailUrl", "") or getattr(animated, "videoUrl", "")


def _best_video_variant_url(video) -> str:
    variants = getattr(video, "variants", [])
    if not variants:
        return ""
    return sorted(variants, key=lambda item: item.bitrate)[-1].url
