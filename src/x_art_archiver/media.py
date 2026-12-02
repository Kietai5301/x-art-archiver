from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse


_TWIMG_MEDIA_RE = re.compile(
    r"^(https?://\w+\.twimg\.com/media/[^/:]+)\.(jpg|jpeg|gif|png|bmp|webp)(:\w+)?$",
    re.IGNORECASE,
)
_WINDOWS_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class MediaCandidate:
    username: str
    tweet_id: str
    tweet_url: str
    tweet_created_at: datetime
    media_index: int
    media_type: str
    source_url: str
    download_url: str


def original_image_url(url: str) -> str:
    """Normalize X image URLs to the original-size variant.

    This mirrors the robust shape used by RSSHub: path-extension URLs become
    `?format=<ext>&name=orig`; URLs already using query params keep `format`
    and replace `name` with `orig`.
    """
    match = _TWIMG_MEDIA_RE.match(url)
    if match:
        fmt = "jpg" if match.group(2).lower() == "jpeg" else match.group(2).lower()
        return f"{match.group(1)}?format={fmt}&name=orig"

    parsed = urlparse(url)
    if parsed.query:
        params = parse_qs(parsed.query)
        fmt_values = params.get("format")
        name_values = params.get("name")
        if fmt_values and name_values:
            base = url.split("?", 1)[0]
            return f"{base}?format={fmt_values[0]}&name=orig"

    return url


def extension_from_url(url: str, media_type: str) -> str:
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    if params.get("format"):
        return "." + params["format"][0].lower().lstrip(".")

    suffix = Path(parsed.path).suffix.lower()
    if suffix:
        return suffix

    if media_type in {"video", "animated_gif"}:
        return ".mp4"
    return ".jpg"


def safe_filename(value: str, max_len: int = 120) -> str:
    value = _WINDOWS_FORBIDDEN.sub("_", value).strip(" .")
    value = re.sub(r"\s+", " ", value)
    if not value:
        value = "media"
    return value[:max_len]


def build_local_filename(item: MediaCandidate) -> str:
    date_part = item.tweet_created_at.strftime("%Y-%m-%d")
    ext = extension_from_url(item.download_url, item.media_type)
    stem = safe_filename(f"{date_part}_{item.tweet_id}_{item.media_index}_{item.media_type}")
    return stem + ext


def build_object_local_path(download_dir: Path, item: MediaCandidate) -> Path:
    ext = extension_from_url(item.download_url, item.media_type)
    return download_dir / safe_filename(item.username) / safe_filename(item.tweet_id) / f"{item.media_index}{ext}"
