"""Render Mermaid inside an isolated page using the locked local distribution."""

from __future__ import annotations

import re
import asyncio
from pathlib import Path
from utils.mermaid_assets import MERMAID_DIST, MERMAID_ENTRY
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from collections.abc import Callable

from arclet.entari import Session
from playwright.async_api import Error as PlaywrightError, Route, WebSocketRoute
from arclet.entari.plugin.model import PluginDispatcher

from ._registration import register_tool
from ._rendering import (
    DEFAULT_RENDER_WIDTH,
    MAX_RENDER_SOURCE_CHARS,
    RENDER_TIMEOUT_SECONDS,
    normalize_render_width,
    prepare_image_bytes,
)
from ..core.types import JSONType
from ..core.delivery import DeliveryError

if TYPE_CHECKING:
    from entari_plugin_browser import PlaywrightService

_ORIGIN = "https://mermaid-render.invalid"
_MAX_HEIGHT = 4096
_MAX_EDGES = 500
_PACKAGE_PATH = re.compile(r"/[A-Za-z0-9_./-]+\.(?:m?js|woff2?)\Z")
_DIRECTIVE = re.compile(r"(?m)^\s*%%\s*\{")
_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; font-src 'self' data:; img-src data:">
<style>body{margin:0;color:#151923;background:white}#diagram{display:inline-block;padding:12px}svg{display:block}</style>
</head><body><div id="diagram"></div></body></html>"""


async def _render_diagram(browser: PlaywrightService, source: str, width: int, *, dist: Path = MERMAID_DIST) -> bytes:
    dist = dist.resolve()
    if not (dist / MERMAID_ENTRY).is_file():
        raise DeliveryError("Mermaid is not installed; run python -m scripts.install_mermaid_assets")
    if not source.strip() or len(source) > MAX_RENDER_SOURCE_CHARS:
        raise DeliveryError("Mermaid source is empty or exceeds the size limit")
    if source.lstrip().startswith("---") or _DIRECTIVE.search(source):
        raise DeliveryError("Mermaid configuration directives are not accepted")

    async def local_distribution(route: Route) -> None:
        target = urlsplit(route.request.url)
        if f"{target.scheme}://{target.netloc}" != _ORIGIN or route.request.method != "GET" or target.query:
            await route.abort()
            return
        if target.path == "/":
            await route.fulfill(content_type="text/html; charset=utf-8", body=_HTML)
            return
        if _PACKAGE_PATH.fullmatch(target.path):
            path = (dist / target.path[1:]).resolve()
            if path.is_relative_to(dist) and path.is_file():
                await route.fulfill(path=path)
                return
        await route.abort()

    async def deny_socket(route: WebSocketRoute) -> None:
        await route.close(code=1008)

    error: BaseException | None = None
    result: bytes | None = None
    try:
        async with asyncio.timeout(RENDER_TIMEOUT_SECONDS):
            async with browser.page(
                use_global_context=False, without_new_context=False, viewport={"width": width, "height": 720},
                device_scale_factor=1.5, locale="zh-CN", accept_downloads=False, service_workers="block",
                color_scheme="light", reduced_motion="reduce",
            ) as page:
                try:
                    await page.context.route("**/*", local_distribution)
                    await page.context.route_web_socket("**/*", deny_socket)
                    await page.goto(_ORIGIN + "/", wait_until="domcontentloaded")
                    await page.evaluate(
                        """async ({source, entry, width, height, maxTextSize, maxEdges}) => {
                            const {default: mermaid} = await import(entry);
                            mermaid.initialize({startOnLoad:false, securityLevel:'strict', htmlLabels:false,
                                                maxTextSize, maxEdges, suppressErrorRendering:true});
                            const {svg} = await mermaid.render('result', source);
                            const container = document.getElementById('diagram');
                            container.innerHTML = svg;
                            const image = container.querySelector('svg');
                            const vb = image?.viewBox.baseVal;
                            if (!vb || vb.width <= 0 || vb.height <= 0) throw new Error('Invalid SVG');
                            const w = Math.min(vb.width, width - 24);
                            const h = vb.height * w / vb.width;
                            if (!Number.isFinite(h) || h > height - 24) throw new Error('Diagram is too tall');
                            image.style.width = `${Math.ceil(w)}px`;
                            image.style.height = `${Math.ceil(h)}px`;
                        }""",
                        {"source": source, "entry": f"/{MERMAID_ENTRY}", "width": width, "height": _MAX_HEIGHT,
                         "maxTextSize": MAX_RENDER_SOURCE_CHARS, "maxEdges": _MAX_EDGES},
                    )
                    result = await page.locator("#diagram").screenshot(type="png", animations="disabled")
                except (Exception, asyncio.CancelledError) as exc:
                    # The upstream page context can suppress exceptions during disposal.
                    error = exc
            if error is not None:
                raise error
    except (PlaywrightError, TimeoutError):
        raise DeliveryError("Mermaid could not render this diagram") from None
    if result is None:
        raise DeliveryError("Mermaid returned no image")
    return result


def register_render_mermaid(
    dispatcher: PluginDispatcher[JSONType],
    get_browser: Callable[[], PlaywrightService],
    warn: Callable[[str], object],
):
    async def render_mermaid(session: Session, source: str, width: int = DEFAULT_RENDER_WIDTH) -> dict[str, JSONType]:
        """Render a Mermaid diagram to one media_ref for send_msg. Pass Mermaid source without Markdown fences."""
        data = await _render_diagram(get_browser(), source, normalize_render_width(width))
        return await prepare_image_bytes(session, data, warn=warn, tool_name="render_mermaid")

    return register_tool(dispatcher, render_mermaid)
