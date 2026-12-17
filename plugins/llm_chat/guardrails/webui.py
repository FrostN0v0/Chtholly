"""Authenticated llm_chat-only WebUI extension for human delivery review."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated
from secrets import token_urlsafe
from collections.abc import Callable

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from entari_plugin_server import get_asgi
import entari_plugin_webui as webui_plugin  # entari: plugin
from entari_plugin_webui.api.deps import require_auth

from .review import ReviewConflict, Reviews
from ..agent_admin import AgentAdminError
from ..agent_webui_api import _read_json, _require_same_origin
from ..core.delivery import DeliveryRejected

_PREFIX = "/api/llm-chat/reviews"
_PAGE = "llm-chat-reviews"
_MENU = f"/extension/{_PAGE}"
_PERMISSION = "llm_chat.reviews.manage"
_ASSETS = Path(__file__).with_name("webui")
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _require_administrator(session=Depends(require_auth)) -> None:
    # Native local mode bypasses login; reviewing group content requires a real session.
    if session is None:
        raise HTTPException(401, "消息审核需要登录管理后台")


def create_review_router(reviews: Reviews) -> APIRouter:
    router = APIRouter(prefix=_PREFIX, dependencies=[Depends(_require_administrator)])

    @router.get("/page", include_in_schema=False)
    async def page() -> HTMLResponse:
        nonce = token_urlsafe(24)
        document = (_ASSETS / "index.html").read_text(encoding="utf-8")
        script = (_ASSETS / "app.js").read_text(encoding="utf-8")
        document = document.replace("__NONCE__", nonce).replace("/* SCRIPT */", script)
        return HTMLResponse(document, headers={
            **_PRIVATE,
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; img-src data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
            ),
        })

    @router.get("/messages")
    async def messages(
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 40,
        pending: bool = False,
    ) -> JSONResponse:
        rows = await reviews.list(offset=offset, limit=limit + 1, active_only=pending)
        next_offset = offset + limit if len(rows) > limit else None
        return JSONResponse({"success": True, "items": rows[:limit], "next_offset": next_offset}, headers=_PRIVATE)

    @router.get("/messages/{ref}/images/{index}")
    async def preview(ref: str, index: int) -> JSONResponse:
        image = reviews.preview(ref, index)
        if image is None:
            return JSONResponse({"success": False, "message": "没有可审核的图片"}, status_code=404, headers=_PRIVATE)
        return JSONResponse({"success": True, "image": image}, headers=_PRIVATE)

    @router.post("/messages/{ref}/decision")
    async def decide(ref: str, request: Request) -> JSONResponse:
        try:
            _require_same_origin(request)
            payload = await _read_json(request, maximum=16 * 1024)
        except AgentAdminError as exc:
            return JSONResponse({"success": False, "message": str(exc)}, status_code=exc.status, headers=_PRIVATE)
        action, text = payload.get("action"), payload.get("text")
        if (not isinstance(action, str) or action not in {"approve", "reject", "modify"}
                or payload.keys() - {"action", "text"}
                or (action == "modify" and (not isinstance(text, str) or len(text) > 4000))
                or (action != "modify" and "text" in payload)):
            return JSONResponse({"success": False, "message": "审核操作或替换文字无效"}, status_code=422, headers=_PRIVATE)
        try:
            result = await reviews.decide(ref, action, text)
        except ReviewConflict as exc:
            return JSONResponse({"success": False, "message": str(exc)}, status_code=409, headers=_PRIVATE)
        except DeliveryRejected:
            return JSONResponse({"success": False, "message": "无法批准该消息或替换文字不符合消息限制"},
                                status_code=422, headers=_PRIVATE)
        return JSONResponse({"success": True, "status": result}, headers=_PRIVATE)

    return router


def install_review_webui(reviews: Reviews) -> Callable[[], None]:
    app = get_asgi()
    if not isinstance(app, FastAPI):
        raise RuntimeError("Group review requires the native Entari WebUI application")
    route_count = len(app.router.routes)
    app.include_router(create_review_router(reviews))
    routes = tuple(app.router.routes[route_count:])
    extension = webui_plugin.webui_extend("llm_chat.reviews")
    extension.add_menu("llm_chat.reviews.name", "mdi:message-check-outline", _MENU, order=48)
    extension.add_page(_PAGE, "llm_chat.reviews.name", "mdi:message-check-outline", f"{_PREFIX}/page",
                       permission=_PERMISSION)
    extension.add_i18n("zh-CN", "llm_chat.reviews.name", "消息审核")
    extension.add_i18n("en-US", "llm_chat.reviews.name", "Message review")
    extension.add_i18n("zh-CN", _PERMISSION, "管理群聊消息审核")
    extension.add_i18n("en-US", _PERMISSION, "Manage group message review")
    extension.add_permission(_PERMISSION, _PERMISSION)
    menu, page = extension.menus[-1], extension.pages[-1]

    def dispose() -> None:
        for route in routes:
            if route in app.router.routes:
                app.router.routes.remove(route)
        extension.menus[:] = [item for item in extension.menus if item is not menu]
        extension.pages[:] = [item for item in extension.pages if item is not page]

    return dispose
