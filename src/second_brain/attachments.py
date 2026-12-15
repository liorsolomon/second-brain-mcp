"""Private, content-addressed image attachments, separate from the note index."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re

from mcp.types import ImageContent

from .storage import Storage, StorageError

ROOT = "Attachments"
MAX_BYTES = 5 * 1024 * 1024
MAX_BASE64 = ((MAX_BYTES + 2) // 3) * 4
MIME_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
ASSET_PATH = re.compile(r"Attachments/[0-9a-f]{64}\.(png|jpg|webp)")


def _extension(data: bytes) -> str:
    # Restrict to common raster formats; do not accept SVG or arbitrary executable files.
    # These are signature checks, not full image decoding.
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise StorageError("Unsupported image format; use PNG, JPEG or WebP")


def _validated_path(path: str) -> str:
    if not ASSET_PATH.fullmatch(path):
        raise StorageError("Invalid attachment path")
    return path


def save_image(storage: Storage, content_base64: str) -> dict[str, str | int]:
    if len(content_base64) > MAX_BASE64:
        raise StorageError("Attachment exceeds size limit")
    try:
        data = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise StorageError("Invalid base64 image") from e
    if len(data) > MAX_BYTES:
        raise StorageError("Attachment exceeds size limit")
    ext = _extension(data)
    digest = hashlib.sha256(data).hexdigest()
    path = f"{ROOT}/{digest}.{ext}"
    storage.write_asset(path, data, MIME_TYPES[ext])
    # Verify even an existing deduplicated object rather than trusting its name.
    if storage.read_asset(path, MAX_BYTES) != data:
        raise StorageError("Attachment integrity check failed")
    return {
        "path": path,
        "sha256": digest,
        "mime_type": MIME_TYPES[ext],
        "size_bytes": len(data),
        "embed": f"![[{path}]]",
    }


def get_image(storage: Storage, path: str) -> ImageContent:
    path = _validated_path(path)
    data = storage.read_asset(path, MAX_BYTES)
    ext = _extension(data)
    digest = hashlib.sha256(data).hexdigest()
    if path != f"{ROOT}/{digest}.{ext}":
        raise StorageError("Attachment integrity check failed")
    return ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type=MIME_TYPES[ext])


def list_images(storage: Storage, after: str | None = None, limit: int = 50) -> dict:
    if after is not None:
        _validated_path(after)
    if not 1 <= limit <= 100:
        raise StorageError("Attachment list limit must be between 1 and 100")
    paths = [
        path for path in storage.list_assets(ROOT)
        if ASSET_PATH.fullmatch(path) and (after is None or path > after)
    ]
    page = paths[:limit]
    return {"paths": page, "next_cursor": page[-1] if len(paths) > limit else None}
