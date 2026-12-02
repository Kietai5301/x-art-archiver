from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
from twscrape.http import NetworkError

from .config import AppConfig
from .twitter_client import _patch_twscrape_xclid_source_url
from .x_transaction import create_x_transaction

_log = logging.getLogger(__name__)

KNOWN_TRUE_FEATURES = {
    "responsive_web_profile_redirect_enabled",
    "rweb_tipjar_consumption_enabled",
    "responsive_web_graphql_timeline_navigation_enabled",
}
LIST_SCAN_MAX_SECONDS = 30 * 60
LIST_SCAN_NO_PROGRESS_LIMIT = 20
LIST_SCAN_DELAY_SECONDS = 0.3


@dataclass(frozen=True)
class ListMembershipResult:
    user_id: str
    username: str
    success: bool
    error: str | None = None


@dataclass(frozen=True)
class ListMemberSnapshot:
    list_id: str
    member_ids: frozenset[str]
    pages: int
    reported_count: int
    scanned_at: str
    complete: bool


def _build_features(switches: list[str]) -> dict[str, bool]:
    return {name: name in KNOWN_TRUE_FEATURES for name in switches}


def _parse_members_page(data: dict) -> tuple[set[str], str | None]:
    members: set[str] = set()
    bottom: str | None = None
    timeline = (
        ((data.get("data") or {}).get("list") or {}).get("members_timeline") or {}
    ).get("timeline") or {}
    for instruction in timeline.get("instructions") or []:
        for entry in instruction.get("entries") or []:
            entry_id = str(entry.get("entryId") or "")
            content = entry.get("content") or {}
            if entry_id.startswith("cursor-bottom"):
                bottom = content.get("value")
                continue
            if not entry_id.startswith("user-"):
                continue
            result = (
                ((content.get("itemContent") or {}).get("user_results") or {}).get("result") or {}
            )
            user_id = result.get("rest_id") or entry_id.removeprefix("user-")
            if user_id:
                members.add(str(user_id))
    return members, str(bottom) if bottom else None


