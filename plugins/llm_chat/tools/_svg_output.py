"""Validate native SVG bytes and prepare an inert, generation-local file attachment."""

from __future__ import annotations

import re
from typing import NoReturn
from xml.parsers import expat

from satori import File
from arclet.entari import Session

from ..core.types import JSONType
from ..core.delivery import DeliveryError
from ..prepared_media import prepare_media
from ..core.image_source import IMAGE_FETCH_MAX_BYTES, _decode_inline_base64
from ..core.media_delivery import ImageProvenance

_SVG_NAMESPACE = "http://www.w3.org/2000/svg"
_XLINK_NAMESPACE = "http://www.w3.org/1999/xlink"
_XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
# A positive element list excludes scripting, animation, foreign content and raster inputs,
# including feImage. Ordinary geometry, text, gradients, masks and vector filters remain intact.
_VECTOR_ELEMENTS = frozenset(
    {
        "svg", "g", "defs", "symbol", "use", "switch", "title", "desc", "style",
        "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
        "text", "tspan", "textPath", "linearGradient", "radialGradient", "stop",
        "pattern", "clipPath", "mask", "marker", "filter", "feBlend", "feColorMatrix",
        "feComponentTransfer", "feComposite", "feConvolveMatrix", "feDiffuseLighting",
        "feDisplacementMap", "feDistantLight", "feDropShadow", "feFlood", "feFuncA",
        "feFuncB", "feFuncG", "feFuncR", "feGaussianBlur", "feMerge", "feMergeNode",
        "feMorphology", "feOffset", "fePointLight", "feSpecularLighting", "feSpotLight",
        "feTile", "feTurbulence",
    }
)
_RESOURCE_ATTRIBUTES = frozenset(
    {
        "fill", "stroke", "filter", "clip-path", "mask", "cursor", "color-profile",
        "marker", "marker-start", "marker-mid", "marker-end",
    }
)
_CSS_IDENTIFIER = re.compile(r"[a-zA-Z_-][a-zA-Z0-9_-]*")
_CSS_COMMENT_OR_STRING = re.compile(r"/\*.*?(?:\*/|\Z)|\"[^\"]*\"|'[^']*'", re.DOTALL)
_CSS_URL = re.compile(r"\(\s*(?:\"([^\"]*)\"|'([^']*)'|([^)'\"\s]+))\s*\)")
_INTERNAL_FRAGMENT = re.compile(r"#[^\s'\"()<>\x00-\x1f\x7f]+\Z")
_INDIRECT_CSS_FUNCTIONS = frozenset(
    {"expression", "image", "image-set", "-webkit-image-set", "src", "paint", "element", "cross-fade", "attr"}
)


def _reject_svg(*_args: object) -> NoReturn:
    raise DeliveryError("SVG output contains unsupported active or external content")


def _fragment(value: str) -> bool:
    return _INTERNAL_FRAGMENT.fullmatch(value.strip()) is not None


def _remove_css_comment(match: re.Match[str]) -> str:
    value = match.group()
    if not value.startswith("/*"):
        return value
    if not value.endswith("*/"):
        _reject_svg()
    return ""


def _validate_css(value: str) -> None:
    """Inspect CSS without applying it; only direct internal-fragment URLs are accepted.

    Escaped CSS tokens and at-rules are deliberately unsupported, avoiding alternate
    spellings of resource/animation constructs without introducing a runtime CSS engine.
    Quoted font names, ordinary selectors and static vector declarations are preserved.
    """

    if "\\" in value:
        _reject_svg()
    value = _CSS_COMMENT_OR_STRING.sub(_remove_css_comment, value)
    index = 0
    while index < len(value):
        character = value[index]
        if character in {"'", '"'}:
            end = value.find(character, index + 1)
            if end < 0 or any(char in "\r\n\f" for char in value[index + 1 : end]):
                _reject_svg()
            index = end + 1
            continue
        if character == "@":
            _reject_svg()
        identifier = _CSS_IDENTIFIER.match(value, index)
        if identifier is None:
            index += 1
            continue
        name = identifier.group().casefold()
        following = identifier.end()
        while following < len(value) and value[following].isspace():
            following += 1
        if following < len(value) and value[following] == ":" and (
            name in {"behavior", "-moz-binding"} or name.startswith(("animation", "transition"))
        ):
            _reject_svg()
        if following < len(value) and value[following] == "(":
            if name in _INDIRECT_CSS_FUNCTIONS:
                _reject_svg()
            if name == "url":
                url = _CSS_URL.match(value, following)
                if url is None or not _fragment(next(group for group in url.groups() if group is not None)):
                    _reject_svg()
                index = url.end()
                continue
        index = identifier.end()


