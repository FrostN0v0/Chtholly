"""Convert local text/image messages to provider-independent Agno inputs."""

from __future__ import annotations

from base64 import b64decode
from collections.abc import Mapping, Sequence
from typing import Any

from agno.media import Image
from agno.models.message import Message


def _image(source: object) -> Image:
    if not isinstance(source, Mapping) or not isinstance(source.get("url"), str):
        raise ValueError("Image content requires a string URL")
    url = source["url"]
    detail = source.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError("Image detail must be a string")
    if url.startswith("data:"):
        header, separator, encoded = url.partition(",")
        if not separator or not header.endswith(";base64") or not header[5:].startswith("image/"):
            raise ValueError("Native image input requires an image base64 data URL")
        return Image(content=b64decode(encoded, validate=True), mime_type=header[5:-7], detail=detail)
    return Image(url=url, detail=detail)


def normalize_model_messages(messages: Sequence[Mapping[str, Any]]) -> list[Message]:
    """Keep native metadata while separating text and pixels for every provider.

    Local chat history uses OpenAI-shaped blocks for token accounting. Native
    providers such as Gemini consume Message.images instead of those blocks.
    Provider-specific assistant blocks remain untouched.
    """
    result: list[Message] = []
    for source in messages:
        value = dict(source)
        if value.get("role") == "tool" and not value.get("tool_name") and value.get("name"):
            value["tool_name"] = value["name"]
        content = value.get("content")
        if isinstance(content, list) and all(
            isinstance(part, Mapping) and part.get("type") in {"text", "image_url"} for part in content
        ):
            text: list[str] = []
            images = list(value.get("images") or ())
            for part in content:
                if part["type"] == "image_url":
                    images.append(_image(part.get("image_url")))
                elif isinstance(part.get("text"), str):
                    text.append(part["text"])
                else:
                    raise ValueError("Text content must be a string")
            value["content"] = "\n".join(text)
            if images:
                value["images"] = images
        result.append(Message.model_validate(value))
    return result
