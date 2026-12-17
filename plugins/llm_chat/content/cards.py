"""Extract only display metadata and explicit destinations from known card schemas."""

from __future__ import annotations

import re
import json
from urllib.parse import urlsplit
from collections.abc import Mapping
from xml.etree.ElementTree import Element, ParseError, fromstring

from ..web.policy import WebAccessError, normalize_public_url

_MAX_CARD_CHARS = 32_000
_APP_METADATA = {
    "com.tencent.miniapp_01": ("detail_1",),
    "com.tencent.structmsg": ("news",),
    "com.tencent.tuwen.lua": ("news", "detail_1"),
    "com.tencent.video.qq": ("video", "news"),
    "com.tencent.music": ("music",),
    "com.tencent.qqmusic": ("music",),
}
_XML_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_URL_FIELDS = ("url", "jumpUrl", "jump_url", "qqdocurl", "targetUrl", "href")


def safe_link(value: object) -> str:
    if not isinstance(value, str) or any(ord(char) < 32 or char == "\\" for char in value):
        return ""
    try:
        return normalize_public_url(value)
    except WebAccessError:
        return ""


def _display(value: object) -> str:
    return " ".join(value.split())[:240] if isinstance(value, str) else ""


def _metadata(data: Mapping[str, object]) -> tuple[str, str, str]:
    title = _display(data.get("title"))
    description = _display(data.get("desc") or data.get("description") or data.get("summary"))
    link = next((url for field in _URL_FIELDS if (url := safe_link(data.get(field)))), "")
    return title, description, link


def _json_metadata(raw: object) -> tuple[str, str, str]:
    if isinstance(raw, str):
        if len(raw) > _MAX_CARD_CHARS:
            return "", "", ""
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return "", "", ""
    if not isinstance(raw, Mapping):
        return "", "", ""
    app = raw.get("app")
    meta = raw.get("meta")
    if isinstance(app, str) and isinstance(meta, Mapping):
        for key in _APP_METADATA.get(app, ()):
            data = meta.get(key)
            if isinstance(data, Mapping):
                title, description, link = _metadata(data)
                if title or description or link:
                    return title, description, link
    return "", "", ""


def _xml_card(raw: object) -> Element | None:
    if not isinstance(raw, str) or len(raw) > _MAX_CARD_CHARS or _XML_DECLARATION.search(raw):
        return None
    try:
        root = fromstring(raw)
    except ParseError:
        return None
    return root if root.tag in {"msg", "message"} else None


def _xml_metadata(raw: object) -> tuple[str, str, str]:
    root = _xml_card(raw)
    if root is None:
        return "", "", ""
    return _metadata({"url": root.get("url"), "title": root.findtext(".//title"), "summary": root.findtext(".//summary")})


def forward_card_id(kind: str, data: Mapping[str, object]) -> str:
    """A QQ multimsg card is a forward, not a general rich link."""
    raw = data.get("data", data)
    if kind == "xml":
        root = _xml_card(raw)
        identifier = root.get("m_resid", "") if root is not None and root.get("serviceID") == "35" else ""
        return identifier if re.fullmatch(r"[A-Za-z0-9_+/=.-]{1,256}", identifier) else ""
    if kind != "json":
        return ""
    if isinstance(raw, str) and len(raw) <= _MAX_CARD_CHARS:
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return ""
    if not isinstance(raw, Mapping) or raw.get("app") != "com.tencent.multimsg":
        return ""
    meta = raw.get("meta")
    detail = meta.get("detail") if isinstance(meta, Mapping) else None
    identifier = detail.get("resid") if isinstance(detail, Mapping) else None
    return identifier if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_+/=.-]{1,256}", identifier) else ""


def render_card(kind: str, data: Mapping[str, object]) -> str:
    if kind == "link":
        title, description, link = _metadata(data)
    elif kind in {"share", "music", "embed"}:
        title, description, link = _metadata(data)
    elif kind == "json":
        title, description, link = _json_metadata(data.get("data", data))
    elif kind == "xml":
        title, description, link = _xml_metadata(data.get("data"))
    else:
        return ""
    if not (title or description or link):
        return ""
    # Do not pass an incidental image, icon, preview, or arbitrary nested URI as the destination.
    if link and urlsplit(link).path.endswith((".png", ".jpg", ".webp")) and kind == "embed":
        link = ""
    return " — ".join(dict.fromkeys(text for text in (title, description, link) if text))
