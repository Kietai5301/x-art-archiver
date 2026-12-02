"""以本地数据库为准，双向同步 X 私有 List 成员。

同步规则：

1. 数据库中 ``artists.enabled = 1`` 且具有有效 ``user_id`` 的画师是期望集合。
2. 期望集合中不存在于 List 的账号需要添加。
3. List 中不存在于期望集合的账号需要移除，包括已删除和已禁用画师。
4. 默认仅输出差异；只有同时提供 ``--execute`` 和匹配的
   ``--confirm-list-id`` 才会修改 X。
5. 执行后重新读取 List 实际成员进行验证，不信任单次 mutation 响应。

示例：

    python scripts/sync_realtime_list.py --list-id 123
    python scripts/sync_realtime_list.py --list-id 123 --execute --confirm-list-id 123
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(SCRIPT_DIR))

from build_realtime_list import (  # noqa: E402
    OPS,
    _build_features,
    _discover_query_ids,
    _graphql_post,
    _load_progress,
    _member_count,
    _save_progress,
    _sleep_for_rate_limit,
)
from x_art_archiver.config import AppConfig  # noqa: E402
from x_art_archiver.db import ArchiveDb  # noqa: E402
from x_art_archiver.twitter_client import _patch_twscrape_xclid_source_url  # noqa: E402
from x_art_archiver.x_transaction import create_x_transaction  # noqa: E402

SYNC_OPS = (*OPS, "ListRemoveMember")


@dataclass(frozen=True)
class ArtistRef:
    username: str
    user_id: str


@dataclass(frozen=True)
class ListSyncPlan:
    add: tuple[ArtistRef, ...]
    remove: tuple[ArtistRef, ...]
    unchanged: int


def load_enabled_artists(db_path: Path) -> dict[str, ArtistRef]:
    """读取同步目标；数据库中的启用画师是唯一真实来源。"""
    rows = ArchiveDb(db_path).enabled_artist_user_map()
    return {
        str(user_id): ArtistRef(username=str(username), user_id=str(user_id))
        for user_id, username in rows.items()
    }


def build_sync_plan(
    desired: dict[str, ArtistRef],
    actual: dict[str, ArtistRef],
) -> ListSyncPlan:
    desired_ids = set(desired)
    actual_ids = set(actual)
    add = tuple(sorted((desired[user_id] for user_id in desired_ids - actual_ids), key=lambda x: x.username.lower()))
    remove = tuple(sorted((actual[user_id] for user_id in actual_ids - desired_ids), key=lambda x: x.username.lower()))
    return ListSyncPlan(add=add, remove=remove, unchanged=len(desired_ids & actual_ids))


def clear_resolved_pending_removals(
    db: ArchiveDb,
    *,
    list_id: str,
    actual: dict[str, ArtistRef],
) -> int:
    cleared = 0
    for pending in db.list_pending_list_operations(operation="remove", list_id=list_id):
        user_id = str(pending["user_id"])
        if user_id not in actual and db.clear_pending_list_operation(
            operation="remove",
            list_id=list_id,
            user_id=user_id,
        ):
            cleared += 1
    return cleared


def _parse_member_profiles_page(data: dict) -> tuple[dict[str, ArtistRef], str | None]:
    members: dict[str, ArtistRef] = {}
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
            if not user_id:
                continue
            legacy = result.get("legacy") or {}
            core = result.get("core") or {}
            username = (
                legacy.get("screen_name")
                or core.get("screen_name")
                or result.get("screen_name")
                or f"user-{user_id}"
            )
            members[str(user_id)] = ArtistRef(username=str(username), user_id=str(user_id))
    return members, bottom


async def fetch_list_member_profiles(client, op_meta: dict, list_id: str, set_tx) -> dict[str, ArtistRef]:
    """完整读取 List 实际成员及用户名，用于差异预览和最终验证。"""
    query_id = op_meta["queryId"]
    features = _build_features(op_meta.get("featureSwitches") or [])
    members: dict[str, ArtistRef] = {}
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(200):
        variables = {"listId": str(list_id), "count": 100}
        if cursor:
            variables["cursor"] = cursor
        params = {"variables": json.dumps(variables), "features": json.dumps(features)}
        set_tx("GET", "ListMembers", op_meta)
        response = await client.get(
            f"https://x.com/i/api/graphql/{query_id}/ListMembers",
            params=params,
        )
        if await _sleep_for_rate_limit(response):
            continue
        if response.status_code != 200:
            raise RuntimeError(f"ListMembers HTTP {response.status_code}")
        data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        page, bottom = _parse_member_profiles_page(data)
        before = len(members)
        members.update(page)
        if not bottom or bottom in seen_cursors or len(members) == before:
            break
        seen_cursors.add(bottom)
        cursor = str(bottom)
        await asyncio.sleep(0.5)
    return members


def print_plan(plan: ListSyncPlan, *, desired_count: int, actual_count: int) -> None:
    print(f"数据库启用画师: {desired_count}")
    print(f"List 实际成员: {actual_count}")
    print(f"保持不变: {plan.unchanged}")
    print(f"需要添加: {len(plan.add)}")
    for item in plan.add:
        print(f"  + @{item.username} / {item.user_id}")
    print(f"需要移除: {len(plan.remove)}")
    for item in plan.remove:
        print(f"  - @{item.username} / {item.user_id}")


async def _create_client(config: AppConfig, account: str | None):
    from twscrape import API

    api = API(str(config.twscrape_db), proxy=config.proxy)
    accounts = [
        item
        for item in await api.pool.get_all()
        if item.active and (account is None or item.username == account)
    ]
    if not accounts:
        raise RuntimeError("没有可用的 twscrape 账号")
    client = accounts[0].make_client(proxy=config.proxy)
    try:
        transaction = await create_x_transaction(
            proxy=config.proxy, cookies=accounts[0].cookies, attempts=6, retry_delay=2,
        )
    except BaseException:
        await client.aclose()
        raise
    return accounts[0], client, transaction


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-id", type=int, default=None, help="目标 X List ID；默认读取 REALTIME_LIST_ID 或同步状态")
    parser.add_argument("--account", default=None, help="使用指定 twscrape 账号；默认第一个活动账号")
    parser.add_argument("--execute", action="store_true", help="实际执行增删；不提供时只显示差异")
    parser.add_argument("--confirm-list-id", type=int, default=None, help="执行时必须再次填写完全相同的 List ID")
    parser.add_argument("--limit", type=int, default=0, help="本次最多执行的变更数；0 表示全部")
    parser.add_argument("--delay", type=float, default=2.0, help="每次变更后的基础等待秒数")
    parser.add_argument("--refresh-queryids", action="store_true", help="强制重新解析 X GraphQL queryId")
    args = parser.parse_args()

    if args.limit < 0:
        parser.error("--limit 不能小于 0")
    if args.delay < 0:
        parser.error("--delay 不能小于 0")

    _patch_twscrape_xclid_source_url()
    config = AppConfig.from_env()
    progress = _load_progress()
    list_id = args.list_id or config.realtime_list_id or progress.get("list_id")
    if not list_id:
        parser.error("需要 --list-id、REALTIME_LIST_ID 或已有同步状态中的 List ID")
    list_id = str(list_id)
    if args.execute and str(args.confirm_list_id or "") != list_id:
        parser.error("执行同步时，--confirm-list-id 必须与目标 List ID 完全一致")

    desired = load_enabled_artists(config.app_db)
    if not desired:
        raise RuntimeError("数据库中没有启用且具有 user_id 的画师；为防止清空 List，已拒绝继续")

    account, client, transaction = await _create_client(config, args.account)

    def set_tx(method: str, operation: str, op_meta: dict) -> None:
        client.headers["x-client-transaction-id"] = transaction.calc(
            method,
            f"/i/api/graphql/{op_meta['queryId']}/{operation}",
        )

    query_ids = progress.get("query_ids") or {}
    required_ops = SYNC_OPS if args.execute else ("ListMembers", "ListByRestId")
    if args.refresh_queryids or not all(isinstance(query_ids.get(op), dict) for op in required_ops):
        discovered = await _discover_query_ids(progress, required_ops)
        query_ids = {**query_ids, **discovered}
        progress["query_ids"] = query_ids
    progress["list_id"] = list_id
    _save_progress(progress)

    try:
        print(f"使用账号: @{account.username}")
        print(f"目标 List: {list_id}")
        actual = await fetch_list_member_profiles(client, query_ids["ListMembers"], list_id, set_tx)
        reported_count = await _member_count(client, query_ids["ListByRestId"], list_id, set_tx)
        if reported_count is not None and reported_count != len(actual):
            message = f"ListMembers 读取到 {len(actual)} 个，但 List 报告 {reported_count} 个成员"
            if args.execute:
                raise RuntimeError(f"{message}；为防止误删除，已拒绝执行")
            print(f"警告: {message}；预览可能不完整，禁止据此执行删除。")
        plan = build_sync_plan(desired, actual)
        print_plan(plan, desired_count=len(desired), actual_count=len(actual))
        if not args.execute:
            print("\n当前为预览模式，没有修改 X。")
            return 0

        changes = [
            ("ListRemoveMember", item)
            for item in plan.remove
        ] + [
            ("ListAddMember", item)
            for item in plan.add
        ]
        if args.limit:
            changes = changes[: args.limit]
        print(f"\n开始执行 {len(changes)} 项变更。")
        for index, (operation, item) in enumerate(changes, start=1):
            set_tx("POST", operation, query_ids[operation])
            status, data = await _graphql_post(
                client,
                query_ids[operation],
                operation,
                {"listId": list_id, "userId": item.user_id},
            )
            marker = "-" if operation == "ListRemoveMember" else "+"
            if status == 200:
                print(f"  {marker} @{item.username} / {item.user_id} ({index}/{len(changes)})")
            else:
                messages = "; ".join(error.get("message", "") for error in data.get("errors") or [])
                print(f"  ! @{item.username} / {item.user_id}: HTTP {status} {messages[:160]}")
            await asyncio.sleep(args.delay + random.uniform(0, 0.5))

        print("\n重新读取 List 验证实际结果……")
        verified = await fetch_list_member_profiles(client, query_ids["ListMembers"], list_id, set_tx)
        clear_resolved_pending_removals(
            ArchiveDb(config.app_db),
            list_id=list_id,
            actual=verified,
        )
        remaining = build_sync_plan(desired, verified)
        print_plan(remaining, desired_count=len(desired), actual_count=len(verified))
        if not remaining.add and not remaining.remove:
            print("同步完成，List 与数据库一致。")
            return 0
        print("仍有差异；可稍后重新运行脚本继续同步。")
        return 2
    finally:
        await client.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
