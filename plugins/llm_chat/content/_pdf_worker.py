"""Isolated PDFium worker. No document paths, network access, or PDF actions are requested."""

from __future__ import annotations

import io
import sys
import json
import math
import zlib
import base64
import struct

_MAX_PIXELS = 1_800_000
_MAX_DIMENSION = 1600
_MAX_PNG_BYTES = 2 * 1024 * 1024


def _chunk(tag: bytes, value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + tag + value + struct.pack(">I", zlib.crc32(value, zlib.crc32(tag)))


def _render(page, pdfium) -> str:
    width, height = page.get_size()
    if not all(math.isfinite(dim) and 0.5 <= dim <= 15000 for dim in (width, height)):
        return ""
    scale = min(2.0, (_MAX_DIMENSION - 1) / max(width, height), math.sqrt((_MAX_PIXELS - 3200) / (width * height)))
    bitmap = page.render(scale=scale, rev_byteorder=True, force_bitmap_format=pdfium.raw.FPDFBitmap_BGR)
    try:
        width, height = bitmap.width, bitmap.height
        if width * height > _MAX_PIXELS or max(width, height) > _MAX_DIMENSION:
            return ""
        png = io.BytesIO()
        z = zlib.compressobj(3)
        data = memoryview(bitmap.buffer).cast("B")
        for row in range(height):
            start = row * bitmap.stride
            png.write(z.compress(b"\0"))
            png.write(z.compress(data[start : start + width * 3]))
            if png.tell() > _MAX_PNG_BYTES:
                return ""
        png.write(z.flush())
        if png.tell() > _MAX_PNG_BYTES:
            return ""
        return base64.b64encode(
            b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", png.getvalue()) + _chunk(b"IEND", b"")
        ).decode("ascii")
    finally:
        bitmap.close()


def _read(data: bytes, start: int, count: int, chars: int, scans: int) -> dict:
    import pypdfium2 as pdfium

    result: dict = {"pages": []}
    document = pdfium.PdfDocument(data)
    try:
        total = len(document)
        if start > total:
            return {"total": total, "pages": []}
        result["total"] = total
        for index in range(start - 1, min(start - 1 + count, total)):
            if chars <= 0:
                break
            page = document[index]
            try:
                text_page = page.get_textpage()
                try:
                    amount = min(text_page.count_chars(), chars)
                    text = text_page.get_text_range(0, amount).strip() if amount else ""
                finally:
                    text_page.close()
                record = {"page": index + 1, "text": text[:chars]}
                chars -= len(record["text"])
                if not text and scans > 0:
                    scans -= 1
                    record["png"] = _render(page, pdfium)
                result["pages"].append(record)
            finally:
                page.close()
    finally:
        document.close()
    return result


if __name__ == "__main__":
    maximum, start, count, chars, scans = map(int, sys.argv[1:])
    raw = sys.stdin.buffer.read(maximum + 1)
    if len(raw) > maximum:
        raise SystemExit(2)
    try:
        sys.stdout.buffer.write(json.dumps(_read(raw, start, count, chars, scans), ensure_ascii=False).encode("utf-8"))
    except (RuntimeError, ValueError, OSError):
        raise SystemExit(2) from None
