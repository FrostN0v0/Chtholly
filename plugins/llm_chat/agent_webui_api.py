"""Authenticated FastAPI routes for AgentEvent session administration."""

from __future__ import annotations

import json
from typing import Annotated
from pathlib import Path
from secrets import token_urlsafe
from collections.abc import Mapping, Callable

from urllib.parse import urlsplit
from fastapi import Query, Depends, Request, APIRouter
from fastapi.routing import APIRoute
from fastapi.responses import Response, FileResponse, HTMLResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler

from utils.webui_theme import themed_assets

from .agent_admin import AgentAdminError, AgentAdminService

_API_PREFIX = "/api/llm-chat/sessions"
_ASSET_FILES = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "companion.css": "text/css; charset=utf-8",
    "companion.js": "text/javascript; charset=utf-8",
    "navigation.js": "text/javascript; charset=utf-8",
    "settings.js": "text/javascript; charset=utf-8",
    "activity.css": "text/css; charset=utf-8",
    "activity.js": "text/javascript; charset=utf-8",
}
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}
AuthDependency = Callable[..., object]


def _error_response(exc: AgentAdminError) -> JSONResponse:
    return JSONResponse(
        {"success": False, "code": exc.code, "message": str(exc)},
        status_code=exc.status,
    )


async def _read_json(request: Request, *, maximum: int = 8192) -> Mapping[str, object]:
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > maximum:
        raise AgentAdminError("Request body is too large", code="request_too_large", status=413)
    body = await request.body()
    if len(body) > maximum:
        raise AgentAdminError("Request body is too large", code="request_too_large", status=413)
    try:
        payload = json.loads(body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise AgentAdminError("Request body must be valid JSON", code="invalid_json") from None
    if not isinstance(payload, Mapping):
        raise AgentAdminError("Request body must be a JSON object", code="invalid_json")
    return payload


def _require_same_origin(request: Request) -> None:
    def origin(value: str):
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError
        return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        if origin(request.headers.get("origin", "")) != origin(str(request.base_url)):
            raise ValueError
        if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
            raise ValueError
    except ValueError:
        raise AgentAdminError("需要同源浏览器请求", code="origin_rejected", status=403) from None


class _AgentSessionsRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_response(request: Request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                response = await http_exception_handler(request, exc)
            except RequestValidationError as exc:
                response = await request_validation_exception_handler(request, exc)
            if "/assets/" not in request.url.path:
                response.headers.setdefault("Cache-Control", "private, no-store")
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
            return response

        return private_response


def create_agent_sessions_router(
    service: AgentAdminService,
    *,
    asset_dir: Path,
    auth_dependency: AuthDependency | None = None,
) -> APIRouter:
    dependencies = [Depends(auth_dependency)] if auth_dependency is not None else []
    router = APIRouter(
        prefix=_API_PREFIX, tags=["agent-sessions"], dependencies=dependencies, route_class=_AgentSessionsRoute
    )

    @router.get("/page", include_in_schema=False, response_model=None)
    async def page() -> HTMLResponse | JSONResponse:
        nonce = token_urlsafe(24)
        try:
            document = (asset_dir / "index.html").read_text(encoding="utf-8")
            stylesheet, script = themed_assets(
                asset_dir,
                script_names=("content.js", "charts.js", "companion.js", "navigation.js", "activity.js", "settings.js", "app.js"),
                style_names=("app.css", "content.css", "charts.css", "companion.css", "activity.css"),
            )
        except (OSError, UnicodeError):
            return JSONResponse(
                {"success": False, "code": "page_unavailable", "message": "Agent sessions page is unavailable"},
                status_code=503,
                headers=_PAGE_HEADERS,
            )
        # Native WebUI frames have an opaque origin: embed trusted assets and use its API bridge.
        document = document.replace("<!-- SESSION_STYLES -->", f'<style nonce="{nonce}">{stylesheet}</style>')
        document = document.replace("<!-- SESSION_SCRIPT -->", f'<script nonce="{nonce}">{script}</script>')
        headers = dict(_PAGE_HEADERS)
        headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; img-src 'self' blob:; base-uri 'none'; object-src 'none'; "
            "frame-ancestors 'self'; form-action 'none'"
        )
        return HTMLResponse(document, headers=headers)

    @router.get("/assets/{asset_name}", include_in_schema=False, response_model=None)
    async def asset(asset_name: str) -> FileResponse | JSONResponse:
        media_type = _ASSET_FILES.get(asset_name)
        path = asset_dir / asset_name
        if media_type is None or not path.is_file():
            return JSONResponse(
                {"success": False, "code": "asset_not_found", "message": "Asset was not found"},
                status_code=404,
            )
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})

    @router.get("/scopes", response_model=None)
    async def scopes(
        limit: Annotated[int, Query(ge=1, le=100)] = 40,
        cursor: Annotated[str, Query(max_length=1500)] = "",
        search: Annotated[str, Query(max_length=200)] = "",
    ) -> dict[str, object] | JSONResponse:
        try:
            return {"success": True, **await service.list_scopes(limit, cursor=cursor, search=search)}
        except AgentAdminError as exc:
            return _error_response(exc)

    @router.get("/scopes/{scope_ref}/sessions", response_model=None)
    async def sessions(
        scope_ref: str,
        limit: Annotated[int, Query(ge=1, le=100)] = 40,
        purpose: Annotated[str, Query(max_length=32)] = "",
        cursor: Annotated[str, Query(max_length=1500)] = "",
        text: Annotated[str, Query(max_length=200)] = "",
        member: Annotated[str, Query(max_length=200)] = "",
        start: Annotated[str, Query(max_length=10)] = "",
        end: Annotated[str, Query(max_length=10)] = "",
    ) -> dict[str, object] | JSONResponse:
        try:
            page = await service.list_sessions(scope_ref, limit, purpose=purpose, cursor=cursor,
                                               text=text, member=member, start=start, end=end)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, **page}

    @router.get("/scopes/{scope_ref}/settings", response_model=None)
    async def scope_settings(scope_ref: str) -> Response:
        try:
            item = await service.scope_settings(scope_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return JSONResponse({"success": True, "item": item}, headers={"ETag": item["etag"]})

    @router.put("/scopes/{scope_ref}/settings", response_model=None)
    async def save_scope_settings(scope_ref: str, request: Request) -> Response:
        try:
            _require_same_origin(request)
            etag = request.headers.get("if-match")
            if not etag:
                raise AgentAdminError("保存需要当前设置版本", code="precondition_required", status=428)
            payload = await _read_json(request)
            item = await service.update_scope_settings(scope_ref, dict(payload), etag=etag)
        except AgentAdminError as exc:
            return _error_response(exc)
        return JSONResponse({"success": True, "item": item}, headers={"ETag": item["etag"]})

    @router.post("/scopes/{scope_ref}/triggers/dry-run", response_model=None)
    async def preview_trigger(scope_ref: str, request: Request) -> Response:
        try:
            _require_same_origin(request)
            sample = await _read_json(request)
            result = await service.preview_group_trigger(scope_ref, sample)
        except AgentAdminError as exc:
            return _error_response(exc)
        return JSONResponse({"success": True, "item": result}, headers={"Cache-Control": "no-store"})

    @router.get("/scopes/{scope_ref}/reviews", response_model=None)
    async def companion_reviews(
        scope_ref: str,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        cursor: Annotated[str, Query(max_length=1500)] = "",
        persona_key: Annotated[str, Query(max_length=200)] = "",
        status: Annotated[str, Query(max_length=32)] = "",
    ) -> dict[str, object] | JSONResponse:
        try:
            page = await service.companion_reviews(
                scope_ref, limit=limit, cursor=cursor, persona_key=persona_key, status=status
            )
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, **page}

    @router.get("/scopes/{scope_ref}/reviews/{review_ref}", response_model=None)
    async def companion_review_detail(scope_ref: str, review_ref: str) -> dict[str, object] | JSONResponse:
        try:
            item = await service.companion_review_detail(scope_ref, review_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.get("/sessions/{session_ref}", response_model=None)
    async def session_detail(session_ref: str) -> dict[str, object] | JSONResponse:
        try:
            item = await service.session_detail(session_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.get("/sessions/{session_ref}/turns", response_model=None)
    async def turns(
        session_ref: str,
        limit: Annotated[int | None, Query(ge=1, le=100)] = None,
        view: Annotated[str, Query(max_length=32)] = "",
        cursor: Annotated[str, Query(max_length=1500)] = "",
        after: Annotated[str, Query(max_length=1500)] = "",
    ) -> dict[str, object] | JSONResponse:
        try:
            if view in {"activity", "conversation"}:
                return {
                    "success": True,
                    **await service.list_activity(
                        session_ref, limit=50 if limit is None else limit, cursor=cursor, after=after, view=view
                    ),
                }
            if view or cursor or after:
                raise AgentAdminError("Unknown turns view", code="invalid_view")
            items = await service.list_turns(session_ref, 50 if limit is None else limit)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "items": items}

    @router.get("/sessions/{session_ref}/messages/{message_ref}", response_model=None)
    async def message_detail(
        session_ref: str, message_ref: str, view: str = "diagnostic"
    ) -> dict[str, object] | JSONResponse:
        try:
            return {"success": True, "item": await service.message_detail(session_ref, message_ref, view=view)}
        except AgentAdminError as exc:
            return _error_response(exc)

    @router.get("/scopes/{scope_ref}/messages/{message_ref}/images/{index}", response_model=None)
    async def message_image(
        scope_ref: str, message_ref: str, index: int, revision: Annotated[int, Query(ge=1)]
    ) -> Response:
        try:
            if not 0 <= index < 32:
                raise AgentAdminError("Message image unavailable", code="attachment_not_found", status=404)
            data, mime = await service.read_message_image(scope_ref, message_ref, index, revision)
        except AgentAdminError as exc:
            return _error_response(exc)
        return Response(
            data, media_type=mime, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        )

    @router.get("/sessions/{session_ref}/questions/{question_ref}", response_model=None)
    async def question_detail(session_ref: str, question_ref: str) -> dict[str, object] | JSONResponse:
        try:
            return {"success": True, "item": await service.question_detail(session_ref, question_ref)}
        except AgentAdminError as exc:
            return _error_response(exc)

    @router.get("/turns/{turn_ref}/bundle", response_model=None)
    async def turn_bundle(
        turn_ref: str, view: str = "diagnostic", event_ref: Annotated[str, Query(max_length=128)] = ""
    ) -> dict[str, object] | JSONResponse:
        try:
            return {"success": True, **await service.turn_bundle(turn_ref, view=view, event_ref=event_ref)}
        except AgentAdminError as exc:
            return _error_response(exc)

    @router.get("/turns/{turn_ref}/events", response_model=None)
    async def events(turn_ref: str) -> dict[str, object] | JSONResponse:
        try:
            items = await service.list_events(turn_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "items": items}

    @router.get("/turns/{turn_ref}/inspection", response_model=None)
    async def turn_inspection(turn_ref: str) -> dict[str, object] | JSONResponse:
        try:
            item = await service.turn_inspection(turn_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.get("/turns/{turn_ref}/context", response_model=None)
    async def context_inspector(turn_ref: str) -> dict[str, object] | JSONResponse:
        try:
            item = await service.context_inspector(turn_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.get("/events/{event_ref}/attachments/{attachment_ref}", include_in_schema=False, response_model=None)
    async def event_attachment(event_ref: str, attachment_ref: str) -> FileResponse | JSONResponse:
        try:
            attachment = await service.read_event_attachment(event_ref, attachment_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return FileResponse(
            attachment.path,
            media_type=attachment.mime,
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get("/events/{event_ref}/payload", response_model=None)
    async def event_payload(
        event_ref: str,
        path: Annotated[str, Query(max_length=300)] = "",
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=256, le=100000)] = 16000,
        digest: Annotated[str, Query(max_length=64)] = "",
    ) -> dict[str, object] | JSONResponse:
        try:
            if offset and not digest:
                raise AgentAdminError(
                    "Payload continuation requires its digest", code="payload_digest_required", status=409
                )
            item = await service.read_event_payload(event_ref, path=path, offset=offset, limit=limit, digest=digest)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.post("/scopes/{scope_ref}/sessions/{session_ref}/rollover", response_model=None)
    async def rollover(scope_ref: str, session_ref: str, request: Request) -> dict[str, object] | JSONResponse:
        try:
            payload = await _read_json(request)
            carry_handoff = payload.get("carry_handoff", True)
            if type(carry_handoff) is not bool:
                raise AgentAdminError("carry_handoff must be a boolean")
            item = await service.rollover(scope_ref, session_ref, carry_handoff=carry_handoff)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.post("/scopes/{scope_ref}/hard-reset", response_model=None)
    async def hard_reset(scope_ref: str, request: Request) -> dict[str, object] | JSONResponse:
        try:
            payload = await _read_json(request)
            if payload.get("confirmation") != "CONFIRM":
                raise AgentAdminError("Exact confirmation token CONFIRM is required", code="confirmation_required")
            item = await service.hard_reset(scope_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.post("/scopes/{scope_ref}/events/{event_ref}/pin", response_model=None)
    async def pin(scope_ref: str, event_ref: str, request: Request) -> dict[str, object] | JSONResponse:
        try:
            payload = await _read_json(request)
            label = payload.get("label")
            if not isinstance(label, str) or not label.strip():
                raise AgentAdminError("A non-empty label is required")
            item = await service.pin(scope_ref, event_ref, label[:200])
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    @router.delete("/scopes/{scope_ref}/events/{event_ref}/pin", response_model=None)
    async def unpin(scope_ref: str, event_ref: str) -> dict[str, object] | JSONResponse:
        try:
            item = await service.unpin(scope_ref, event_ref)
        except AgentAdminError as exc:
            return _error_response(exc)
        return {"success": True, "item": item}

    return router
