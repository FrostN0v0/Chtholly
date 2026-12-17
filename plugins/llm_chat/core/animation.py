"""Bounded chronological previews for animated inputs to vision models."""

from __future__ import annotations

import asyncio
from io import BytesIO

from PIL import Image, ImageDraw

from .image_source import raw_to_image_data_url

_FRAME_SIZE = (256, 192)
_LABEL_HEIGHT = 18
_MAX_TILES = 16
_MAX_SCANNED_FRAMES = 128
_MAX_FRAME_PIXELS = 16_777_216
_SCAN_PIXEL_BUDGET = 96_000_000


def _may_animate(data: bytes) -> bool:
    return data.startswith((b"GIF87a", b"GIF89a")) or (
        len(data) > 20 and data.startswith(b"RIFF") and data.startswith(b"WEBPVP8X", 8) and bool(data[20] & 2)
    )


def _contact_sheet(data: bytes) -> bytes | None:
    with Image.open(BytesIO(data)) as source:
        frame_pixels = source.width * source.height
        if not 0 < frame_pixels <= _MAX_FRAME_PIXELS:
            raise ValueError("Animation frame exceeds the pixel limit")
        try:
            source.seek(1)
        except EOFError:
            return None
        source.seek(0)

        tiles: list[tuple[int, Image.Image]] = []
        elapsed_ms = 0
        next_sample_ms = 0
        spacing_ms = 120
        previous_pixels: bytes | None = None
        last_index = -1
        sampled_index = -1
        last_frame_ms = 0

        def sample(timestamp: int) -> None:
            nonlocal previous_pixels
            thumb = source.convert("RGBA")
            thumb.thumbnail(_FRAME_SIZE, Image.Resampling.LANCZOS)
            pixels = thumb.tobytes()
            if pixels != previous_pixels:
                tiles.append((timestamp, thumb))
                previous_pixels = pixels

        scan_count = min(_MAX_SCANNED_FRAMES, _SCAN_PIXEL_BUDGET // frame_pixels)
        for index in range(scan_count):
            try:
                source.seek(index)
            except EOFError:
                break
            last_index, last_frame_ms = index, elapsed_ms
            if elapsed_ms >= next_sample_ms:
                if len(tiles) == _MAX_TILES:
                    del tiles[1::2]
                    spacing_ms *= 2
                sample(elapsed_ms)
                sampled_index = index
                next_sample_ms = elapsed_ms + spacing_ms
            elapsed_ms += max(1, int(source.info.get("duration") or 100))

        if last_index != sampled_index:
            source.seek(last_index)
            if len(tiles) == _MAX_TILES:
                del tiles[1::2]
            sample(last_frame_ms)

    columns = min(4, len(tiles))
    rows = (len(tiles) + columns - 1) // columns
    width, height = _FRAME_SIZE
    tile_height = height + _LABEL_HEIGHT
    sheet = Image.new("RGB", (columns * width, rows * tile_height), "white")
    draw = ImageDraw.Draw(sheet)
    for index, (timestamp, thumb) in enumerate(tiles):
        x, y = (index % columns) * width, (index // columns) * tile_height
        sheet.paste(thumb, (x + (width - thumb.width) // 2, y + (height - thumb.height) // 2), thumb)
        draw.text((x + 6, y + height + 2), f"{index + 1} · {timestamp / 1000:.2f}s", fill="black")
    with BytesIO() as output:
        sheet.save(output, "PNG")
        return output.getvalue()


async def model_image_bytes(data: bytes) -> bytes | None:
    """Project animation to labelled frames without modifying the stored original."""
    if not _may_animate(data):
        return data
    try:
        sheet = await asyncio.to_thread(_contact_sheet, data)
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        return None
    return data if sheet is None else sheet


async def model_image_data_url(data: bytes) -> str | None:
    projected = await model_image_bytes(data)
    return raw_to_image_data_url(projected) if projected is not None else None
