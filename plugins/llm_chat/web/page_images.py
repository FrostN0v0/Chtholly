"""Collect public image candidates from a page already in memory, without fetching images."""

from __future__ import annotations

import re
from typing import NotRequired, TypedDict
from urllib.parse import urljoin
from collections.abc import Iterator, Mapping, Sequence

from .policy import URL_MAX_CHARS, WebAccessError, normalize_public_url

PAGE_IMAGE_TEXT_LIMIT = 160
PAGE_IMAGE_ATTRIBUTES = (
    "src", "srcset", "data-original", "data-src", "data-lazy-src", "data-srcset", "data-lazy-srcset", "alt",
    "width", "height",
)
_IMAGE_SRCSET = ("data-srcset", "data-lazy-srcset", "srcset")
_IMAGE_SOURCE = ("data-src", "data-lazy-src", "currentSrc", "src")
_URL_TOKEN = re.compile(r"[^,\s]\S*")
_SIZE = re.compile(r"([0-9]{1,6}(?:\.[0-9]{1,3})?)[wx]")


class PageImage(TypedDict):
    url: str
    alt: NotRequired[str]
    caption: NotRequired[str]


def _srcset(value: str) -> Iterator[tuple[float, str]]:
    # A URL token can contain a comma (including inside a data URI or a query).
    offset = 0
    for _ in range(16):
        token = _URL_TOKEN.search(value, offset)
        if token is None:
            return
        url = token[0]
        offset = token.end()
        if url.endswith(","):
            yield 1, url.rstrip(",")
            continue
        comma = value.find(",", offset)
        end = len(value) if comma == -1 else comma
        descriptor = value[offset:end].strip()
        offset = end + 1
        if not descriptor:
            yield 1, url
        elif match := _SIZE.fullmatch(descriptor):
            if size := float(match[1]):
                yield size, url


def _sources(attributes: Mapping[str, str | None], picture: Sequence[str]) -> Iterator[str]:
    if original := attributes.get("data-original"):
        yield original
    for key in _IMAGE_SRCSET:
        if srcset := attributes.get(key):
            for _, url in sorted(_srcset(srcset), key=lambda item: item[0], reverse=True):
                yield url
    for srcset in picture:
        for _, url in sorted(_srcset(srcset), key=lambda item: item[0], reverse=True):
            yield url
    for key in _IMAGE_SOURCE:
        if source := attributes.get(key):
            yield source


def image_text(value: str) -> str:
    return " ".join(value[: PAGE_IMAGE_TEXT_LIMIT * 2].split())[:PAGE_IMAGE_TEXT_LIMIT].strip()


class PageImages:
    def __init__(self, url: str) -> None:
        self._base = url
        self._has_base = False
        self._article: dict[str, PageImage] = {}
        self._body: dict[str, PageImage] = {}

    def set_base(self, href: str | None) -> None:
        if self._has_base or not href:
            return
        self._has_base = True
        try:
            self._base = urljoin(self._base, href)
        except ValueError:
            self._base = href

    def add(
        self, attributes: Mapping[str, str | None], *, article: bool, picture: Sequence[str] = (), caption: str = "",
    ) -> PageImage | None:
        target = self._article if article else self._body
        if not article and self._article:
            return None
        for dimension in (attributes.get("width"), attributes.get("height")):
            if dimension in {"0", "1"}:
                return None
        for source in _sources(attributes, picture):
            source = source.strip()
            if not source or len(source) > URL_MAX_CHARS or source.startswith("#"):
                continue
            try:
                url = normalize_public_url(urljoin(self._base, source))
            except (ValueError, WebAccessError):
                continue
            if url == self._base:
                continue
            if url in target:
                return None
            result: PageImage = {"url": url}
            if alt := image_text(attributes.get("alt") or ""):
                result["alt"] = alt
            if caption := image_text(caption):
                result["caption"] = caption
            target[url] = result
            return result
        return None

    def values(self) -> list[PageImage]:
        return list((self._article or self._body).values())
