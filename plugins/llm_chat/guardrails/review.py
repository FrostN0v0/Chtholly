"""Human approval of prepared outbound messages, bound to a single live caller."""

from __future__ import annotations

import re
import asyncio
from typing import Literal
from dataclasses import dataclass
from datetime import datetime, timedelta
from secrets import token_hex
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Callable, Sequence

from satori import Text, Element
from arclet.entari import MessageChain

from ._settle import settle
from .store import GroupKey, GuardrailStore, ReviewRecord
from ..core.delivery import DeliveryState, DeliveryRejected, normalize_delivery_text
from ..core.image_source import IMAGE_FETCH_MAX_BYTES

ReviewAction = Literal["approve", "reject", "modify"]
_IMAGE_TAGS = {"img", "image"}
_NONEDITABLE_TAGS = {"audio", "file", "video", "message", "quote"}
_IMAGE_SOURCE = re.compile(r"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/]+={0,2}\Z")


class ReviewConflict(RuntimeError):
    """The delivery is no longer awaiting a decision."""


@dataclass(slots=True)
class _Draft:
    text: str
    images: list[str | None]
    editable: bool

    @classmethod
    def inspect(cls, chain: MessageChain, editable: bool) -> _Draft:
        parts: list[str] = []
        images: list[str | None] = []

        def visit(elements: Sequence[Element], depth: int = 0) -> None:
            nonlocal editable
            for element in elements:
                tag = element.tag
                if isinstance(element, Text):
                    parts.append(element.text)
                elif tag in _IMAGE_TAGS:
                    source = getattr(element, "src", None)
                    previewable = (
                        isinstance(source, str)
                        and len(source) <= 4 * ((IMAGE_FETCH_MAX_BYTES + 2) // 3) + 32
                        and _IMAGE_SOURCE.fullmatch(source) is not None
                    )
                    images.append(source if previewable else None)
                    parts.append(f"[图片 {len(images)}]")
                    editable = editable and depth == 0
                elif tag == "at":
                    parts.append(f"@{getattr(element, 'name', None) or getattr(element, 'id', None) or getattr(element, 'type', '')}")
                elif tag == "br":
                    parts.append("\n")
                elif tag == "a":
                    visit(element.children, depth + 1)
                    parts.append(f" ({getattr(element, 'href', '')})")
                else:
                    if tag in _NONEDITABLE_TAGS:
                        editable = False
                    if tag in _NONEDITABLE_TAGS or not element.children:
                        label = {"audio": "语音", "file": "文件", "video": "视频", "message": "转发", "quote": "引用",
                                 "emoji": "表情"}.get(tag, tag)
                        parts.append(f"[{label}]")
                    if element.children:
                        visit(element.children, depth + 1)

        visit(chain)
        return cls("".join(parts), images, editable)


@dataclass(slots=True)
class _Pending:
    ref: str
    draft: _Draft
    deadline: float
    result: asyncio.Future[str | None]
    state: DeliveryState | None
    original_chars: int
    expired: bool = False

    @property
    def previewable(self) -> bool:
        return all(source is not None for source in self.draft.images)

    def check_deadline(self) -> None:
        if asyncio.get_running_loop().time() >= self.deadline:
            self.expired = True
            raise DeliveryRejected("Delivery review expired without a live send")

    def validate_replacement(self, value: str) -> str:
        if not self.draft.editable:
            raise DeliveryRejected("This message does not support text replacement")
        return normalize_delivery_text(value, field="review text")


@dataclass(slots=True)
class ReviewedMessage:
    content: MessageChain
    texts: Sequence[str]
    reviews: Reviews
    pending: _Pending
    replacement: str | None = None
    started: bool = False
    confirmed: bool = False

    def check_active(self) -> None:
        self.pending.check_deadline()
        if self.reviews.closed:
            raise DeliveryRejected("Delivery approval is no longer active")

    async def claim(self) -> None:
        """Persist the one permitted attempt before crossing the native boundary."""
        self.check_active()
        if not await self.reviews.store.transition(
            self.pending.ref, ("approved",), "sending", self.reviews.now()
        ):
            raise DeliveryRejected("Delivery approval is no longer active")
        self.check_active()

    def begin(self) -> None:
        self.started = True
        if self.replacement is not None and self.pending.state is not None:
            self.pending.state.text_chars += len(self.replacement) - self.pending.original_chars


class Reviews:
    def __init__(self, store: GuardrailStore, now: Callable[[], datetime]) -> None:
        self.store = store
        self.now = now
        self.pending: dict[str, _Pending] = {}
        self.closed = False

    def close(self) -> None:
        self.closed = True
        # Existing callers own their final state and cancellation; no recovery sender exists.
        for pending in tuple(self.pending.values()):
            pending.result.cancel()

    async def list(self, *, offset: int = 0, limit: int = 40, active_only: bool = False) -> list[dict[str, object]]:
        await self.store.open(self.now())
        rows = await self.store.reviews(offset=offset, limit=limit, active_only=active_only)
        return [self._snapshot(row) for row in rows]

    def _snapshot(self, row: ReviewRecord) -> dict[str, object]:
        live = self.pending.get(row.ref)
        ready = (row.status == "pending" and live is not None and not live.result.done()
                 and asyncio.get_running_loop().time() < live.deadline and not self.closed)
        return {
            "ref": row.ref, "platform": row.platform, "account": row.account, "channel": row.channel,
            "source_id": row.source_id, "text": row.text, "image_count": row.image_count,
            "editable": bool(ready and row.editable and live.previewable),
            "can_approve": bool(ready and live.previewable), "can_reject": ready,
            "created_at": row.created_at.isoformat() + "Z", "expires_at": row.expires_at.isoformat() + "Z",
            "updated_at": row.updated_at.isoformat() + "Z", "status": row.status,
            "action": row.action, "replacement": row.replacement,
        }

    def preview(self, ref: str, index: int) -> str | None:
        pending = self.pending.get(ref)
        if (self.closed or pending is None or pending.result.done()
                or asyncio.get_running_loop().time() >= pending.deadline
                or not 1 <= index <= len(pending.draft.images)):
            return None
        return pending.draft.images[index - 1]

    async def decide(self, ref: str, action: ReviewAction, text: str | None = None) -> str:
        pending = self.pending.get(ref)
        if (self.closed or pending is None or pending.result.done()
                or asyncio.get_running_loop().time() >= pending.deadline):
            raise ReviewConflict("该消息已处理或不再等待审核")
        if action != "reject" and not pending.previewable:
            raise DeliveryRejected("The exact outgoing image cannot be reviewed")
        replacement = pending.validate_replacement(text or "") if action == "modify" else None
        status = "rejected" if action == "reject" else "approved"
        if not await self.store.transition(ref, ("pending",), status, self.now(), action=action, replacement=replacement):
            raise ReviewConflict("该消息已处理或不再等待审核")
        if (pending.result.done() or self.closed or self.pending.get(ref) is not pending
                or asyncio.get_running_loop().time() >= pending.deadline):
            raise ReviewConflict("该消息已处理或不再等待审核")
        pending.result.set_result(None if action == "reject" else replacement or "")
        return status

    @asynccontextmanager
    async def gate(
        self, key: GroupKey, source_id: str, content: MessageChain, texts: Sequence[str],
        state: DeliveryState | None, *, policy: Literal["images", "all"], timeout: int,
        editable: bool,
    ) -> AsyncIterator[ReviewedMessage | None]:
        draft = _Draft.inspect(content, editable)
        if policy == "images" and not draft.images:
            yield None
            return
        if self.closed:
            raise asyncio.CancelledError("Group review runtime has stopped")
        now = self.now()
        loop = asyncio.get_running_loop()
        ref = f"review_{token_hex(16)}"
        pending = _Pending(ref, draft, loop.time() + timeout, loop.create_future(), state, sum(map(len, texts)))
        self.pending[ref] = pending
        reviewed = ReviewedMessage(content, texts, reviews=self, pending=pending)
        storage_open = False
        try:
            await self.store.open(now)
            storage_open = True
            await settle(self.store.create_review(ReviewRecord(
                ref=ref, instance=self.store.instance, platform=key[0], account=key[1], channel=key[2],
                source_id=source_id, text=draft.text, image_count=len(draft.images), editable=draft.editable,
                created_at=now, expires_at=now + timedelta(seconds=timeout), updated_at=now,
                status="pending", action=None, replacement=None,
            )))
            try:
                async with asyncio.timeout_at(pending.deadline):
                    replacement = await pending.result
            except TimeoutError:
                pending.expired = True
                raise DeliveryRejected("Delivery review expired without approval") from None
            if replacement is None:
                raise DeliveryRejected("Delivery was rejected in human review")
            if replacement:
                reviewed.replacement = replacement
                images = [element for element in content if element.tag in _IMAGE_TAGS]
                reviewed.content = MessageChain([Text(replacement), *images])
                reviewed.texts = (replacement + "".join(f"[图片 {index}]" for index in range(1, len(images) + 1)),)
            yield reviewed
        finally:
            del self.pending[ref]
            pending.result.cancel()
            status = ("sent" if reviewed.confirmed else "unknown" if reviewed.started else
                      "expired" if pending.expired else "cancelled")
            if storage_open:
                await settle(self.store.transition(ref, ("pending", "approved", "sending"), status, self.now()))
