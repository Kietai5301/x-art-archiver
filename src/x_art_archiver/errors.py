from __future__ import annotations

from datetime import datetime, timedelta, timezone


HARD_ERROR_TYPES = {"x_auth", "x_rate_limit"}


def classify_error(message: str, http_status: int | None = None) -> str:
    text = message.lower()
    if http_status in {401, 403}:
        return "x_auth"
    if http_status == 429:
        return "x_rate_limit"
    if http_status == 404:
        return "x_not_found"
    if http_status is not None:
        return "cdn_http"
    if "permission" in text or "winerror 5" in text or "file" in text or "oserror" in text:
        return "filesystem"
    if "timeout" in text or "connect" in text or "network" in text or "proxy" in text:
        return "network"
    if "no active twscrape account" in text or "no account available" in text:
        return "x_rate_limit"
    if "could not authenticate" in text or "authorization" in text or "access control" in text:
        return "x_auth"
    return "unknown"


def next_retry_at(retry_count: int, error_type: str) -> str | None:
    if error_type in HARD_ERROR_TYPES:
        return None

    delays = [
        timedelta(minutes=10),
        timedelta(hours=1),
        timedelta(hours=6),
        timedelta(hours=24),
    ]
    index = min(max(retry_count - 1, 0), len(delays) - 1)
    return (datetime.now(timezone.utc) + delays[index]).isoformat()
