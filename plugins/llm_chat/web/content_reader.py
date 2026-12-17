"""Read actual public content with resolved source provenance."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import asyncio
from html.parser import HTMLParser
from dataclasses import dataclass, field
from collections.abc import Callable

from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from .policy import URL_MAX_CHARS, WebAccessError, normalize_public_url, normalize_search_text
from .safe_browser import public_browser_page, navigate_public_browser
from .content_http import PublicResponse, fetch_public
from .content_sites import github_page, youtube_page, bilibili_page
from .page_images import PAGE_IMAGE_ATTRIBUTES, PAGE_IMAGE_TEXT_LIMIT, PageImage, PageImages, image_text
from .screenshot_models import WebScreenshotError

if TYPE_CHECKING:
    from entari_plugin_browser import PlaywrightService

    from .exa import ExaWebClient

_HTML = {"", "text/html", "application/xhtml+xml"}
_SKIP = {"script", "style", "template", "noscript", "svg", "nav", "aside", "header", "footer", "form"}
_BLOCK = {"p", "div", "article", "main", "section", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote", "pre"}
_TEXT = {"application/json", "application/xml", "application/ld+json"}


def _accepts(mime: str) -> bool:
    return mime in _HTML | _TEXT or mime.startswith("text/")


def _decode(response: PublicResponse) -> str:
    try:
        return response.body.decode(response.charset or "utf-8", errors="replace")
    except LookupError:
        return response.body.decode("utf-8", errors="replace")


@dataclass(slots=True)
class _Figure:
    images: list[PageImage] = field(default_factory=list)
    caption: str = ""
    in_caption: bool = False


class _ReadableHTML(HTMLParser):
    def __init__(self, limit: int, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.body: list[str] = []
        self.article: list[str] = []
        self.title = ""
        self._body_size = self._article_size = 0
        self._heading = self._body = False
        self._inside_article = 0
        self.images = PageImages(url)
        self._figures: list[_Figure] = []
        self._picture: list[str] | None = None
        self._skip: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip or tag in _SKIP or any(key == "hidden" or (key == "aria-hidden" and value == "true") for key, value in attrs):
            if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
                self._skip.append(tag)
            return
        if tag == "title":
            self._heading = True
        if tag == "body" or tag in _BLOCK:
            self._body = True
        if tag in {"article", "main"}:
            self._inside_article += 1
        if tag == "base":
            self.images.set_base(dict(attrs).get("href"))
        elif tag in {"figure", "figcaption", "picture", "source", "img"}:
            self._observe_image_tag(tag, attrs)
        self._separator(tag)

    def _observe_image_tag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "figure":
            self._figures.append(_Figure())
        elif tag == "figcaption" and self._figures:
            self._figures[-1].in_caption = True
        elif tag == "picture":
            self._picture = []
        elif tag == "source" and self._picture is not None and len(self._picture) < 4:
            values = dict(attrs)
            if values.get("type") not in {"image/avif", "image/svg+xml"}:
                if srcset := values.get("data-srcset") or values.get("data-lazy-srcset") or values.get("srcset"):
                    self._picture.append(srcset)
        elif tag == "img":
            image = self.images.add(dict(attrs), article=bool(self._inside_article), picture=self._picture or ())
            if image is not None and self._figures:
                self._figures[-1].images.append(image)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
            return
        if tag in {"article", "main"}:
            self._inside_article = max(0, self._inside_article - 1)
        if tag == "picture":
            self._picture = None
        elif tag == "figcaption" and self._figures:
            self._figures[-1].in_caption = False
        elif tag == "figure" and self._figures:
            figure = self._figures.pop()
            if caption := image_text(figure.caption):
                for image in figure.images:
                    image["caption"] = caption
        if tag == "title":
            self._heading = False
        self._separator(tag)

    def _separator(self, tag: str) -> None:
        if tag in _BLOCK:
            if self.body and self._body_size < self.limit and self.body[-1] != "\n":
                self.body.append("\n")
                self._body_size += 1
            if self.article and self._inside_article and self._article_size < self.limit and self.article[-1] != "\n":
                self.article.append("\n")
                self._article_size += 1

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._heading:
            self.title = (self.title + data)[:240]
            return
        if not (self._body or self._inside_article):
            return
        data = " ".join(data.split())
        if not data:
            return
        if self._figures and (figure := self._figures[-1]).in_caption:
            remaining = PAGE_IMAGE_TEXT_LIMIT - len(figure.caption)
            if remaining > 0:
                figure.caption += (data + " ")[:remaining]
        if self._body_size < self.limit:
            part = data[: self.limit - self._body_size]
            self.body.append(part + " ")
            self._body_size += len(part) + 1
        if self._inside_article and self._article_size < self.limit:
            part = data[: self.limit - self._article_size]
            self.article.append(part + " ")
            self._article_size += len(part) + 1

    def content(self) -> str:
        candidates = self.article if self._article_size >= 40 else self.body
        return "\n".join(line.strip() for line in "".join(candidates).splitlines() if line.strip())


def _http_page(response: PublicResponse, decoded: str, max_chars: int) -> dict[str, Any] | None:
    if not decoded or not 200 <= response.status < 300:
        return None
    title = ""
    images = None
    if response.mime in _HTML and "<" in decoded:
        parser = _ReadableHTML(max_chars, response.url)
        parser.feed(decoded)
        parser.close()
        content, title = parser.content(), parser.title.strip()
        images = parser.images.values()
    else:
        content = decoded.strip() if "\0" not in decoded else ""
    if not content and not images:
        return None
    result: dict[str, Any] = {
        "url": response.url, "title": title, "content": content[:max_chars], "source_type": "public_http",
    }
    if images:
        result["images"] = images
    return result


async def _browser_page(
    get_browser: Callable[[], PlaywrightService], url: str, deadline: float, max_chars: int,
) -> dict[str, Any] | None:
    timeout = deadline - asyncio.get_running_loop().time()
    if timeout <= 0:
        return None
    try:
        async with (
            asyncio.timeout_at(deadline),
            public_browser_page(
                get_browser(), width=1050, height=850, device_scale_factor=1, request_timeout_seconds=timeout,
            ) as (page, proxy),
        ):
            response = await navigate_public_browser(page, proxy, url, timeout_ms=timeout * 1000)
            if response is None or response.status >= 400 or proxy.main_error is not None:
                return None
            try:
                await page.wait_for_load_state("networkidle", timeout=1800)
            except PlaywrightTimeoutError:
                pass
            proxy.raise_if_budget_exceeded()
            if proxy.main_error is not None or not proxy.main_url or proxy.main_redirect:
                return None
            if normalize_public_url(page.url) != proxy.main_url:
                return None
            extracted = await page.evaluate("""([limit, urlLimit, textLimit, keys]) => {
                const area = document.querySelector('main article, article, main, [role="main"]') || document.body;
                const images = [];
                for (const img of area?.querySelectorAll('img') || []) {
                    if (img.closest('nav, aside, header, footer, form, [hidden], [aria-hidden="true"]')) continue;
                    const attributes = {};
                    for (const key of keys) {
                        const value = img.getAttribute(key);
                        const max = key.endsWith('srcset') ? 4 * urlLimit : urlLimit;
                        if (value && value.length <= max) attributes[key] = value;
                    }
                    if (img.currentSrc.length <= urlLimit) attributes.currentSrc = img.currentSrc;
                    const caption = img.closest('figure')?.querySelector('figcaption')?.textContent || '';
                    images.push({attributes, caption: caption.slice(0, textLimit)});
                }
                return {title: document.title.slice(0, 240), text: area?.innerText.slice(0, limit),
                        base: document.baseURI, images};
            }""", [max_chars, URL_MAX_CHARS, 2 * PAGE_IMAGE_TEXT_LIMIT, PAGE_IMAGE_ATTRIBUTES])
            proxy.raise_if_budget_exceeded()
            if proxy.main_error is not None or normalize_public_url(page.url) != proxy.main_url or proxy.main_redirect:
                return None
            images = PageImages(proxy.main_url)
            images.set_base(extracted["base"])
            for image in extracted["images"]:
                images.add(image["attributes"], article=True, caption=image["caption"])
            content = (extracted.get("text") or "").strip()
            candidates = images.values()
            if content or candidates:
                result: dict[str, Any] = {
                    "url": proxy.main_url, "title": extracted.get("title") or "",
                    "content": content, "source_type": "public_browser",
                }
                if candidates:
                    result["images"] = candidates
                return result
    except (TimeoutError, WebAccessError, WebScreenshotError, PlaywrightError, LookupError, RuntimeError):
        return None
    return None


def _carry_images(result: dict[str, Any], direct: dict[str, Any] | None) -> dict[str, Any]:
    if direct is not None and (images := direct.get("images")):
        result["images"] = images
    return result


async def read_public_page(
    url: str,
    focus: str,
    *,
    timeout: float,
    max_bytes: int,
    max_chars: int,
    get_exa: Callable[[], ExaWebClient] | None,
    get_browser: Callable[[], PlaywrightService] | None,
    render: bool = False,
) -> dict[str, Any]:
    url = normalize_public_url(url)
    focus = normalize_search_text(focus, field="focus")
    if timeout <= 0 or max_chars <= 0:
        raise WebAccessError("Public page reading is disabled by its configured limits")
    if render and get_browser is None:
        raise WebAccessError("Browser rendering is not enabled for public pages")
    deadline = asyncio.get_running_loop().time() + timeout
    # Never send an unchecked short link or DNS/redirect failure to another fetcher.
    response = await fetch_public(url, timeout=min(timeout, 12.0), max_bytes=max_bytes, accepts=_accepts)
    if response.status in {404, 410}:
        raise WebAccessError("The requested public page was not found")
    if render and get_browser is not None:
        if response.mime in _HTML:
            rendered = await _browser_page(get_browser, response.url, deadline, max_chars)
            if rendered is not None:
                return rendered
        raise WebAccessError("The public page could not be read in the browser")
    decoded = _decode(response)
    direct = _http_page(response, decoded, max_chars)
    try:
        async with asyncio.timeout_at(min(deadline, asyncio.get_running_loop().time() + 8)):
            adapter = await github_page(response.url, timeout, max_bytes, max_chars)
            if adapter is None:
                adapter = await bilibili_page(response.url, timeout, max_bytes, max_chars)
            if adapter is None:
                adapter = await youtube_page(response, decoded, timeout, max_bytes, max_chars)
            if adapter is not None:
                return _carry_images(adapter, direct)
    except (WebAccessError, TimeoutError, ValueError):
        pass
    if get_exa is not None:
        try:
            async with asyncio.timeout_at(min(deadline, asyncio.get_running_loop().time() + 7)):
                result = await get_exa().extract(response.url, focus=focus, max_chars=max_chars)
                if result["url"] == response.url and result["content"].strip():
                    return _carry_images({**result, "source_type": "exa"}, direct)
        except (WebAccessError, TimeoutError):
            pass
    if direct is not None and (len(direct["content"]) >= 100 or response.mime not in _HTML):
        return direct
    if get_browser is not None and response.mime in _HTML:
        rendered = await _browser_page(get_browser, response.url, deadline, max_chars)
        if rendered is not None:
            return rendered if rendered.get("images") else _carry_images(rendered, direct)
    if direct is not None:
        return direct
    raise WebAccessError("No readable public page content was available")
