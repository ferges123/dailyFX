from __future__ import annotations

import mimetypes
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

MAX_STUDIO_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_STUDIO_IMAGE_PIXELS = 50_000_000

MAX_STUDIO_UPLOAD_MESSAGE = f"Studio uploads are limited to {MAX_STUDIO_UPLOAD_BYTES // (1024 * 1024)} MB"
MAX_STUDIO_PIXELS_MESSAGE = f"Studio images are limited to {MAX_STUDIO_IMAGE_PIXELS // 1_000_000} megapixels"

STUDIO_UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
# A Studio session directory only has to survive the preview request that created it.
STUDIO_SESSION_MAX_AGE = timedelta(hours=6)

ALLOWED_STUDIO_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heic",
}


class StudioUploadValidationError(ValueError):
    pass


@dataclass(frozen=True)
class StudioValidatedUpload:
    extension: str
    mime_type: str
    width: int | None
    height: int | None


def _mime_from_filename(filename: str) -> str | None:
    guessed, _ = mimetypes.guess_type(filename)
    return guessed


def validate_studio_image_upload(*, filename: str, content_type: str | None, content: bytes) -> StudioValidatedUpload:
    if not content:
        raise StudioUploadValidationError("Uploaded file is empty")
    if len(content) > MAX_STUDIO_UPLOAD_BYTES:
        raise StudioUploadValidationError(MAX_STUDIO_UPLOAD_MESSAGE)

    normalized_type = (content_type or _mime_from_filename(filename) or "").split(";")[0].strip().lower()
    extension = ALLOWED_STUDIO_TYPES.get(normalized_type)
    if extension is None:
        raise StudioUploadValidationError("Unsupported Studio image format. Use PNG, JPG, GIF, or HEIC.")

    if extension == ".heic":
        try:
            with Image.open(BytesIO(content)) as image:
                width, height = image.size
        except Exception as exc:
            raise StudioUploadValidationError(
                "HEIC upload is allowed, but this server cannot decode this HEIC file."
            ) from exc
    else:
        try:
            with Image.open(BytesIO(content)) as image:
                image.verify()
            with Image.open(BytesIO(content)) as image:
                width, height = image.size
        except Exception as exc:
            raise StudioUploadValidationError("Uploaded file is not a valid image") from exc

    if width * height > MAX_STUDIO_IMAGE_PIXELS:
        raise StudioUploadValidationError(MAX_STUDIO_PIXELS_MESSAGE)

    return StudioValidatedUpload(extension=extension, mime_type=normalized_type, width=width, height=height)


async def read_studio_upload(file: Any) -> bytes:
    """Read an uploaded file, refusing it as soon as it crosses the Studio cap.

    Streaming the read keeps an oversized upload from being buffered in full first.
    """
    declared_size = getattr(file, "size", None)
    if isinstance(declared_size, int) and declared_size > MAX_STUDIO_UPLOAD_BYTES:
        raise StudioUploadValidationError(MAX_STUDIO_UPLOAD_MESSAGE)

    buffer = bytearray()
    while chunk := await file.read(STUDIO_UPLOAD_READ_CHUNK_BYTES):
        buffer += chunk
        if len(buffer) > MAX_STUDIO_UPLOAD_BYTES:
            raise StudioUploadValidationError(MAX_STUDIO_UPLOAD_MESSAGE)
    return bytes(buffer)


def create_studio_session_dir(temp_root: Path) -> tuple[str, Path]:
    session_id = uuid.uuid4().hex
    session_dir = temp_root / session_id
    session_dir.mkdir(parents=True, exist_ok=False)
    return session_id, session_dir


def remove_studio_session_dir(*, temp_root: Path, session_dir: Path) -> bool:
    """Delete one Studio scratch session directory; refuse anything outside the temp root."""
    root = temp_root.resolve()
    resolved = session_dir.resolve()
    if resolved == root or resolved.parent != root or not resolved.is_dir():
        return False
    shutil.rmtree(resolved, ignore_errors=True)
    return not resolved.exists()


def find_stale_studio_session_dirs(
    *, temp_root: Path, now: datetime | None = None, max_age: timedelta = STUDIO_SESSION_MAX_AGE
) -> list[Path]:
    """Session directories left behind by interrupted previews, oldest first."""
    if not temp_root.is_dir():
        return []
    current = now or datetime.now(timezone.utc)
    cutoff = (current - max_age).timestamp()
    stale = [path for path in temp_root.iterdir() if path.is_dir() and path.stat().st_mtime < cutoff]
    return sorted(stale, key=lambda path: path.stat().st_mtime)


def prune_studio_temp_sessions(
    temp_root: Path, *, now: datetime | None = None, max_age: timedelta = STUDIO_SESSION_MAX_AGE
) -> int:
    removed = 0
    for session_dir in find_stale_studio_session_dirs(temp_root=temp_root, now=now, max_age=max_age):
        if remove_studio_session_dir(temp_root=temp_root, session_dir=session_dir):
            removed += 1
    return removed
