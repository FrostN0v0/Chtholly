"""Authenticated llm_chat-only group trigger simulation."""
from collections.abc import Callable

from fastapi import APIRouter, Depends, Response

from . import TriggerProbe, trigger_runtime
from .config import TriggerSettings


def create_trigger_router(settings: Callable[[], TriggerSettings], *, auth_dependency: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/llm-chat/triggers", dependencies=[Depends(auth_dependency)])

    @router.post("/dry-run")
    async def dry_run(probe: TriggerProbe, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return trigger_runtime.evaluate(settings(), probe, dry_run=True)

    return router