class RealtimeListMembership:
    """Mutate and, where required, verify the configured X List membership."""

    def __init__(self, config: AppConfig, *, list_id: int | None = None):
        self.config = config
        self.list_id = list_id if list_id is not None else config.default_list_id
        self.progress_path = config.app_db.parent / "realtime_list_members.json"

    def _operation_meta(self, required: tuple[str, ...]) -> dict[str, dict]:
        try:
            data = json.loads(self.progress_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            raise RuntimeError("缺少有效的 List GraphQL 元数据，请先运行 List 同步预览") from exc
        query_ids = data.get("query_ids") or {}
        missing = [name for name in required if not (query_ids.get(name) or {}).get("queryId")]
        if missing:
            raise RuntimeError(f"缺少 List GraphQL 操作元数据: {', '.join(missing)}")
        return query_ids

    async def _create_client(self):
        from twscrape import API

        _patch_twscrape_xclid_source_url()
        api = API(str(self.config.twscrape_db), proxy=self.config.proxy)
        accounts = [account for account in await api.pool.get_all() if account.active]
        if not accounts:
            raise RuntimeError("没有可用的 twscrape 账号")
        account = accounts[0]
        client = account.make_client(proxy=self.config.proxy)
        try:
            transaction = await create_x_transaction(proxy=self.config.proxy, cookies=account.cookies)
        except BaseException:
            await client.aclose()
            raise
        return client, transaction

    @staticmethod
    def _set_transaction(client, transaction, method: str, operation: str, meta: dict) -> None:
        client.headers["x-client-transaction-id"] = transaction.calc(
            method,
            f"/i/api/graphql/{meta['queryId']}/{operation}",
        )

    async def _get_json_with_retry(
        self,
        client,
        transaction,
        meta: dict,
        operation: str,
        *,
        params: dict[str, str],
    ) -> dict:
        query_id = meta["queryId"]
        url = f"https://x.com/i/api/graphql/{query_id}/{operation}"
        for attempt in range(3):
            try:
                self._set_transaction(client, transaction, "GET", operation, meta)
                response = await client.get(url, params=params)
            except (httpx.TransportError, NetworkError, TimeoutError):
                if attempt == 2:
                    raise
                await asyncio.sleep(2**attempt)
                continue

            if response.status_code == 200:
                if not response.headers.get("content-type", "").startswith("application/json"):
                    raise RuntimeError(f"{operation} 返回了非 JSON 响应")
                return response.json()
            if response.status_code == 429:
                reset = response.headers.get("x-rate-limit-reset") or "unknown"
                raise RuntimeError(f"{operation} 额度受限，reset={reset}")
            if response.status_code >= 500 and attempt < 2:
                await asyncio.sleep(2**attempt)
                continue
            raise RuntimeError(f"{operation} HTTP {response.status_code}")
        raise RuntimeError(f"{operation} 请求重试耗尽")

    async def list_member_snapshot(
        self,
        progress: Callable[[int, int, int], None] | None = None,
        *,
        stop_when_found: set[str] | None = None,
    ) -> ListMemberSnapshot:
        """Read List members, optionally stopping after every target is found."""
        if not self.list_id:
            raise RuntimeError("未配置 REALTIME_LIST_ID")

        client = None
        try:
            metadata = self._operation_meta(("ListMembers", "ListByRestId"))
            client, transaction = await self._create_client()
            list_id = str(self.list_id)
            count_meta = metadata["ListByRestId"]

            async def read_member_count() -> int:
                params = {
                    "variables": json.dumps({"listId": list_id}),
                    "features": json.dumps(_build_features(count_meta.get("featureSwitches") or [])),
                }
                toggles = {name: False for name in (count_meta.get("fieldToggles") or [])}
                if toggles:
                    params["fieldToggles"] = json.dumps(toggles)
                data = await self._get_json_with_retry(
                    client,
                    transaction,
                    count_meta,
                    "ListByRestId",
                    params=params,
                )
                raw_count = ((data.get("data") or {}).get("list") or {}).get("member_count")
                if raw_count is None:
                    raise RuntimeError("ListByRestId 未返回 member_count，无法证明扫描完整")
                return int(raw_count)

            expected_count = await read_member_count()
            target_ids = {str(user_id) for user_id in (stop_when_found or set())}
            members_meta = metadata["ListMembers"]
            features = _build_features(members_meta.get("featureSwitches") or [])
            field_toggles = {name: False for name in (members_meta.get("fieldToggles") or [])}
            member_ids: set[str] = set()
            cursor: str | None = None
            seen_cursors: set[str] = set()
            pages = 0
            no_progress_pages = 0
            started_at = time.monotonic()

            while len(member_ids) < expected_count and not (target_ids and target_ids <= member_ids):
                if time.monotonic() - started_at > LIST_SCAN_MAX_SECONDS:
                    raise RuntimeError(
                        f"ListMembers 扫描超过 30 分钟：已读取 {len(member_ids)}/{expected_count} 个成员"
                    )
                variables: dict[str, object] = {"listId": list_id, "count": 100}
                if cursor:
                    variables["cursor"] = cursor
                params: dict[str, str] = {
                    "variables": json.dumps(variables),
                    "features": json.dumps(features),
                }
                if field_toggles:
                    params["fieldToggles"] = json.dumps(field_toggles)
                data = await self._get_json_with_retry(
                    client,
                    transaction,
                    members_meta,
                    "ListMembers",
                    params=params,
                )
                page, bottom = _parse_members_page(data)
                before = len(member_ids)
                member_ids.update(page)
                pages += 1
                if progress is not None:
                    progress(pages, len(member_ids), expected_count)
                if len(member_ids) >= expected_count:
                    break
                if not bottom:
                    raise RuntimeError(
                        f"ListMembers 提前结束：仅读取 {len(member_ids)}/{expected_count} 个成员"
                    )
                if bottom in seen_cursors:
                    raise RuntimeError(
                        f"ListMembers cursor 循环：仅读取 {len(member_ids)}/{expected_count} 个成员"
                    )
                seen_cursors.add(bottom)
                cursor = bottom
                if len(member_ids) == before:
                    no_progress_pages += 1
                    if no_progress_pages >= LIST_SCAN_NO_PROGRESS_LIMIT:
                        raise RuntimeError(
                            f"ListMembers 连续 {no_progress_pages} 页没有新增成员："
                            f"已读取 {len(member_ids)}/{expected_count} 个"
                        )
                else:
                    no_progress_pages = 0
                await asyncio.sleep(LIST_SCAN_DELAY_SECONDS)

            reported_count = await read_member_count()
            complete = len(member_ids) >= expected_count
            if complete and reported_count != expected_count:
                raise RuntimeError(
                    f"List 扫描期间成员数发生变化：开始 {expected_count}，结束 {reported_count}，请重新对账"
                )
            if complete and reported_count != len(member_ids):
                raise RuntimeError(
                    f"List 完整性校验失败：扫描到 {len(member_ids)} 个，X 报告 {reported_count} 个"
                )
            if not complete and not (target_ids and target_ids <= member_ids):
                raise RuntimeError("List 目标扫描提前结束，但仍有候选未找到")

            return ListMemberSnapshot(
                list_id=list_id,
                member_ids=frozenset(member_ids),
                pages=pages,
                reported_count=reported_count,
                scanned_at=datetime.now(timezone.utc).isoformat(),
                complete=complete,
            )
        finally:
            if client is not None:
                await client.aclose()

    async def _post_mutation_once(
        self,
        client,
        transaction,
        meta: dict,
        operation: str,
        list_id: str,
        user_id: str,
    ) -> str | None:
        query_id = meta["queryId"]
        features = _build_features(meta.get("featureSwitches") or [])
        field_toggles = {name: False for name in (meta.get("fieldToggles") or [])}
        for _ in range(4):
            body = {
                "variables": {"listId": list_id, "userId": user_id},
                "features": features,
                "queryId": query_id,
            }
            if field_toggles:
                body["fieldToggles"] = field_toggles
            self._set_transaction(client, transaction, "POST", operation, meta)
            response = await client.post(
                f"https://x.com/i/api/graphql/{query_id}/{operation}",
                json=body,
            )
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            null_features: list[str] = []
            for error in data.get("errors") or []:
                matches = re.findall(
                    r"The following features cannot be null: ([\w, ]+)",
                    error.get("message", ""),
                )
                if matches:
                    null_features.extend(item.strip() for item in matches[0].split(","))
            if null_features:
                for name in null_features:
                    features[name] = False
                continue
            messages = "; ".join(error.get("message", "") for error in data.get("errors") or [])
            if response.status_code == 200:
                if operation == "ListRemoveMember" and not data.get("data"):
                    if messages:
                        return messages
                    return f"{operation} returned no JSON result"
                # X can return serialization errors even when the mutation lands.
                # Membership verification below is authoritative.
                return messages or None
            if response.status_code == 429:
                reset = response.headers.get("x-rate-limit-reset")
                return f"{operation} 额度受限，reset={reset or 'unknown'}"
            return messages or f"{operation} HTTP {response.status_code}"
        return f"{operation} 缺少必要 feature switches"

    async def _post_mutation(
        self,
        client,
        transaction,
        meta: dict,
        operation: str,
        list_id: str,
        user_id: str,
    ) -> str | None:
        for attempt in range(3):
            try:
                return await self._post_mutation_once(
                    client,
                    transaction,
                    meta,
                    operation,
                    list_id,
                    user_id,
                )
            except (httpx.TransportError, TimeoutError) as exc:
                if attempt == 2:
                    return f"{exc.__class__.__name__}: {exc}"
                await asyncio.sleep(2**attempt)
        return "加入 X List 请求重试耗尽"

    async def _verified_members(
        self,
        client,
        transaction,
        meta: dict,
        list_id: str,
        targets: set[str],
        *,
        stop_when_all_found: bool = True,
    ) -> set[str]:
        query_id = meta["queryId"]
        features = _build_features(meta.get("featureSwitches") or [])
        field_toggles = {name: False for name in (meta.get("fieldToggles") or [])}
        found: set[str] = set()
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(200):
            variables: dict[str, object] = {"listId": list_id, "count": 100}
            if cursor:
                variables["cursor"] = cursor
            params: dict[str, str] = {
                "variables": json.dumps(variables),
                "features": json.dumps(features),
            }
            if field_toggles:
                params["fieldToggles"] = json.dumps(field_toggles)
            self._set_transaction(client, transaction, "GET", "ListMembers", meta)
            response = await client.get(
                f"https://x.com/i/api/graphql/{query_id}/ListMembers",
                params=params,
            )
            if response.status_code != 200:
                raise RuntimeError(f"ListMembers HTTP {response.status_code}")
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            page, bottom = _parse_members_page(data)
            found.update(page & targets)
            if (stop_when_all_found and found == targets) or not bottom or bottom in seen_cursors:
                break
            seen_cursors.add(bottom)
            cursor = bottom
        return found

    async def add_members(self, artists: dict[str, str]) -> dict[str, ListMembershipResult]:
        normalized = {str(user_id): username.lstrip("@") for user_id, username in artists.items()}
        if not normalized:
            return {}
        if not self.list_id:
            error = "未配置 REALTIME_LIST_ID"
            return {
                user_id: ListMembershipResult(user_id, username, False, error)
                for user_id, username in normalized.items()
            }

        mutation_errors: dict[str, str | None] = {}
        client = None
        try:
            metadata = self._operation_meta(("ListAddMember", "ListMembers"))
            client, transaction = await self._create_client()
            list_id = str(self.list_id)
            for user_id in normalized:
                try:
                    mutation_errors[user_id] = await self._post_mutation(
                        client,
                        transaction,
                        metadata["ListAddMember"],
                        "ListAddMember",
                        list_id,
                        user_id,
                    )
                except Exception as exc:
                    mutation_errors[user_id] = f"{exc.__class__.__name__}: {exc}"
            verified = await self._verified_members(
                client,
                transaction,
                metadata["ListMembers"],
                list_id,
                set(normalized),
            )
        except Exception as exc:
            error = f"{exc.__class__.__name__}: {exc}"
            _log.warning("Automatic List membership failed: %s", error)
            return {
                user_id: ListMembershipResult(user_id, username, False, error)
                for user_id, username in normalized.items()
            }
        finally:
            if client is not None:
                await client.aclose()

        results: dict[str, ListMembershipResult] = {}
        for user_id, username in normalized.items():
            success = user_id in verified
            error = None
            if not success:
                error = mutation_errors.get(user_id) or "X List 未确认该成员，可能受账号设置或添加额度限制"
            results[user_id] = ListMembershipResult(user_id, username, success, error)
        return results

    async def submit_members(self, artists: dict[str, str]) -> dict[str, ListMembershipResult]:
        """Submit ListAddMember mutations without reading the List timeline.

        A successful result only means X accepted the HTTP request. The caller
        must not treat it as verified membership; candidate adoption is an
        explicit manual confirmation step.
        """
        normalized = {str(user_id): username.lstrip("@") for user_id, username in artists.items()}
        if not normalized:
            return {}
        if not self.list_id:
            error = "未配置 REALTIME_LIST_ID"
            return {
                user_id: ListMembershipResult(user_id, username, False, error)
                for user_id, username in normalized.items()
            }

        client = None
        results: dict[str, ListMembershipResult] = {}
        try:
            metadata = self._operation_meta(("ListAddMember",))
            client, transaction = await self._create_client()
            list_id = str(self.list_id)
            for user_id, username in normalized.items():
                try:
                    error = await self._post_mutation(
                        client,
                        transaction,
                        metadata["ListAddMember"],
                        "ListAddMember",
                        list_id,
                        user_id,
                    )
                except Exception as exc:
                    error = f"{exc.__class__.__name__}: {exc}"
                results[user_id] = ListMembershipResult(
                    user_id=user_id,
                    username=username,
                    success=error is None,
                    error=error,
                )
        except Exception as exc:
            error = f"{exc.__class__.__name__}: {exc}"
            _log.warning("List member submission failed: %s", error)
            return {
                user_id: ListMembershipResult(user_id, username, False, error)
                for user_id, username in normalized.items()
            }
        finally:
            if client is not None:
                await client.aclose()

        return results

    async def remove_members(self, artists: dict[str, str], *, verify: bool = True) -> dict[str, ListMembershipResult]:
        normalized = {str(user_id): username.lstrip("@") for user_id, username in artists.items()}
        if not normalized:
            return {}
        if not self.list_id:
            error = "未配置 REALTIME_LIST_ID"
            return {
                user_id: ListMembershipResult(user_id, username, False, error)
                for user_id, username in normalized.items()
            }

        mutation_errors: dict[str, str | None] = {}
        client = None
        try:
            metadata = self._operation_meta(("ListRemoveMember", "ListMembers") if verify else ("ListRemoveMember",))
            client, transaction = await self._create_client()
            list_id = str(self.list_id)
            for user_id in normalized:
                mutation_errors[user_id] = await self._post_mutation(
                    client,
                    transaction,
                    metadata["ListRemoveMember"],
                    "ListRemoveMember",
                    list_id,
                    user_id,
                )
            if not verify:
                return {
                    user_id: ListMembershipResult(user_id, username, not mutation_errors[user_id], mutation_errors[user_id])
                    for user_id, username in normalized.items()
                }
            still_present = await self._verified_members(
                client,
                transaction,
                metadata["ListMembers"],
                list_id,
                set(normalized),
                stop_when_all_found=False,
            )
        except Exception as exc:
            error = f"{exc.__class__.__name__}: {exc}"
            _log.warning("Automatic List member removal failed: %s", error)
            return {
                user_id: ListMembershipResult(user_id, username, False, error)
                for user_id, username in normalized.items()
            }
        finally:
            if client is not None:
                await client.aclose()

        results: dict[str, ListMembershipResult] = {}
        for user_id, username in normalized.items():
            success = user_id not in still_present
            error = None
            if not success:
                error = mutation_errors.get(user_id) or "X List 仍包含该成员"
            results[user_id] = ListMembershipResult(user_id, username, success, error)
        return results
