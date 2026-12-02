from __future__ import annotations

import logging
import re
from collections import OrderedDict
from collections.abc import Callable
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock
from uuid import uuid4

from PIL import Image, ImageOps

LOGGER = logging.getLogger(__name__)
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_SIDE = 640
MAX_PIXELS = 24_000_000


def thumbnail_key(*version: object) -> str:
    return sha256(repr(("webp-640-v1", version)).encode("utf-8")).hexdigest()


def make_thumbnail(source) -> bytes:
    with Image.open(source, formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("image exceeds preview pixel limit")
        # Downscale before applying orientation to avoid a full-size JPEG copy.
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        corrected = ImageOps.exif_transpose(image)
        mode = "RGBA" if "A" in corrected.getbands() or "transparency" in corrected.info else "RGB"
        with BytesIO() as output:
            corrected.convert(mode).save(output, format="WEBP", quality=77, method=2)
            return output.getvalue()


class ThumbnailCache:
    def __init__(self, root: Path, max_bytes: int = 128 * 1024 * 1024, max_files: int = 4096):
        self.root = root
        self.max_bytes = max_bytes
        self.max_files = max_files
        self._lock = Lock()
        self._slots = [Lock() for _ in range(64)]
        self._entries: OrderedDict[Path, int] | None = None
        self._bytes = 0

    def _index(self) -> OrderedDict[Path, int]:
        if self._entries is None:
            files = []
            for path in self.root.glob("*.webp"):
                if re.fullmatch(r"[0-9a-f]{64}", path.stem) and not path.is_symlink():
                    stat = path.stat()
                    files.append((stat.st_mtime_ns, path, stat.st_size))
            self._entries = OrderedDict((path, size) for _, path, size in sorted(files))
            self._bytes = sum(self._entries.values())
        return self._entries

    def _trim(self, entries: OrderedDict[Path, int]) -> None:
        while self._bytes > self.max_bytes or len(entries) > self.max_files:
            path, size = next(iter(entries.items()))
            path.unlink(missing_ok=True)
            del entries[path]
            self._bytes -= size

    def get(self, key: str, render: Callable[[], bytes]) -> bytes:
        path = self.root / f"{key}.webp"
        # Concurrent requests for the same image share one render.
        with self._slots[int(key[:2], 16) % len(self._slots)]:
            with self._lock:
                try:
                    entries = self._index()
                    self._trim(entries)
                    if path in entries:
                        try:
                            data = path.read_bytes()
                        except FileNotFoundError:
                            self._bytes -= entries.pop(path)
                        else:
                            entries.move_to_end(path)
                            return data
                except OSError:
                    LOGGER.warning("Unable to read thumbnail cache", exc_info=True)
            data = render()
            if len(data) <= self.max_bytes and self.max_files > 0:
                with self._lock:
                    temporary = self.root / f"{uuid4().hex}.tmp"
                    try:
                        entries = self._index()
                        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                        temporary.write_bytes(data)
                        temporary.replace(path)
                        self._bytes += len(data) - entries.get(path, 0)
                        entries[path] = len(data)
                        entries.move_to_end(path)
                        self._trim(entries)
                    except OSError:
                        LOGGER.warning("Unable to write thumbnail cache", exc_info=True)
                    finally:
                        try:
                            temporary.unlink(missing_ok=True)
                        except OSError:
                            pass
            return data
