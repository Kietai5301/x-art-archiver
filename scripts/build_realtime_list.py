"""Build/sync a private X List from the local enabled-artist watchlist.

Why: ``filter:follows`` search silently omits search-deindexed (shadowbanned)
artists, so the search-based realtime pipeline can never see them. An X List
timeline has no such blind spot. This script bulk-adds every enabled artist
(by stable user_id, already curated in app.db) to a private List owned by the
twscrape account, so ``realtime-list watch`` can replace the search source.

Authoritative by design: X's GraphQL responses for List mutations carry a
misleading ``default_banner_media_results`` serialization error (and a stray
authorization error on a list field) even when the member was added fine. So
this script never trusts the mutation response — it pulls the List's *actual*
members via ListMembers each run and treats that as truth. Anything still
missing is (re)attempted.

Low-reputation accounts hit an anti-abuse cap (~120 members) after which adds
return HTTP 200 but are silently dropped. The script detects this by polling
the authoritative ``member_count`` every 15 attempts: a full window with zero
growth means the cap is active, so it stops cleanly without marking anyone
failed. Wait for the cap to lift (hours/days) and re-run to continue filling.

Usage:
    python scripts/build_realtime_list.py --create "art-watchlist"   # 首次：创建并填充
    python scripts/build_realtime_list.py --list-id 1234567890       # 已有 List：续传/同步

Resumable: progress (list_id, queryIds, skip/attempt bookkeeping) lives in
data/realtime_list_members.json. Re-run any time; handles 429 by sleeping
until the rate-limit window resets.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from x_art_archiver.config import AppConfig  # noqa: E402
from x_art_archiver.db import ArchiveDb  # noqa: E402
from x_art_archiver.twitter_client import _patch_twscrape_xclid_source_url  # noqa: E402
from x_art_archiver.x_transaction import create_x_transaction  # noqa: E402

PROGRESS_PATH = ROOT / "data" / "realtime_list_members.json"
OPS = ("ListAddMember", "ListMembers", "CreateList", "ListByRestId")

# Feature flags X expects with List requests. Values mirror the official web
# client; unknown switches extracted from the bundle default to False.
KNOWN_TRUE_FEATURES = {
    "responsive_web_profile_redirect_enabled",
    "rweb_tipjar_consumption_enabled",
    "responsive_web_graphql_timeline_navigation_enabled",
}


def _build_features(switches: list[str]) -> dict[str, bool]:
    return {name: name in KNOWN_TRUE_FEATURES for name in switches}


def _load_progress() -> dict:
    try:
        data = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("list_id", None)
    data.setdefault("query_ids", {})
    return data


def _save_progress(progress: dict) -> None:
    PROGRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS_PATH.write_text(json.dumps(progress, ensure_ascii=False, indent=1), encoding="utf-8")


async def _discover_query_ids(
    progress: dict,
    operations: tuple[str, ...] = OPS,
) -> dict[str, dict]:
    """Extract current GraphQL query metadata from X's live main bundle.

    queryIds + required feature switches rotate with web deployments, so pull
    them from the running app shell rather than hardcoding.
    """
    from twscrape.xclid import _make_client, get_tw_page_text

    clt = _make_client()
    try:
        text = await get_tw_page_text("https://x.com/", clt)
        mains = re.findall(
            r"https://abs\.twimg\.com/responsive-web/client-web/main\.[0-9a-f]+\w*\.js", text
        )
        if not mains:
            raise RuntimeError("main bundle not found on x.com root page")
        js = await get_tw_page_text(mains[0], clt)
    finally:
        await clt.aclose()

    found: dict[str, dict] = {}
    for op in operations:
        m = re.search(
            r'queryId:"([\w-]+)",operationName:"%s",operationType:"\w+",metadata:'
            r"\{featureSwitches:\[([^\]]*)\],fieldToggles:\[([^\]]*)\]" % op,
            js,
        )
        if m:
            found[op] = {
                "queryId": m.group(1),
                "featureSwitches": re.findall(r'"([^"]+)"', m.group(2)),
                "fieldToggles": re.findall(r'"([^"]+)"', m.group(3)),
            }
    missing = [op for op in operations if op not in found]
    if missing:
        raise RuntimeError(f"queryIds not found for: {missing}")
    progress["query_ids"] = found
    _save_progress(progress)
    return found


async def _sleep_for_rate_limit(rep) -> bool:
    if rep.status_code != 429:
        return False
    reset = int(rep.headers.get("x-rate-limit-reset", "0"))
    wait = max(30, reset - int(time.time()) + 5)
    print(f"  rate limited; sleeping {wait}s ...")
    await asyncio.sleep(wait)
    return True


async def _graphql_post(client, op_meta: dict, op: str, variables: dict):
    """POST a List mutation with the features/fieldToggles X requires.

    Missing feature switches make strato reject with DecodeException, so send
    the ones extracted from the live bundle; if X still names missing features
    in a "cannot be null" error, add them and retry.
    """
    qid = op_meta["queryId"]
    features = _build_features(op_meta.get("featureSwitches") or [])
    field_toggles = {name: False for name in (op_meta.get("fieldToggles") or [])}
    for _ in range(6):
        body = {"variables": variables, "features": features, "queryId": qid}
        if field_toggles:
            body["fieldToggles"] = field_toggles
        rep = await client.post(f"https://x.com/i/api/graphql/{qid}/{op}", json=body)
        if await _sleep_for_rate_limit(rep):
            continue
        data = rep.json() if rep.headers.get("content-type", "").startswith("application/json") else {}
        null_features = []
        for err in data.get("errors") or []:
            m = re.findall(r"The following features cannot be null: ([\w, ]+)", err.get("message", ""))
            if m:
                null_features += [f.strip() for f in m[0].split(",")]
        if null_features:
            for f in null_features:
                features[f] = False
            continue
        return rep.status_code, data
    return rep.status_code, data


def _parse_members_page(data: dict) -> tuple[set[str], str | None]:
    """Pull member rest_ids and the bottom cursor from a ListMembers page."""
    members: set[str] = set()
    bottom: str | None = None
    timeline = (
        ((data.get("data") or {}).get("list") or {}).get("members_timeline") or {}
    ).get("timeline") or {}
    for inst in timeline.get("instructions") or []:
        for entry in inst.get("entries") or []:
            eid = entry.get("entryId", "")
            content = entry.get("content") or {}
            if eid.startswith("user-"):
                result = (
                    ((content.get("itemContent") or {}).get("user_results") or {}).get("result") or {}
                )
                rid = result.get("rest_id")
                if rid:
                    members.add(str(rid))
            elif eid.startswith("cursor-bottom"):
                bottom = content.get("value")
    return members, bottom


async def _fetch_list_members(client, op_meta: dict, list_id: str, set_tx) -> set[str]:
    """Page through ListMembers and return the set of member rest_ids."""
    qid = op_meta["queryId"]
    features = _build_features(op_meta.get("featureSwitches") or [])
    members: set[str] = set()
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(200):  # safety cap (~20k members)
        variables = {"listId": str(list_id), "count": 100}
        if cursor:
            variables["cursor"] = cursor
        params = {"variables": json.dumps(variables), "features": json.dumps(features)}
        set_tx("GET", "ListMembers", op_meta)
        rep = await client.get(f"https://x.com/i/api/graphql/{qid}/ListMembers", params=params)
        if await _sleep_for_rate_limit(rep):
            continue
        data = rep.json() if rep.headers.get("content-type", "").startswith("application/json") else {}
        page, bottom = _parse_members_page(data)
        before = len(members)
        members |= page
        if not bottom or bottom in seen_cursors or len(members) == before:
            break
        seen_cursors.add(bottom)
        cursor = bottom
        await asyncio.sleep(0.5)
    return members


async def _member_count(client, op_meta: dict, list_id: str, set_tx) -> int | None:
    """Cheap authoritative member counter via ListByRestId (one request)."""
    qid = op_meta["queryId"]
    features = _build_features(op_meta.get("featureSwitches") or [])
    params = {"variables": json.dumps({"listId": str(list_id)}), "features": json.dumps(features)}
    set_tx("GET", "ListByRestId", op_meta)
    rep = await client.get(f"https://x.com/i/api/graphql/{qid}/ListByRestId", params=params)
    if rep.status_code != 200:
        return None
    lst = (rep.json().get("data") or {}).get("list") or {}
    return lst.get("member_count")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--create", metavar="NAME", help="create a new private List with this name")
    group.add_argument("--list-id", type=int, default=None, help="add members to this existing List")
    parser.add_argument("--account", default=None, help="twscrape account username (default: first active)")
    parser.add_argument("--delay", type=float, default=2.0, help="base seconds between adds")
    parser.add_argument("--limit", type=int, default=0, help="max adds this run (0 = no cap)")
    parser.add_argument("--refresh-queryids", action="store_true", help="force re-extract queryIds")
    args = parser.parse_args()

    _patch_twscrape_xclid_source_url()
    from twscrape import API

    config = AppConfig.from_env()
    progress = _load_progress()

    api = API(str(config.twscrape_db), proxy=config.proxy)
    accounts = [
        a for a in await api.pool.get_all()
        if a.active and (args.account is None or a.username == args.account)
    ]
    if not accounts:
        print("no active twscrape account found")
        return 1
    acc = accounts[0]
    print(f"using account @{acc.username}")
    client = acc.make_client(proxy=config.proxy)

    try:
        clid_gen = await create_x_transaction(
            proxy=config.proxy, cookies=acc.cookies, attempts=6, retry_delay=2,
        )
    except BaseException:
        await client.aclose()
        raise

    def set_tx(method: str, op: str, op_meta: dict) -> None:
        client.headers["x-client-transaction-id"] = clid_gen.calc(
            method, f"/i/api/graphql/{op_meta['queryId']}/{op}"
        )

    qids = progress.get("query_ids") or {}
    if args.refresh_queryids or not all(isinstance(qids.get(op), dict) for op in OPS):
        qids = await _discover_query_ids(progress)
        print("queryIds:", {op: meta["queryId"] for op, meta in qids.items()})

    try:
        # 1) 确定 List
        list_id = args.list_id or progress.get("list_id")
        if args.create and not list_id:
            set_tx("POST", "CreateList", qids["CreateList"])
            status, data = await _graphql_post(
                client, qids["CreateList"], "CreateList",
                {"isPrivate": True, "name": args.create, "description": "x-art-archiver watchlist"},
            )
            list_result = (data.get("data") or {}).get("list") or {}
            list_id = list_result.get("id_str") or list_result.get("rest_id")
            if not list_id:
                print(f"CreateList failed: HTTP {status} {json.dumps(data, ensure_ascii=False)[:400]}")
                return 1
            print(f"created private List: {list_id} ({args.create})")
        if not list_id:
            print("no List: pass --create NAME or --list-id ID")
            return 1
        progress["list_id"] = str(list_id)
        _save_progress(progress)

        # 2) 拉取 List 实际成员（权威），与本地启用画师比对
        print("fetching current List members ...")
        known = await _fetch_list_members(client, qids["ListMembers"], list_id, set_tx)
        print(f"List currently has {len(known)} members")

        artist_map = ArchiveDb(config.app_db).enabled_artist_user_map()
        artists = sorted(
            ((username, user_id) for user_id, username in artist_map.items()),
            key=lambda item: item[0].lower(),
        )
        todo = [(u, str(uid)) for u, uid in artists if str(uid) not in known]
        enabled_ids = {str(uid) for _, uid in artists}
        print(f"enabled artists: {len(artists)}, in List: {len(known)}, to add now: {len(todo)}")
        if not todo:
            print("all enabled artists already in List. nothing to do.")
            print(f"set REALTIME_LIST_ID={list_id} in .env, then run: "
                  f"python -m x_art_archiver realtime-list watch")
            return 0

        # 3) 逐个添加。不信 response（X 的 default_banner DecodeException 是无害噪音）；
        #    用权威 member_count 探测低信誉账号的反滥用封顶：每 CHECK 次尝试核对一次计数，
        #    若一整窗口零增长 => 已封顶 => 干净停止，不把任何人误标为永久跳过，留待下次。
        CHECK = 15
        start_count = await _member_count(client, qids["ListByRestId"], list_id, set_tx)
        if start_count is None:
            start_count = len(known)
        baseline = start_count          # 上次核对时的计数
        attempts_since_check = 0
        attempted = 0
        capped = False
        for username, user_id in todo:
            if args.limit and attempted >= args.limit:
                print(f"per-run limit {args.limit} reached")
                break
            attempted += 1
            attempts_since_check += 1
            set_tx("POST", "ListAddMember", qids["ListAddMember"])
            status, data = await _graphql_post(
                client, qids["ListAddMember"], "ListAddMember",
                {"listId": str(list_id), "userId": str(user_id)},
            )
            if status != 200:
                msg = "; ".join(e.get("message", "") for e in (data.get("errors") or [])) or f"HTTP {status}"
                print(f"  ! @{username}: {msg[:140]}")
            else:
                print(f"  ~ @{username} ({attempted}/{len(todo)})")

            if attempts_since_check >= CHECK:
                cur = await _member_count(client, qids["ListByRestId"], list_id, set_tx)
                grew = (cur is not None and cur > baseline)
                print(f"    [check] member_count={cur} (was {baseline}) "
                      f"{'+%d' % (cur - baseline) if grew else 'no growth'}")
                if not grew:
                    capped = True
                    print("    anti-abuse cap reached: adds are being silently dropped. "
                          "stopping; re-run later to continue.")
                    break
                baseline = cur if cur is not None else baseline
                attempts_since_check = 0
            await asyncio.sleep(args.delay + random.uniform(0, 1.0))

        # 4) 复核实际成员，报告真实覆盖
        end_count = await _member_count(client, qids["ListByRestId"], list_id, set_tx)
        landed = (end_count - start_count) if (end_count is not None) else 0
        covered = len(known) + landed
        remaining = len(enabled_ids) - covered
        print(f"\ndone. list_id={list_id}")
        print(f"  attempted this run: {attempted}, landed: ~{landed}, member_count now: {end_count}")
        print(f"  watchlist coverage: ~{covered}/{len(enabled_ids)} enabled artists in List")
        if capped:
            print(f"  CAPPED — ~{remaining} still to add. wait for the limit to lift "
                  f"(hours/days) and re-run the same command; already-added are skipped.")
        elif remaining > 0:
            print(f"  ~{remaining} still to add — re-run the same command to continue")
        else:
            print("  all enabled artists covered.")
        print(f"\nset REALTIME_LIST_ID={list_id} in .env, then run: "
              f"python -m x_art_archiver realtime-list watch")
        return 0
    finally:
        await client.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
