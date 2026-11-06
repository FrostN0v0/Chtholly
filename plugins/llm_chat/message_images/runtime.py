"""Revision-bound administrative image reads, with owned single-flight work."""

from __future__ import annotations

from typing import cast
import asyncio
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

from entari_plugin_database import get_session

from .cache import MessageImageCache, MessageImageCacheError
from .source import MessageImageSource
from .protocol import fetch_message_image
from ..core.image_source import IMAGE_FETCH_TIMEOUT
from ..image_resources.store import load_message_image
from ..conversation_journal.store import authorize_message_image

ImageResult = tuple[bytes, str] | None
ImageLoader = Callable[[MessageImageSource], Awaitable[ImageResult]]


@dataclass(slots=True)
class _Flight:
    task: asyncio.Task[ImageResult]
    readers: int = 0


class MessageImageReader:
    """WebUI-owned reads; neither cached bytes nor administrator identity grant tools."""

    def __init__(
        self,
        *,
        session_factory=None,
        cache: MessageImageCache | None = None,
        fetcher: ImageLoader = fetch_message_image,
        legacy_loader: ImageLoader | None = None,
        timeout: float = IMAGE_FETCH_TIMEOUT + 15.0,
    ) -> None:
        self._factory = session_factory or get_session
        self._cache = cache or MessageImageCache(session_factory=self._factory)
        self._fetcher = fetcher
        self._legacy_loader = legacy_loader or self._read_work_image
        self._timeout = timeout
        self._flights: dict[MessageImageSource, _Flight] = {}
        self._slots = asyncio.Semaphore(4)
        self._initialize_lock = asyncio.Lock()
        self._initialized = False
        self._closed = False

    async def _source(self, scope_id: int, message_ref: str, index: int, revision: int) -> MessageImageSource | None:
        state = await authorize_message_image(scope_id, message_ref, index, session_factory=self._factory)
        if not state or state["revision"] != revision:
            return None
        return MessageImageSource(
            scope_id=scope_id,
            message_ref=message_ref,
            revision=revision,
            index=index,
            platform=str(state["platform"]),
            account_id=str(state["account_id"]),
            channel_id=str(state["channel_id"]),
            native_message_id=str(state["native_message_id"]),
            speaker_id=str(state["speaker_id"]),
            direction=str(state["direction"]),
            fingerprint=str(state["fingerprint"]),
            image_count=cast(int, state["image_count"]),
            reply_to_native_id=str(state["reply_to_native_id"]),
        )

    async def _current(self, source: MessageImageSource) -> bool:
        return not self._closed and source == await self._source(
            source.scope_id, source.message_ref, source.index, source.revision
        )

    async def _initialize(self) -> None:
        async with self._initialize_lock:
            if not self._initialized:
                await self._cache.initialize()
                self._initialized = True

    async def _invalidate(self, scope_id: int, message_ref: str, revision: int) -> None:
        try:
            await self._cache.invalidate_message(scope_id, message_ref, revision)
        except MessageImageCacheError:
            # Authorization still denies bytes if best-effort reclamation fails.
            pass

    async def _read_work_image(self, source: MessageImageSource) -> ImageResult:
        return await load_message_image(
            source.scope_id, source.message_ref, source.index, session_factory=self._factory
        )

    async def _load(self, source: MessageImageSource) -> ImageResult:
        try:
            async with asyncio.timeout(self._timeout), self._slots:
                if not await self._current(source):
                    return None
                try:
                    await self._initialize()
                    result = await self._cache.get(source)
                except MessageImageCacheError:
                    result = None
                if result is None:
                    result = await self._legacy_loader(source)
                    if result is None:
                        result = await self._fetcher(source)
                    if result is not None and await self._current(source):
                        await self._cache.put(source, result[0])
                if not await self._current(source):
                    await self._invalidate(source.scope_id, source.message_ref, source.revision)
                    return None
                return result
        except TimeoutError:
            return None

    async def read(self, scope_id: int, message_ref: str, index: int, revision: int) -> ImageResult:
        if self._closed or type(index) is not int or not 0 <= index < 32 or type(revision) is not int or revision < 1:
            return None
        source = await self._source(scope_id, message_ref, index, revision)
        if source is None:
            if self._initialized:
                await self._invalidate(scope_id, message_ref, revision)
            return None
        if self._closed:
            return None
        flight = self._flights.get(source)
        if flight is None:
            if len(self._flights) >= 64:
                return None
            flight = _Flight(asyncio.create_task(self._load(source)))
            self._flights[source] = flight
        flight.readers += 1
        try:
            result = await asyncio.shield(flight.task)
            if not await self._current(source):
                await self._invalidate(scope_id, message_ref, revision)
                return None
            return result
        finally:
            flight.readers -= 1
            if not flight.readers:
                if self._flights.get(source) is flight:
                    self._flights.pop(source, None)
                if not flight.task.done():
                    flight.task.cancel()
                    await asyncio.gather(flight.task, return_exceptions=True)

    async def aclose(self) -> None:
        self._closed = True
        tasks = [flight.task for flight in self._flights.values()]
        self._flights.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
