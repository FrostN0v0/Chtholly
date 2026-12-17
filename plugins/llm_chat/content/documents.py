"""Bounded extraction of text, PDF, and Office Open XML/OpenDocument attachments."""

from __future__ import annotations

import re
import sys
import json
import asyncio
from io import BytesIO
from typing import Any
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile
from collections.abc import Iterable
from xml.etree.ElementTree import Element, ParseError, fromstring

from .native import ContentError

_TEXT_EXT = {".txt", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml", ".rst", ".ini"}
_OFFICE_EXT = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
_OFFICE_MIMES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
}
_GENERIC = {"", "application/octet-stream", "binary/octet-stream"}
_TEXT_MIMES = {"application/json", "application/xml", "application/x-yaml", "application/yaml"}
_MAX_ARCHIVE_SIZE = 48 * 1024 * 1024
_MAX_XML_BYTES = 2 * 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 2048
_XLSX_SHEET = re.compile(r"xl/worksheets/sheet([1-9][0-9]{0,4})\.xml")
_PPTX_SLIDE = re.compile(r"ppt/slides/slide([1-9][0-9]{0,4})\.xml")
_XML_DECLARATION = re.compile(br"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)


def accepts_file_mime(mime: str) -> bool:
    return mime.startswith("text/") or mime in _GENERIC | _TEXT_MIMES | _OFFICE_MIMES.keys() | {
        "application/pdf", "application/zip",
    }


def document_type(name: str, mime: str, data: bytes) -> str:
    ext = PurePosixPath(name).suffix.casefold()
    pdf = data.startswith(b"%PDF-")
    if ext == ".pdf" or mime == "application/pdf" or pdf:
        if pdf and mime in _GENERIC | {"application/pdf"} and ext not in _OFFICE_EXT:
            return ".pdf"
    elif ext in _OFFICE_EXT or mime in _OFFICE_MIMES:
        kind = _OFFICE_MIMES.get(mime, ext)
        if ext in _OFFICE_EXT and ext != kind:
            raise ContentError("The attachment name and Office format do not match")
        if data.startswith(b"PK\x03\x04") and mime in _GENERIC | _OFFICE_MIMES.keys() | {"application/zip"}:
            return kind
    elif mime.startswith("text/") or mime in _TEXT_MIMES or (mime in _GENERIC and ext in _TEXT_EXT):
        return ".txt"
    raise ContentError("The attachment format is not supported or does not match its content type")


def text_document(data: bytes, limit: int) -> str:
    try:
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            if encoding == "utf-16":
                raise
            text = data.decode("gb18030")
    except UnicodeDecodeError as exc:
        raise ContentError("The attachment is not recognizable text") from exc
    if any(ord(char) < 32 and char not in "\n\r\t\f" for char in text):
        raise ContentError("The attachment contains binary data instead of text")
    return text.strip()[:limit]


def _local(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _xml(archive: ZipFile, name: str) -> Element:
    info = archive.getinfo(name)
    if info.file_size > _MAX_XML_BYTES:
        raise ContentError("An Office document part exceeds the decompressed size limit")
    with archive.open(info) as stream:
        raw = stream.read(_MAX_XML_BYTES + 1)
    if len(raw) > _MAX_XML_BYTES or b"\0" in raw or _XML_DECLARATION.search(raw):
        raise ContentError("The Office document contains an unsupported XML part")
    return fromstring(raw)


def _text_runs(node: Element, tag: str = "t") -> str:
    return "".join(item.text or "" for item in node.iter() if _local(item) == tag)


def _lines(root: Element, paragraph_tag: str, *, open_document: bool = False) -> Iterable[str]:
    for item in root.iter():
        if _local(item) == paragraph_tag:
            yield "".join(item.itertext()).strip() if open_document else _text_runs(item).strip()


def _worksheet(worksheet: Element, shared: list[str]) -> Iterable[str]:
    for row in worksheet.iter():
        if _local(row) != "row":
            continue
        cells: list[str] = []
        for cell in row:
            value = next((item.text or "" for item in cell if _local(item) == "v"), "")
            if cell.get("t") == "s":
                value = shared[int(value)] if value.isascii() and value.isdecimal() and len(value) <= 7 and int(value) < len(shared) else ""
            elif cell.get("t") == "inlineStr":
                value = _text_runs(cell)
            if value:
                cells.append(f"{cell.get('r', '')}: {value}" if cell.get("r") else value)
        if cells:
            yield " | ".join(cells)


def _bounded_lines(values: Iterable[str], limit: int) -> str:
    lines: list[str] = []
    for value in values:
        if value:
            lines.append(value[:limit])
            limit -= len(lines[-1]) + 1
            if limit <= 0:
                break
    return "\n".join(lines)


def office_document(data: bytes, kind: str, start: int, count: int, chars: int) -> dict[str, Any]:
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_ARCHIVE_ENTRIES or sum(item.file_size for item in entries) > _MAX_ARCHIVE_SIZE:
                raise ContentError("The Office document exceeds the archive expansion limit")
            names = set()
            for item in entries:
                name = item.filename
                if (
                    name in names or name.startswith("/") or "\\" in name or ":" in name
                    or ".." in name.split("/") or item.flag_bits & 1
                    or item.file_size > 200 * max(1, item.compress_size)
                ):
                    raise ContentError("The Office document contains an unsupported archive entry")
                names.add(name)
            if kind == ".docx":
                units = [(1, "word/document.xml")]
                roots = None
                label = "document"
            elif kind in {".odt", ".ods", ".odp"}:
                if archive.getinfo("mimetype").file_size > 128:
                    raise ContentError("The Office document type could not be verified")
                mime = archive.read("mimetype").decode("ascii")
                if _OFFICE_MIMES.get(mime) != kind:
                    raise ContentError("The Office document type could not be verified")
                root = _xml(archive, "content.xml")
                target = {".odt": "text", ".ods": "table", ".odp": "page"}[kind]
                roots = [node for node in root.iter() if _local(node) == target]
                units = [(number, "") for number in range(1, len(roots) + 1)]
                label = {".odt": "document", ".ods": "sheet", ".odp": "slide"}[kind]
            else:
                pattern = _XLSX_SHEET if kind == ".xlsx" else _PPTX_SLIDE
                units = sorted((int(match[1]), name) for name in names if (match := pattern.fullmatch(name)))
                roots = None
                label = "sheet" if kind == ".xlsx" else "slide"
            if not units:
                raise ContentError("The Office document does not expose readable parts")
            if start > len(units):
                raise ContentError("The requested document position does not exist")
            shared = []
            if kind == ".xlsx" and "xl/sharedStrings.xml" in names:
                shared = [_text_runs(item) for item in _xml(archive, "xl/sharedStrings.xml") if _local(item) == "si"]
            parts = []
            for offset, (number, name) in enumerate(units[start - 1 : start - 1 + count], start - 1):
                root = roots[offset] if roots is not None else _xml(archive, name)
                lines = _worksheet(root, shared) if kind == ".xlsx" else _lines(root, "p", open_document=roots is not None)
                text = _bounded_lines(lines, chars)
                parts.append({"position": offset + 1, "label": label, "source_part": name or str(number), "text": text})
                chars -= len(text)
                if chars <= 0:
                    break
            return {"total_positions": len(units), "parts": parts}
    except (BadZipFile, KeyError, UnicodeError, ParseError, NotImplementedError, OSError) as exc:
        raise ContentError("The Office document could not be parsed") from exc


async def pdf_document(data: bytes, start: int, count: int, chars: int, scans: int) -> dict[str, Any]:
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).with_name("_pdf_worker.py")),
        str(len(data)), str(start), str(count), str(chars), str(scans),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        result, _ = await worker.communicate(data)
    finally:
        if worker.returncode is None:
            try:
                worker.kill()
            except ProcessLookupError:
                pass
            await worker.wait()
    if worker.returncode:
        raise ContentError("The PDF is invalid, encrypted, or could not be read")
    try:
        payload = json.loads(result)
    except (ValueError, RecursionError) as exc:
        raise ContentError("The PDF could not be read") from exc
    if start > payload["total"]:
        raise ContentError("The requested PDF page does not exist")
    return payload
