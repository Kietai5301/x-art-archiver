from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from .media import MediaCandidate

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BotPushResult:
    attempted: int = 0
    pushed: int = 0
    failed: int = 0
    error: str | None = None
    delivered_keys: tuple[tuple[str, int], ...] = ()
    failed_keys: tuple[tuple[str, int], ...] = ()


class BotNotifier:
    def __init__(
        self,
        *,
        url: str,
        token: str | None = None,
        max_items: int = 12,
        timeout_seconds: int = 30,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = url
        self.token = token
        self.max_items = max(1, max_items)
        self.timeout_seconds = timeout_seconds
        self.transport = transport

    async def notify_media(
        self,
        items: list[MediaCandidate],
        *,
        local_paths: dict[tuple[str, int], str | Path] | None = None,
    ) -> BotPushResult:
        selected = items[: self.max_items]
        if not selected:
            return BotPushResult()
        payload = {
            "content": "",
            "items": [
                self._item_payload(
                    item,
                    local_path=(local_paths or {}).get((item.tweet_id, item.media_index)),
                )
                for item in selected
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as client:
                response = await client.post(self.url, json=payload, headers=headers)
                response.raise_for_status()
                data = response.json()
        except Exception as exc:  # noqa: BLE001 - notifier must not break fetching
            error = f"{exc.__class__.__name__}: {exc}"
            _log.warning("bot push failed: %s", error)
            return BotPushResult(attempted=len(selected), failed=len(selected), error=error)

        pushed = int(data.get("media_sent") or 0)
        failed = int(data.get("failed") or 0)
        selected_keys = {(item.tweet_id, item.media_index) for item in selected}
        has_key_results = any(
            name in data for name in ("succeeded_keys", "duplicate_keys", "failed_keys")
        )
        if has_key_results:
            delivered_keys = self._parse_keys(data.get("succeeded_keys"))
            delivered_keys += self._parse_keys(data.get("duplicate_keys"))
            failed_keys = self._parse_keys(data.get("failed_keys"))
            delivered_keys = tuple(dict.fromkeys(key for key in delivered_keys if key in selected_keys))
            failed_keys = tuple(dict.fromkeys(key for key in failed_keys if key in selected_keys))
        elif failed == 0 and pushed == len(selected):
            # Compatibility with older bot adapters that only return counters.
            delivered_keys = tuple((item.tweet_id, item.media_index) for item in selected)
            failed_keys = ()
        else:
            # A partial legacy result cannot identify which item succeeded.
            delivered_keys = ()
            failed_keys = tuple((item.tweet_id, item.media_index) for item in selected)
        return BotPushResult(
            attempted=len(selected),
            pushed=pushed,
            failed=failed,
            delivered_keys=delivered_keys,
            failed_keys=failed_keys,
        )

    @staticmethod
    def _parse_keys(values) -> tuple[tuple[str, int], ...]:
        parsed = []
        for value in values or []:
            try:
                tweet_id, media_index = str(value).rsplit(":", 1)
                parsed.append((tweet_id, int(media_index)))
            except (TypeError, ValueError):
                continue
        return tuple(parsed)

    def _content(self, items: list[MediaCandidate], *, total: int) -> str:
        artists = []
        for item in items:
            if item.username not in artists:
                artists.append(item.username)
        suffix = "" if total <= len(items) else f"\n本轮共 {total} 张，已推送前 {len(items)} 张。"
        lines = [f"X 画师更新：{len(items)} 张新图", "、".join(f"@{name}" for name in artists[:6])]
        return "\n".join(line for line in lines if line) + suffix

    def _item_payload(self, item: MediaCandidate, *, local_path: str | Path | None = None) -> dict:
        payload = {
            "type": "image" if item.media_type == "photo" else item.media_type,
            "content": f"@{item.username}\n{item.tweet_url}",
            "url": item.source_url or item.download_url,
            "source_url": item.source_url,
            "download_url": item.download_url,
            "tweet_url": item.tweet_url,
            "username": item.username,
            "tweet_id": item.tweet_id,
            "media_index": item.media_index,
        }
        if local_path:
            payload["local_path"] = str(local_path)
        return payload
