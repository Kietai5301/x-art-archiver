from __future__ import annotations

import asyncio
from urllib.parse import unquote, urlsplit


async def create_x_transaction(
    *, proxy: str | None, cookies: dict[str, str], attempts: int = 3, retry_delay: float = 1,
):
    """Initialize signing with the selected account, not X's logged-out web app."""
    from twscrape.xclid import XClIdGen

    if attempts < 1:
        raise ValueError("attempts must be positive")
    for attempt in range(attempts):
        try:
            return await XClIdGen.create(proxy=proxy, cookies=cookies)
        except Exception as exc:
            if attempt + 1 < attempts:
                await asyncio.sleep(retry_delay)
                continue
            detail = str(exc)
            secrets = [value for key, value in cookies.items() if key in ("auth_token", "ct0") or len(value) >= 8]
            if proxy:
                secrets.append(proxy)
                try:
                    endpoint = urlsplit(proxy)
                    secrets.extend(unquote(value) for value in (endpoint.username, endpoint.password) if value)
                except ValueError:
                    pass
            for secret in sorted(filter(None, secrets), key=len, reverse=True):
                detail = detail.replace(secret, "[redacted]")
            # Keep the useful type/reason without a chained traceback leaking cookies.
            raise RuntimeError(f"无法创建 X 请求事务标识：{type(exc).__name__}: {detail[:400]}") from None
