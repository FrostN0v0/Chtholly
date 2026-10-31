"""Bounded content-addressed LocalData blobs, separate from private audit storage."""

import os
import re
from hashlib import sha256
from pathlib import Path
from secrets import token_hex

from arclet.entari import local_data

from ..core.image_source import IMAGE_FETCH_MAX_BYTES, raw_to_image_data_url

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


def resource_root(root: Path | None = None) -> Path:
    base = root if root is not None else local_data.get_data_dir("llm_chat") / "image_resources"
    base.mkdir(parents=True, exist_ok=True)
    return base.resolve()


def blob_path(digest: str, *, root: Path | None = None) -> Path:
    if not _DIGEST.fullmatch(digest):
        raise ValueError("Invalid image blob digest")
    base = resource_root(root)
    target = base / digest
    if target.is_symlink() or target.resolve().parent != base:
        raise ValueError("Invalid image blob path")
    return target


def describe_bytes(data: bytes) -> tuple[str, str]:
    if not isinstance(data, bytes) or not data or len(data) > IMAGE_FETCH_MAX_BYTES:
        raise ValueError("Image resource bytes are unavailable or too large")
    url = raw_to_image_data_url(data[:256])
    mime = url[5:].partition(";")[0].casefold() if url else ""
    if mime not in _MIMES:
        raise ValueError("Image format must be PNG, JPEG, WebP, or GIF")
    return sha256(data).hexdigest(), mime


def write_blob(data: bytes, digest: str, *, root: Path | None = None) -> None:
    path = blob_path(digest, root=root)
    if path.exists():
        if path.stat().st_size == len(data) and sha256(path.read_bytes()).hexdigest() == digest:
            return
        raise ValueError("Image resource blob integrity failure")
    temp = path.with_name(f".{digest}.{token_hex(8)}.tmp")
    try:
        with temp.open("xb") as stream:
            if stream.write(data) != len(data):
                raise OSError("Short image resource write")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_blob(digest: str, mime: str, byte_count: int, *, root: Path | None = None) -> bytes:
    if not 0 < byte_count <= IMAGE_FETCH_MAX_BYTES:
        raise ValueError("Invalid image resource size")
    path = blob_path(digest, root=root)
    if path.stat().st_size != byte_count:
        raise ValueError("Image resource blob integrity failure")
    data = path.read_bytes()
    if describe_bytes(data) != (digest, mime):
        raise ValueError("Image resource blob integrity failure")
    return data
