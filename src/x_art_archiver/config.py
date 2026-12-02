from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dependency is optional at import time
    load_dotenv = None

LOCAL_WEB_ORIGINS = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:4173",
    "http://localhost:4173",
)


def _load_env() -> None:
    if load_dotenv is not None:
        load_dotenv()


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _csv_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class OssConfig:
    endpoint_url: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    bucket: str | None = None
    region: str | None = None
    prefix: str = ""

    @property
    def configured(self) -> bool:
        return bool(
            self.endpoint_url
            and self.access_key_id
            and self.secret_access_key
            and self.bucket
        )


@dataclass(frozen=True)
class AppConfig:
    twscrape_db: Path
    app_db: Path
    download_dir: Path
    proxy: str | None
    fetch_limit: int
    download_concurrency: int
    request_timeout_seconds: int
    oss_upload_concurrency: int = 8
    oss_endpoint_url: str | None = None
    oss_access_key_id: str | None = None
    oss_secret_access_key: str | None = None
    oss_bucket: str | None = None
    oss_region: str | None = None
    oss_prefix: str = ""
    storage_mode: str = "local_only"
    daily_run_time: str = "03:30"
    realtime_list_id: int | None = None
    realtime_list_ids: tuple[int, ...] = ()
    realtime_default_list_id: int | None = None
    realtime_interval_minutes: int = 15
    realtime_lookback_minutes: int = 60
    realtime_max_pages: int = 10
    realtime_individual_limit: int = 50
    realtime_pass_timeout_seconds: int = 180
    bot_push_enabled: bool = False
    bot_push_url: str = "http://127.0.0.1:8120/v1/x-art/media"
    bot_push_token: str | None = None
    bot_push_max_items: int = 12
    bot_push_timeout_seconds: int = 180
    bot_push_backlog_minutes: int = 1440
    web_auth_enabled: bool = True
    web_auth_db: Path | None = None
    web_auth_session_days: int = 30
    web_auth_cookie_secure: bool = False
    api_cors_origins: tuple[str, ...] = LOCAL_WEB_ORIGINS

    @property
    def configured_list_ids(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(self.realtime_list_ids or ((self.realtime_list_id,) if self.realtime_list_id else ())))

    @property
    def default_list_id(self) -> int | None:
        ids = self.configured_list_ids
        target = self.realtime_default_list_id
        if target is not None and target not in ids:
            raise ValueError("REALTIME_DEFAULT_LIST_ID must be in the configured List IDs")
        return target if target is not None else (ids[-1] if ids else None)

    @property
    def oss(self) -> OssConfig:
        return OssConfig(
            endpoint_url=self.oss_endpoint_url,
            access_key_id=self.oss_access_key_id,
            secret_access_key=self.oss_secret_access_key,
            bucket=self.oss_bucket,
            region=self.oss_region,
            prefix=self.oss_prefix,
        )

    @classmethod
    def from_env(cls) -> "AppConfig":
        _load_env()
        proxy = os.getenv("X_PROXY") or None
        config = cls(
            twscrape_db=Path(os.getenv("TWSCRAPE_DB", "accounts.db")),
            app_db=Path(os.getenv("APP_DB", "data/app.db")),
            download_dir=Path(os.getenv("DOWNLOAD_DIR", "data/downloads")),
            proxy=proxy,
            fetch_limit=_int_env("FETCH_LIMIT", 30),
            download_concurrency=max(1, _int_env("DOWNLOAD_CONCURRENCY", 6)),
            request_timeout_seconds=max(5, _int_env("REQUEST_TIMEOUT_SECONDS", 60)),
            oss_upload_concurrency=min(64, max(1, _int_env("OSS_UPLOAD_CONCURRENCY", 8))),
            oss_endpoint_url=os.getenv("OSS_ENDPOINT_URL") or None,
            oss_access_key_id=os.getenv("OSS_ACCESS_KEY_ID") or None,
            oss_secret_access_key=os.getenv("OSS_SECRET_ACCESS_KEY") or None,
            oss_bucket=os.getenv("OSS_BUCKET") or None,
            oss_region=os.getenv("OSS_REGION") or None,
            oss_prefix=(os.getenv("OSS_PREFIX") or "").strip("/"),
            storage_mode=os.getenv("STORAGE_MODE", "local_only"),
            daily_run_time=os.getenv("DAILY_RUN_TIME", "03:30"),
            realtime_list_id=(
                int(os.getenv("REALTIME_LIST_ID"))
                if os.getenv("REALTIME_LIST_ID")
                else None
            ),
            realtime_interval_minutes=max(1, _int_env("REALTIME_INTERVAL_MINUTES", 15)),
            realtime_list_ids=tuple(map(int, _csv_env("REALTIME_LIST_IDS", ()))),
            realtime_default_list_id=_int_env("REALTIME_DEFAULT_LIST_ID", 0) or None,
            realtime_lookback_minutes=max(1, _int_env("REALTIME_LOOKBACK_MINUTES", 60)),
            realtime_max_pages=max(0, _int_env("REALTIME_MAX_PAGES", 10)),
            realtime_individual_limit=max(1, _int_env("REALTIME_INDIVIDUAL_LIMIT", 50)),
            realtime_pass_timeout_seconds=max(30, _int_env("REALTIME_PASS_TIMEOUT_SECONDS", 180)),
            bot_push_enabled=(os.getenv("BOT_PUSH_ENABLED", "false").lower() in ("1", "true", "yes")),
            bot_push_url=os.getenv("BOT_PUSH_URL", "http://127.0.0.1:8120/v1/x-art/media"),
            bot_push_token=os.getenv("BOT_PUSH_TOKEN") or None,
            bot_push_max_items=max(1, _int_env("BOT_PUSH_MAX_ITEMS", 12)),
            bot_push_timeout_seconds=max(3, _int_env("BOT_PUSH_TIMEOUT_SECONDS", 180)),
            bot_push_backlog_minutes=max(1, _int_env("BOT_PUSH_BACKLOG_MINUTES", 1440)),
            web_auth_enabled=os.getenv("WEB_AUTH_ENABLED", "true").lower() in ("1", "true", "yes"),
            web_auth_db=Path(os.environ["WEB_AUTH_DB"]) if os.getenv("WEB_AUTH_DB") else None,
            web_auth_session_days=min(90, max(1, _int_env("WEB_AUTH_SESSION_DAYS", 30))),
            web_auth_cookie_secure=os.getenv("WEB_AUTH_COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
            api_cors_origins=_csv_env("API_CORS_ORIGINS", LOCAL_WEB_ORIGINS),
        )
        if any(value <= 0 for value in config.configured_list_ids):
            raise ValueError("List IDs must be positive")
        _ = config.default_list_id
        return config