def _split_name(name: str) -> tuple[str, str]:
    namespace, separator, local = name.rpartition("}")
    return (namespace, local) if separator else ("", name)


def _validate_svg_bytes(data: bytes) -> None:
    if not isinstance(data, bytes) or not data or len(data) > IMAGE_FETCH_MAX_BYTES:
        raise DeliveryError("SVG output is empty or exceeds the delivery size limit")
    try:
        data.decode("utf-8", errors="strict")
    except UnicodeError:
        raise DeliveryError("SVG output is not valid UTF-8 XML") from None

    parser = expat.ParserCreate(namespace_separator="}")
    stack: list[str] = []
    style_parts: list[str] = []
    has_root = False

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal has_root
        namespace, local = _split_name(name)
        if namespace not in {"", _SVG_NAMESPACE} or local not in _VECTOR_ELEMENTS:
            _reject_svg()
        if not stack:
            if has_root or local != "svg":
                raise DeliveryError("SVG output must have an SVG document root")
            has_root = True
        elif stack[-1] == "style":
            _reject_svg()
        for attribute, value in attributes.items():
            attribute_namespace, attribute_name = _split_name(attribute)
            lowered = attribute_name.casefold()
            if lowered.startswith("on") or lowered in {"src", "base"}:
                _reject_svg()
            if attribute_namespace == _XML_NAMESPACE:
                if attribute_name not in {"lang", "space"}:
                    _reject_svg()
            elif attribute_namespace == _XLINK_NAMESPACE:
                if attribute_name != "href":
                    _reject_svg()
            elif attribute_namespace:
                _reject_svg()
            if lowered == "href" and not _fragment(value):
                _reject_svg()
            if lowered == "style" or lowered in _RESOURCE_ATTRIBUTES:
                _validate_css(value)
            if local == "style" and lowered == "type" and value.strip().casefold() != "text/css":
                _reject_svg()
        stack.append(local)

    def end(_name: str) -> None:
        if stack.pop() == "style":
            _validate_css("".join(style_parts))
            style_parts.clear()

    def text(value: str) -> None:
        if stack and stack[-1] == "style":
            style_parts.append(value)

    def declaration(version: str, encoding: str | None, _standalone: int) -> None:
        if version != "1.0" or (encoding is not None and encoding.casefold() not in {"utf-8", "utf8"}):
            raise DeliveryError("SVG output must use UTF-8 XML 1.0")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.XmlDeclHandler = declaration
    parser.StartDoctypeDeclHandler = _reject_svg
    parser.EntityDeclHandler = _reject_svg
    parser.ExternalEntityRefHandler = _reject_svg
    parser.ProcessingInstructionHandler = _reject_svg
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(data, True)
    except (expat.ExpatError, UnicodeError, LookupError):
        raise DeliveryError("SVG output is not valid UTF-8 XML") from None
    if not has_root:
        raise DeliveryError("SVG output must have an SVG document root")


def decode_svg_source(source: str) -> bytes:
    """Decode only a bounded official provider base64 payload; never fetch or rewrite it."""

    if not isinstance(source, str) or not source.startswith("base64://"):
        raise DeliveryError("SVG output requires a provider base64 payload")
    data = _decode_inline_base64(source[9:])
    if data is None:
        raise DeliveryError("SVG output base64 is invalid or exceeds the delivery size limit")
    _validate_svg_bytes(data)
    return data


def prepare_svg_file(
    session: Session,
    data: bytes,
    *,
    tool_name: str,
    provenance: ImageProvenance | None,
) -> dict[str, JSONType]:
    """Retain original validated SVG as a file, without image registration or delivery."""

    _validate_svg_bytes(data)
    try:
        element = File.of(raw=data, mime="image/svg+xml", name="generated.svg")
    except (TypeError, ValueError):
        raise DeliveryError("SVG output could not be prepared as a file") from None
    result = prepare_media(
        session,
        element,
        byte_count=len(data),
        tool_name=tool_name,
        history_marker="[发送了文件]",
        provenance=provenance,
        metadata={"output_format": "svg", "filename": "generated.svg", "mime": "image/svg+xml"},
    )
    result.update(
        {
            "output_format": "svg",
            "filename": "generated.svg",
            "mime": "image/svg+xml",
            "guidance": (
                "Not sent or confirmed. This is an SVG file, not an inline image. "
                "Deliver it with a standalone send_msg call containing only this media_ref's media segment. "
                "Do not combine it with text or other media. The media_ref expires after this generation."
            ),
        }
    )
    return result


__all__ = ["decode_svg_source", "prepare_svg_file"]
