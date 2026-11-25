"""Meme collection persistence and runtime integration tests."""

from __future__ import annotations

import sys
import json
from uuid import uuid4
from types import ModuleType, SimpleNamespace
import base64
from typing import Any, cast
import asyncio
import importlib
from pathlib import Path
from datetime import datetime
from tempfile import TemporaryDirectory
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from collections.abc import Callable, AsyncIterator
from importlib.machinery import ModuleSpec

import pytest
import litellm
from scripts.native_probe_transport import OpenAIWireTransport
from sqlalchemy import func, select
from arclet.entari import Image, Session, MessageChain
from arclet.entari.const import ITEM_SESSION
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    setattr(
        EntariConfig, "instance", EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")
    )
from satori.model import MessageObject
from agno.run.agent import RunOutput
from arclet.letoderea import Contexts
from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from plugins.llm_chat.product_runtime import create_run_options, run_product_tools
from arclet.entari.plugin.model import Plugin, current_plugin

import plugins as _PLUGINS

_PACKAGE = ModuleType("plugins.llm_chat")
_PACKAGE.__path__ = [str(Path(__file__).resolve().parents[1] / "plugins" / "llm_chat")]  # type: ignore[attr-defined]
sys.modules.setdefault("plugins.llm_chat", _PACKAGE)
setattr(_PLUGINS, "llm_chat", _PACKAGE)
if not hasattr(EntariConfig, "instance"):
    setattr(
        EntariConfig, "instance", EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")
    )

from entari_plugin_database import Base
from entari_plugin_llm.config import ScopedModel

from plugins.llm_chat import (
    generation as generation_module,
    image_tags as image_tags_module,
    meme_store as meme_store_module,
    agent_events as agent_events_module,
)
from plugins.llm_chat.tools import tag_image as tag_image_tool_module
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.models import ImageTag, AgentTurn, ChatScope, AgentEvent, Conversation, ContextSession
from plugins.llm_chat.persona import store as persona_store_module
from plugins.llm_chat.meme_store import (
    MemeImportError,
    MemeImportResult,
    delete_meme,
    import_meme_bytes,
    import_meme_snapshot,
)
from plugins.llm_chat.web.policy import DEFAULT_WEB_ACCESS_LIMITS
from plugins.llm_chat.chat_context import register_message_image_inputs
from plugins.llm_chat.image_inputs import (
    ImageInputs,
    ImageSnapshot,
    ImageInputError,
    image_inputs_scope,
    current_image_inputs,
)
from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
from plugins.llm_chat.core.delivery import DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.prepared_media import prepared_media_scope
from native_chat_helpers import product_tool_scope
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.image_resources import blobs, store as resource_store
from plugins.llm_chat.runtime_context import llm_chat_context_scope
from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.core.image_source import IMAGE_FETCH_MAX_BYTES, fetch_image_bytes
from plugins.llm_chat.tools._image_catalog import ImageCatalog
from plugins.llm_chat.image_resources.models import ImageResource, ImageResourceBlob
from plugins.llm_chat.core.image_tag_metadata import (
    image_tag_catalog_summary,
    normalize_generated_image_tags,
)
from plugins.llm_chat.conversation_journal.store import observe_message
from plugins.llm_chat.conversation_journal.projection import project

sys.modules.pop("plugins.llm_chat", None)
if getattr(_PLUGINS, "llm_chat", None) is _PACKAGE:
    delattr(_PLUGINS, "llm_chat")

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)
_GIF_BYTES = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAAKAAAALAAAAAABAAEAAAIBTAAh+QQACgAAACwAAAAAAQABAAACAUwAOw=="
)
_SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


class _MemeSession:
    def __init__(self, downloads: dict[str, bytes | BaseException]) -> None:
        self.downloads = downloads
        self.account = SimpleNamespace(platform="test", self_id="bot")
        self.channel = SimpleNamespace(id="channel")
        self.event = SimpleNamespace(user=SimpleNamespace(id="user"), message=None)

    async def download(self, src: str) -> bytes:
        result = self.downloads[src]
        if isinstance(result, BaseException):
            raise result
        return result


async def _import_snapshot(config: LLMChatConfig, session: Session, image: Image) -> MemeImportResult:
    async def load() -> bytes:
        data = await fetch_image_bytes(session, image.src)
        if data is None:
            raise ImageInputError("Image input unavailable")
        return data

    with TemporaryDirectory() as directory:
        inputs = ImageInputs(attachment_root=Path(directory))
        ref = inputs.register(session, source="direct", key=image.src, load=load, index=1)
        try:
            snapshot = await inputs.resolve(session, ref, purpose="collect")
            return await import_meme_snapshot(config, snapshot)
        finally:
            await inputs.aclose()


@asynccontextmanager
async def _input_scope(
    session: Session, root: Path, session_factory: async_sessionmaker[Any]
) -> AsyncIterator[ImageInputs]:
    async with session_factory() as db, db.begin():
        scope = await db.get(ChatScope, 1)
        assert scope is not None
        await observe_message(
            db,
            scope=scope,
            native_message_id=str(session.event.message.id),
            direction="incoming",
            speaker_id=str(session.user.id),
            speaker_name="User",
            projection=project(session.elements),
            observed_at=datetime.utcnow(),
        )
        if session.quote is not None:
            await observe_message(
                db,
                scope=scope,
                native_message_id=str(session.quote.id),
                direction="incoming",
                speaker_id="quoted-user",
                speaker_name="Quoted user",
                projection=project(session.quote.children),
                observed_at=datetime.utcnow(),
            )
    inputs = ImageInputs(attachment_root=root)
    register_message_image_inputs(session, inputs)
    try:
        with image_inputs_scope(inputs):
            yield inputs
    finally:
        await inputs.aclose()


async def _image_rows(session_factory: async_sessionmaker[Any]) -> list[ImageTag]:
    async with session_factory() as session:
        return list((await session.execute(select(ImageTag).order_by(ImageTag.file_path))).scalars())


def _stored_images(meme_dir: Path) -> list[Path]:
    return sorted(path for path in meme_dir.iterdir() if path.suffix.lower() in _SUPPORTED_SUFFIXES)


@pytest.fixture
async def meme_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    image_dir = tmp_path / "resources" / "image"
    meme_dir = image_dir / "memes"
    meme_dir.mkdir(parents=True)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with session_factory() as database, database.begin():
        database.add(ChatScope(id=1, platform="test", account_id="bot", channel_id="channel"))
        database.add(ContextSession(id=20, scope_id=1, sequence=1))
        database.add(
            AgentTurn(id=30, session_id=20, sequence=1, user_id="user", user_name="User", trigger_message_id="input")
        )
    resource_root = tmp_path / "work-blobs"
    original_root = blobs.resource_root
    monkeypatch.setattr(resource_store, "get_session", session_factory)
    monkeypatch.setattr(agent_events_module, "get_session", session_factory)
    monkeypatch.setattr(blobs, "resource_root", lambda override=None: original_root(override or resource_root))
    monkeypatch.setattr(resource_store, "resource_root", lambda override=None: original_root(override or resource_root))
    await resource_store.initialize_image_resource_store(session_factory=session_factory, root=resource_root)

    state = SimpleNamespace(
        tag_result=normalize_generated_image_tags("reaction，sticker，happy"),
        embedding_result=[1.0, 0.0, 0.0],
        visual_calls=0,
        embedding_calls=[],
    )

    async def fake_generate_image_tags(_config: LLMChatConfig, _data_url: str) -> str:
        state.visual_calls += 1
        return cast(str, state.tag_result)

    async def fake_collection_vision(config: LLMChatConfig, data_url: str, *_args, **_kwargs) -> str:
        tags = await meme_store_module.generate_image_tags(config, data_url)
        return json.dumps({"suitable": True, "sensitive": False, "tags": tags})

    async def fake_embed_text(_config: object, text: str) -> list[float] | None:
        state.embedding_calls.append(text)
        return cast(list[float] | None, state.embedding_result)

    monkeypatch.setattr(meme_store_module, "IMAGE_DIR", image_dir)
    monkeypatch.setattr(meme_store_module, "MEME_DIR", meme_dir)
    monkeypatch.setattr(meme_store_module, "generate_image_tags", fake_generate_image_tags)
    monkeypatch.setattr(meme_store_module, "vision_completion", fake_collection_vision)
    monkeypatch.setattr(meme_store_module, "_indexed_root", None)
    monkeypatch.setattr(meme_store_module, "_digest_paths", {})
    monkeypatch.setattr(meme_store_module, "_import_lock", asyncio.Lock())
    monkeypatch.setattr(image_tags_module, "get_session", session_factory)
    monkeypatch.setattr(image_tags_module, "embed_text", fake_embed_text)
    monkeypatch.setattr(image_tags_module, "_image_tag_lock", asyncio.Lock())
    image_tags_module._image_vectors.clear()

    try:
        yield SimpleNamespace(
            image_dir=image_dir,
            meme_dir=meme_dir,
            engine=engine,
            session_factory=session_factory,
            resource_root=resource_root,
            access=AgentAccessContext(1, 20, 30, "user", raw_user_text="collect this image"),
            state=state,
            config=LLMChatConfig(),
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_uses_next_numeric_name_and_persists_queryable_tags(meme_env: Any) -> None:
    suffixes = [".jpg", ".jpeg", ".png", ".webp"]
    for stem in range(1, 63):
        suffix = suffixes[(stem - 1) % len(suffixes)]
        (meme_env.meme_dir / f"{stem}{suffix}").write_bytes(f"existing-{stem}".encode())

    data = _PNG_BYTES + b"new"
    result = await _import_snapshot(
        meme_env.config, cast(Session, _MemeSession({"local://new": data})), Image.of(url="local://new")
    )

    expected_path = "memes/63.png"
    assert result.status == "created"
    assert result.relative_path == expected_path
    assert result.tags == meme_env.state.tag_result
    assert (meme_env.meme_dir / "63.png").read_bytes() == data

    rows = await _image_rows(meme_env.session_factory)
    assert len(rows) == 1
    assert rows[0].file_path == expected_path
    assert rows[0].tags == meme_env.state.tag_result
    assert json.loads(rows[0].embedding_json) == meme_env.state.embedding_result


@pytest.mark.asyncio
async def test_duplicate_bytes_skip_repeated_tagging(meme_env: Any) -> None:
    data = _PNG_BYTES + b"duplicate"
    first = await _import_snapshot(
        meme_env.config, cast(Session, _MemeSession({"local://first": data})), Image.of(url="local://first")
    )
    second = await _import_snapshot(
        meme_env.config, cast(Session, _MemeSession({"local://second": data})), Image.of(url="local://second")
    )

    assert first.status == "created"
    assert second.status == "duplicate"
    assert second.relative_path == first.relative_path
    assert len(_stored_images(meme_env.meme_dir)) == 1
    assert len(await _image_rows(meme_env.session_factory)) == 1
    assert meme_env.state.visual_calls == 1


@pytest.mark.asyncio
async def test_manual_byte_import_normalizes_tags_without_vision(meme_env: Any) -> None:
    result = await import_meme_bytes(
        meme_env.config,
        _PNG_BYTES + b"manual-tags",
        manual_tags="1. visible quote; reaction，visible quote\nreply scene",
        auto_tag=False,
    )

    assert result.tags == normalize_generated_image_tags("visible quote，reaction，reply scene")
    assert meme_env.state.visual_calls == 0
    rows = await _image_rows(meme_env.session_factory)
    assert [(row.file_path, row.tags) for row in rows] == [(result.relative_path, result.tags)]


@pytest.mark.asyncio
async def test_delete_meme_removes_file_and_index_together(meme_env: Any) -> None:
    created = await import_meme_bytes(meme_env.config, _PNG_BYTES + b"delete")
    stored_path = meme_env.image_dir / created.relative_path

    deleted = await delete_meme(created.relative_path)

    assert deleted.file_deleted is True
    assert deleted.index_deleted is True
    assert not stored_path.exists()
    assert await _image_rows(meme_env.session_factory) == []


@pytest.mark.asyncio
async def test_delete_meme_preserves_file_when_index_commit_fails(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = await import_meme_bytes(meme_env.config, _PNG_BYTES + b"delete-rollback")
    stored_path = meme_env.image_dir / created.relative_path

    async def fail_delete(_relative_path: str) -> bool:
        raise RuntimeError("database delete failed")

    monkeypatch.setattr(meme_store_module, "delete_image_tag", fail_delete)

    with pytest.raises(MemeImportError, match="Meme index deletion failed"):
        await delete_meme(created.relative_path)

    assert stored_path.read_bytes() == _PNG_BYTES + b"delete-rollback"
    assert len(await _image_rows(meme_env.session_factory)) == 1


@pytest.mark.asyncio
async def test_delete_meme_file_failure_leaves_recoverable_unindexed_file(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = await import_meme_bytes(meme_env.config, _PNG_BYTES + b"delete-file-failure")
    stored_path = (meme_env.image_dir / created.relative_path).resolve()
    original_unlink = Path.unlink

    def fail_target_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.resolve() == stored_path:
            raise PermissionError("file is busy")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_target_unlink)

    with pytest.raises(MemeImportError, match="Meme file deletion failed"):
        await delete_meme(created.relative_path)

    assert stored_path.exists()
    assert await _image_rows(meme_env.session_factory) == []


@pytest.mark.asyncio
async def test_delete_meme_rejects_paths_outside_managed_directory(meme_env: Any) -> None:
    with pytest.raises(MemeImportError, match="outside the managed collection"):
        await delete_meme("../private.png")


@pytest.mark.asyncio
async def test_animated_gif_import_preserves_original_bytes_and_deduplicates(meme_env: Any) -> None:
    session = cast(
        Session,
        _MemeSession({"local://animated": _GIF_BYTES, "local://duplicate": _GIF_BYTES}),
    )

    first = await _import_snapshot(meme_env.config, session, Image.of(url="local://animated"))
    second = await _import_snapshot(meme_env.config, session, Image.of(url="local://duplicate"))

    expected_path = "memes/1.gif"
    assert _GIF_BYTES.count(b"\x2c") == 2
    assert first == MemeImportResult("created", expected_path, meme_env.state.tag_result)
    assert second == MemeImportResult("duplicate", expected_path, meme_env.state.tag_result)
    assert (meme_env.meme_dir / "1.gif").read_bytes() == _GIF_BYTES
    assert len(_stored_images(meme_env.meme_dir)) == 1
    rows = await _image_rows(meme_env.session_factory)
    assert [(row.file_path, row.tags) for row in rows] == [(expected_path, meme_env.state.tag_result)]
    assert meme_env.state.visual_calls == 1


@pytest.mark.asyncio
async def test_image_catalog_allows_only_memes_directory(meme_env: Any) -> None:
    allowed = meme_env.meme_dir / "allowed.png"
    allowed.write_bytes(_PNG_BYTES)
    blocked_dir = meme_env.image_dir / "fox_img"
    blocked_dir.mkdir()
    blocked = blocked_dir / "blocked.png"
    blocked.write_bytes(_PNG_BYTES)
    catalog = ImageCatalog(meme_env.image_dir, meme_env.session_factory)

    assert catalog.resolve("memes/allowed.png") == allowed.resolve()
    assert catalog.resolve("fox_img/blocked.png") is None
    assert catalog.resolve("memes/../fox_img/blocked.png") is None


@pytest.mark.asyncio
async def test_batch_tagging_discovers_existing_gif(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gif_path = meme_env.meme_dir / "existing.gif"
    gif_path.write_bytes(_GIF_BYTES)
    blocked_dir = meme_env.image_dir / "fox_img"
    blocked_dir.mkdir()
    (blocked_dir / "blocked.png").write_bytes(_PNG_BYTES)
    data_urls: list[str] = []

    async def generate_tags(_config: LLMChatConfig, data_url: str) -> str:
        data_urls.append(data_url)
        return cast(str, meme_env.state.tag_result)

    monkeypatch.setattr(image_tags_module, "IMAGE_DIR", meme_env.image_dir)
    monkeypatch.setattr(image_tags_module, "generate_image_tags", generate_tags)

    result = await image_tags_module.tag_images(meme_env.config)

    assert result == (1, 0, 0)
    assert len(data_urls) == 1
    assert data_urls[0].startswith("data:image/gif;base64,")
    rows = await _image_rows(meme_env.session_factory)
    assert [(row.file_path, row.tags) for row in rows] == [("memes/existing.gif", meme_env.state.tag_result)]
    assert all(not row.file_path.startswith("fox_img/") for row in rows)


@pytest.mark.asyncio
async def test_legacy_only_tagging_skips_structured_and_unindexed_files(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    structured_path = "memes/1.png"
    legacy_path = "memes/2.png"
    unindexed_path = "memes/3.png"
    for name in ("1.png", "2.png", "3.png"):
        (meme_env.meme_dir / name).write_bytes(_PNG_BYTES + name.encode())
    async with meme_env.session_factory() as session:
        session.add(ImageTag(file_path=structured_path, tags=meme_env.state.tag_result, embedding_json="[]"))
        session.add(ImageTag(file_path=legacy_path.replace("/", "\\"), tags="爆笑，社死，慌张", embedding_json="stale"))
        await session.commit()

    tagged_paths: list[str] = []

    async def generate_tags(_config: LLMChatConfig, _data_url: str) -> str:
        tagged_paths.append(legacy_path)
        return cast(str, meme_env.state.tag_result)

    monkeypatch.setattr(image_tags_module, "IMAGE_DIR", meme_env.image_dir)
    monkeypatch.setattr(image_tags_module, "generate_image_tags", generate_tags)

    result = await image_tags_module.tag_images(meme_env.config, legacy_only=True)

    assert result == (1, 0, 0)
    assert tagged_paths == [legacy_path]
    rows = {row.file_path: row for row in await _image_rows(meme_env.session_factory)}
    assert rows[structured_path].tags == meme_env.state.tag_result
    assert rows[legacy_path].tags == meme_env.state.tag_result
    assert rows[legacy_path].embedding_json == "[1.0,0.0,0.0]"
    assert unindexed_path not in rows


@pytest.mark.asyncio
async def test_existing_untagged_file_is_repaired_and_stale_embedding_is_cleared(meme_env: Any) -> None:
    repair_data = _PNG_BYTES + b"repair"
    repair_path = meme_env.meme_dir / "7.png"
    repair_path.write_bytes(repair_data)
    relative_path = "memes/7.png"
    async with meme_env.session_factory() as session:
        session.add(ImageTag(file_path=relative_path, tags="", embedding_json="preserved"))
        await session.commit()

    meme_env.state.embedding_result = None
    repaired = await _import_snapshot(
        meme_env.config, cast(Session, _MemeSession({"local://repair": repair_data})), Image.of(url="local://repair")
    )

    assert repaired.status == "tagged_existing"
    assert repaired.relative_path == relative_path
    rows = await _image_rows(meme_env.session_factory)
    assert rows[0].tags == meme_env.state.tag_result
    assert rows[0].embedding_json == ""
    assert len(_stored_images(meme_env.meme_dir)) == 1
    assert meme_env.state.visual_calls == 1


@pytest.mark.asyncio
async def test_manual_tag_replacement_clears_stale_embedding_on_embedding_failure(meme_env: Any) -> None:
    relative_path = "memes/8.png"
    async with meme_env.session_factory() as session:
        session.add(ImageTag(file_path=relative_path, tags="old tags", embedding_json="stale-vector"))
        await session.commit()

    meme_env.state.embedding_result = None
    await image_tags_module.replace_image_tags(meme_env.config, relative_path, "new tags")

    rows = await _image_rows(meme_env.session_factory)
    assert rows[0].tags == normalize_generated_image_tags("new tags")
    assert rows[0].embedding_json == ""


@pytest.mark.asyncio
async def test_concurrent_imports_deduplicate_and_allocate_consecutive_names(meme_env: Any) -> None:
    shared = _PNG_BYTES + b"shared"
    shared_session = cast(
        Session,
        _MemeSession({"local://shared-a": shared, "local://shared-b": shared}),
    )
    shared_results = await asyncio.gather(
        _import_snapshot(meme_env.config, shared_session, Image.of(url="local://shared-a")),
        _import_snapshot(meme_env.config, shared_session, Image.of(url="local://shared-b")),
    )

    assert {result.status for result in shared_results} == {"created", "duplicate"}
    assert {result.relative_path for result in shared_results} == {"memes/1.png"}
    assert meme_env.state.visual_calls == 1

    first_data = _PNG_BYTES + b"first-distinct"
    second_data = _PNG_BYTES + b"second-distinct"
    distinct_session = cast(
        Session,
        _MemeSession({"local://first": first_data, "local://second": second_data}),
    )
    distinct_results = await asyncio.gather(
        _import_snapshot(meme_env.config, distinct_session, Image.of(url="local://first")),
        _import_snapshot(meme_env.config, distinct_session, Image.of(url="local://second")),
    )

    assert {result.relative_path for result in distinct_results} == {
        "memes/2.png",
        "memes/3.png",
    }
    assert all(result.status == "created" for result in distinct_results)
    assert meme_env.state.visual_calls == 3


@pytest.mark.asyncio
async def test_invalid_inputs_and_empty_tags_leave_storage_unchanged(meme_env: Any) -> None:
    oversized = b"0" * (IMAGE_FETCH_MAX_BYTES + 1)
    oversized_src = "base64://" + base64.b64encode(oversized).decode("ascii")
    cases = [
        (
            cast(Session, _MemeSession({"local://invalid": b"not image"})),
            Image.of(url="local://invalid"),
            "could not be recognized",
        ),
        (cast(Session, _MemeSession({})), Image.of(url="base64://!!!!"), "unavailable, invalid, or too large"),
        (cast(Session, _MemeSession({})), Image.of(url=oversized_src), "unavailable, invalid, or too large"),
        (
            cast(Session, _MemeSession({"local://failure": RuntimeError("secret download URL")})),
            Image.of(url="local://failure"),
            "unavailable, invalid, or too large",
        ),
    ]

    for session, image, message in cases:
        with pytest.raises(ImageInputError):
            await _import_snapshot(meme_env.config, session, image)

    meme_env.state.tag_result = ""
    with pytest.raises(MemeImportError, match="returned no tags"):
        await _import_snapshot(
            meme_env.config, cast(Session, _MemeSession({"local://empty": _PNG_BYTES})), Image.of(url="local://empty")
        )

    assert _stored_images(meme_env.meme_dir) == []
    assert await _image_rows(meme_env.session_factory) == []


@pytest.mark.asyncio
async def test_initialization_cleans_stale_temp_and_deleted_cache_entry_is_rebuilt(meme_env: Any) -> None:
    stale = meme_env.meme_dir / ".meme-stale.tmp"
    stale.write_bytes(b"partial")
    data = _PNG_BYTES + b"cache"
    session = cast(Session, _MemeSession({"local://cache": data}))

    first = await _import_snapshot(meme_env.config, session, Image.of(url="local://cache"))
    assert not stale.exists()
    first_path = meme_env.image_dir / first.relative_path
    first_path.unlink()

    second = await _import_snapshot(meme_env.config, session, Image.of(url="local://cache"))

    assert second.status == "created"
    assert (meme_env.image_dir / second.relative_path).read_bytes() == data
    assert meme_env.state.visual_calls == 2


@pytest.mark.asyncio
async def test_temp_write_link_and_commit_failures_leave_no_artifacts(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(Session, _MemeSession({"local://failure": _PNG_BYTES + b"failure"}))
    image = Image.of(url="local://failure")

    def fail_write(_path: Path, _data: bytes) -> None:
        raise OSError("write failed at absolute path")

    with monkeypatch.context() as patch:
        patch.setattr(meme_store_module, "_write_temp_file", fail_write)
        with pytest.raises(MemeImportError, match="Meme storage failed"):
            await _import_snapshot(meme_env.config, session, image)
    assert list(meme_env.meme_dir.iterdir()) == []
    assert await _image_rows(meme_env.session_factory) == []

    def fail_link(_source: Path, _target: Path) -> None:
        raise OSError("link failed at absolute path")

    with monkeypatch.context() as patch:
        patch.setattr(meme_store_module.os, "link", fail_link)
        with pytest.raises(MemeImportError, match="Meme storage failed"):
            await _import_snapshot(meme_env.config, session, image)
    assert list(meme_env.meme_dir.iterdir()) == []
    assert await _image_rows(meme_env.session_factory) == []

    async def fail_upsert(_config: LLMChatConfig, _path: str, _tags: str) -> None:
        raise RuntimeError("database commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(meme_store_module, "upsert_image_tag", fail_upsert)
        with pytest.raises(MemeImportError, match="Image tag persistence failed"):
            await _import_snapshot(meme_env.config, session, image)
    assert list(meme_env.meme_dir.iterdir()) == []
    assert await _image_rows(meme_env.session_factory) == []


@pytest.mark.asyncio
async def test_hard_link_collision_never_overwrites_external_file(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_link = meme_store_module.os.link
    collided = False

    def racing_link(source: Path, target: Path) -> None:
        nonlocal collided
        if not collided:
            collided = True
            target.write_bytes(b"external-writer")
            raise FileExistsError(target)
        original_link(source, target)

    monkeypatch.setattr(meme_store_module.os, "link", racing_link)
    data = _PNG_BYTES + b"collision"
    result = await _import_snapshot(
        meme_env.config, cast(Session, _MemeSession({"local://collision": data})), Image.of(url="local://collision")
    )

    assert result.relative_path == "memes/2.png"
    assert (meme_env.meme_dir / "1.png").read_bytes() == b"external-writer"
    assert (meme_env.meme_dir / "2.png").read_bytes() == data


@pytest.mark.asyncio
async def test_cancellation_waits_for_successful_tag_commit_and_preserves_duplicate(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_upsert = meme_store_module.upsert_image_tag
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_upsert(config: LLMChatConfig, relative_path: str, tags: str) -> None:
        started.set()
        await release.wait()
        await original_upsert(config, relative_path, tags)

    monkeypatch.setattr(meme_store_module, "upsert_image_tag", blocking_upsert)
    data = _PNG_BYTES + b"cancel-success"
    session = cast(Session, _MemeSession({"local://cancel": data}))
    importer = asyncio.create_task(_import_snapshot(meme_env.config, session, Image.of(url="local://cancel")))
    await started.wait()
    importer.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await importer

    files = _stored_images(meme_env.meme_dir)
    rows = await _image_rows(meme_env.session_factory)
    assert len(files) == len(rows) == 1

    duplicate = await _import_snapshot(meme_env.config, session, Image.of(url="local://cancel"))
    assert duplicate.status == "duplicate"
    assert len(_stored_images(meme_env.meme_dir)) == 1


@pytest.mark.asyncio
async def test_cancellation_waits_for_failed_tag_commit_and_removes_file(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def failing_upsert(_config: LLMChatConfig, _relative_path: str, _tags: str) -> None:
        started.set()
        await release.wait()
        raise RuntimeError("commit failed")

    monkeypatch.setattr(meme_store_module, "upsert_image_tag", failing_upsert)
    data = _PNG_BYTES + b"cancel-failure"
    importer = asyncio.create_task(
        _import_snapshot(
            meme_env.config, cast(Session, _MemeSession({"local://cancel": data})), Image.of(url="local://cancel")
        )
    )
    await started.wait()
    importer.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await importer

    assert list(meme_env.meme_dir.iterdir()) == []
    async with meme_env.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(ImageTag))
    assert count == 0


@dataclass
class _RuntimeHarness:
    plugin: Plugin
    module: ModuleType
    disposed: bool = False

    async def dispose(self) -> None:
        if self.disposed:
            return
        pending = self.plugin.dispose()
        if pending:
            current_loop = asyncio.get_running_loop()
            local = [task for task in pending if task.get_loop() is current_loop]
            for task in pending:
                if task.get_loop() is not current_loop:
                    task.cancel()
            if local:
                await asyncio.gather(*local, return_exceptions=True)
        self.disposed = True


_ROOT = Path(__file__).resolve().parents[1]
_LLM_CHAT_DIR = _ROOT / "plugins" / "llm_chat"
_TOOL_RUNTIME_PATH = _LLM_CHAT_DIR / "tool_runtime.py"
_MISSING = object()


def _callable(module: ModuleType, name: str) -> Callable[..., Any]:
    registered = getattr(module, name)
    return cast(Callable[..., Any], getattr(registered, "callable_target", registered))


@asynccontextmanager
async def _temporary_plugin(module_path: Path) -> AsyncIterator[_RuntimeHarness]:
    prefix = "plugins.llm_chat"
    previous_package = sys.modules.get(prefix)
    previous_package_attr = getattr(_PLUGINS, "llm_chat", _MISSING)
    package = previous_package
    if package is None:
        package = ModuleType(prefix)
        package.__package__ = prefix
        package.__path__ = [str(_LLM_CHAT_DIR)]  # type: ignore[attr-defined]
        package.__spec__ = ModuleSpec(prefix, loader=None, is_package=True)
        if package.__spec__.submodule_search_locations is not None:
            package.__spec__.submodule_search_locations.append(str(_LLM_CHAT_DIR))
        sys.modules[prefix] = package
    setattr(_PLUGINS, "llm_chat", package)

    module_name = f"plugins.llm_chat._runtime_test_{uuid4().hex}"
    spec = spec_from_file_location(module_name, module_path)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    plugin: Plugin | None = None
    token: Any = None
    harness: _RuntimeHarness | None = None
    try:
        plugin = Plugin(module_name, module, config={})
        setattr(module, "__plugin__", plugin)
        token = current_plugin.set(plugin)
        harness = _RuntimeHarness(plugin=plugin, module=module)
        spec.loader.exec_module(module)
        yield harness
    finally:
        if token is not None:
            current_plugin.reset(token)
        if harness is not None:
            await harness.dispose()
        elif plugin is not None:
            pending = plugin.dispose()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        sys.modules.pop(module_name, None)
        if previous_package is None:
            sys.modules.pop(prefix, None)
        if previous_package_attr is _MISSING:
            if getattr(_PLUGINS, "llm_chat", _MISSING) is package:
                delattr(_PLUGINS, "llm_chat")
        else:
            setattr(_PLUGINS, "llm_chat", previous_package_attr)


class _RuntimeSession(Session[Any]):
    def __init__(
        self,
        *,
        direct: list[Any] | None = None,
        quoted: list[Any] | None = None,
        downloads: dict[str, bytes | BaseException] | None = None,
    ) -> None:
        self.elements = MessageChain(direct or [])
        self._quote = None if quoted is None else SimpleNamespace(id="quoted", children=quoted)
        self.reply = cast(
            Any,
            None if quoted is None else SimpleNamespace(origin=SimpleNamespace(message=MessageChain(quoted))),
        )
        self.downloads = downloads or {}
        channel = SimpleNamespace(id="channel")
        self.account = SimpleNamespace(platform="test", self_id="bot")
        self.event = SimpleNamespace(
            user=SimpleNamespace(id="user"),
            channel=channel,
            message=MessageObject(id="input", content=str(self.elements)),
        )
        self.sent: list[Any] = []

    @property
    def quote(self) -> Any:
        return self._quote

    async def download(self, url: str) -> bytes:
        result = self.downloads[url]
        if isinstance(result, BaseException):
            raise result
        return result

    async def send(self, message: Any, *_args: Any, **_kwargs: Any) -> list[Any]:
        self.sent.append(message)
        return [MessageObject(id=f"sent-{len(self.sent)}", content=str(message))]


@pytest.mark.asyncio
async def test_tag_image_scope_indexing_privacy_and_background_completion(
    meme_env: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    direct, quoted = Image.of(url="local://direct"), Image.of(url="local://quoted")
    session = cast(
        Session,
        _RuntimeSession(
            direct=[direct],
            quoted=[quoted],
            downloads={direct.src: _PNG_BYTES + b"direct", quoted.src: _PNG_BYTES + b"quoted"},
        ),
    )
    meme_env.state.tag_result = normalize_generated_image_tags("secret reaction，secret sticker")
    async with (
        _temporary_plugin(_TOOL_RUNTIME_PATH) as harness,
        _input_scope(session, tmp_path / "audit", meme_env.session_factory) as inputs,
    ):
        target = _callable(harness.module, "tag_image")
        imported: list[ImageSnapshot] = []

        async def record_import(_config: LLMChatConfig, snapshot: ImageSnapshot) -> MemeImportResult:
            imported.append(snapshot)
            return await import_meme_snapshot(meme_env.config, snapshot)

        monkeypatch.setattr(harness.module.tag_image_context, "import_snapshot", record_import)
        with pytest.raises(MemeImportError, match="outside an active"):
            await target(session, inputs.input_ref(1))
        with llm_chat_delivery_scope(DeliveryState()), agent_access_scope(meme_env.access):
            result = await target(session, inputs.input_ref(2))
        assert imported[0].source == "quoted"
        assert imported[0].data == _PNG_BYTES + b"quoted"
        assert "secret" not in result
        assert "memes/" not in result
        assert imported[0].resource_ref.startswith("asset_")
        release, settled = asyncio.Event(), asyncio.Event()
        settlement: list[dict[str, object]] = []

        async def slow_import(_config: LLMChatConfig, snapshot: ImageSnapshot) -> MemeImportResult:
            await release.wait()
            assert snapshot.data == _PNG_BYTES + b"direct"
            return await import_meme_snapshot(meme_env.config, snapshot)

        original_settle = tag_image_tool_module.settle_background_tool_result

        async def settle_result(turn_id: int, execution_ref: str, **kwargs: object) -> bool:
            updated = await original_settle(turn_id, execution_ref, **kwargs)
            assert updated
            settlement.append({"turn_id": turn_id, "execution_ref": execution_ref, **kwargs})
            settled.set()
            return updated

        monkeypatch.setattr(harness.module.tag_image_context, "import_snapshot", slow_import)
        monkeypatch.setattr(tag_image_tool_module, "settle_background_tool_result", settle_result)
        harness.module.tag_image_context.timeout_seconds = 0.01
        recorder = ToolTraceRecorder()
        requirement = RunRequirement(
            ToolExecution(
                tool_call_id="tag-pending",
                tool_name="tag_image",
                tool_args={"image_ref": inputs.input_ref(1)},
                external_execution_required=True,
            )
        )
        context = Contexts()
        context[ITEM_SESSION] = session
        with (
            llm_chat_delivery_scope(DeliveryState()),
            agent_access_scope(meme_env.access),
            product_tool_scope(recorder),
            llm_chat_context_scope(context),
        ):
            assert await run_product_tools(RunOutput(requirements=[requirement]), create_run_options().executors) is True
        pending = json.loads(requirement.external_execution_result)
        assert pending["ok"], pending
        assert pending["data"]["status"] == "pending"
        event = recorder.events[0]
        assert (event.tool_call_id, event.status) == ("tag-pending", "pending")
        audit = AgentTurnRecorder()
        audit.record_tool_events(recorder.events)
        await agent_events_module.persist_agent_events(meme_env.access.turn_id, audit.events)
        async with meme_env.session_factory() as database:
            pending_row = await database.scalar(select(AgentEvent).where(AgentEvent.event_type == "tool_result"))
            assert pending_row is not None
            assert pending_row.status == "pending"
            pending_event_id = pending_row.id
        await inputs.aclose()
        release.set()
        await asyncio.wait_for(settled.wait(), timeout=1)
        assert settlement[0]["turn_id"] == 30
        assert settlement[0]["execution_ref"] == event.execution_ref
        assert (settlement[0]["status"], settlement[0]["effect"]) == ("succeeded", "confirmed")
        async with meme_env.session_factory() as database:
            completed_row = await database.get(AgentEvent, pending_event_id)
            assert completed_row is not None
            assert completed_row.execution_ref == event.execution_ref
            assert (completed_row.status, completed_row.effect) == ("succeeded", "confirmed")
            assert "secret" not in completed_row.payload_json
            assert "memes/" not in completed_row.payload_json
        assert sorted(path.read_bytes() for path in _stored_images(meme_env.meme_dir)) == sorted(
            [_PNG_BYTES + b"direct", _PNG_BYTES + b"quoted"]
        )
        assert len(await _image_rows(meme_env.session_factory)) == 2
        async with meme_env.session_factory() as database:
            resources = list((await database.scalars(select(ImageResource))).all())
            assert {(row.source, row.source_message_id, row.source_index) for row in resources} == {
                ("direct", "input", 1),
                ("quoted", "quoted", 1),
            }
            for resource in resources:
                assert resource.source_message_ref
                assert resource.source_revision == 1
                blob = await database.get(ImageResourceBlob, resource.digest)
                assert blob is not None
                assert blobs.read_blob(blob.digest, blob.mime, blob.byte_count, root=meme_env.resource_root) in {
                    _PNG_BYTES + b"direct",
                    _PNG_BYTES + b"quoted",
                }
        with llm_chat_delivery_scope(DeliveryState()):
            with pytest.raises(MemeImportError):
                await target(session, "image_" + "0" * 32)


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False),
        },
    }


def _model_response(
    content: str | None = None,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
) -> litellm.ModelResponse:
    return litellm.ModelResponse(
        model="test-model",
        choices=[
            {
                "index": 0,
                "finish_reason": "tool_calls" if tool_calls else "stop",
                "message": {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                },
            }
        ],
        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    )


def _install_completion_script(
    monkeypatch: pytest.MonkeyPatch,
    script: list[litellm.ModelResponse | BaseException | Callable[[], litellm.ModelResponse]],
) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    index = 0

    async def scripted_acompletion(**payload: Any) -> litellm.ModelResponse:
        nonlocal index
        payloads.append(payload)
        if index >= len(script):
            raise AssertionError("unexpected extra completion round")
        outcome = script[index]
        index += 1
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome()
        return outcome

    wire = OpenAIWireTransport(scripted_acompletion)
    monkeypatch.setattr("agno.models.openai.chat.AsyncOpenAIClient", wire.client)
    model = ScopedModel(
        name="test-model", provider="openai-compatible", vision=True,
        prompt="", base_url="https://llm.invalid/v1", api_key="fake-llm-key", extra={"max_retries": 0},
    )
    for module_name in ("entari_plugin_llm.service", "utils.llm_model_core.snapshot"):
        monkeypatch.setattr(importlib.import_module(module_name), "get_model_config", lambda *_args, **_kwargs: model)
    return payloads


@pytest.mark.asyncio
async def test_collection_recovers_from_moderation_empty_choices_without_replaying_history(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _PNG_BYTES + b"moderation-recovery"
    image = Image.of(url="local://moderation-recovery")
    session = _RuntimeSession(direct=[image], downloads={"local://moderation-recovery": data})
    payloads = _install_completion_script(
        monkeypatch,
        [
            {"model": "test-model", "choices": [], "moderation": {"blocked": True}},
            lambda: _model_response(
                tool_calls=[_tool_call("tag-recovery", "tag_image", {"image_ref": current_image_inputs().input_ref(1)})]
            ),
            _model_response("Collection recovered."),
        ],
    )
    monkeypatch.setattr(persona_store_module, "get_session", meme_env.session_factory)
    runtime_context = json.dumps(
        {
            "user_profile": {"interest": ["RISKY_PROFILE_CONTEXT"]},
            "relevant_memories": ["RISKY_MEMORY_CONTEXT"],
            "agent_session": {"handoff": {"topic": "RISKY_SESSION_CONTEXT"}},
            "reply_intent": {"level": "full"},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    system = f"meme rules\n<runtime_context>\n{runtime_context}\n</runtime_context>\nread-only boundary"
    current_content = [
        {"type": "text", "text": '{"speaker":"Alice","content":"collect this image"}'},
        {"type": "text", "text": "[Image: reusable reaction]"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(_PNG_BYTES).decode("ascii")}},
    ]

    async with (
        _temporary_plugin(_TOOL_RUNTIME_PATH) as tool_runtime,
        _input_scope(session, meme_env.image_dir.parent / "audit", meme_env.session_factory) as inputs,
    ):
        monkeypatch.setattr(tool_runtime.module.image_catalog, "image_dir", meme_env.image_dir)
        monkeypatch.setattr(tool_runtime.module.image_catalog, "session_factory", meme_env.session_factory)
        context = Contexts()
        context[ITEM_SESSION] = session

        response = await generation_module.generate_chat_response(
            cast(
                list[Any],
                [
                    {"role": "user", "content": "RISKY_HISTORY_CONTEXT"},
                    {"role": "assistant", "content": "old reply"},
                    {"role": "user", "content": current_content},
                ],
            ),
            system=system,
            model="test-model",
            channel_id="channel",
            ctx=context,
            web_limits=DEFAULT_WEB_ACCESS_LIMITS,
            delivery_state=DeliveryState(),
            image_inputs=inputs,
            agent_access=meme_env.access,
        )

    assert generation_module.response_content(response) == "Collection recovered."
    assert len(payloads) == 3
    tool_messages = [message for message in payloads[2]["messages"] if message["role"] == "tool"]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"])["ok"], tool_messages[0]["content"]
    recovery_payload = json.dumps(payloads[1:], ensure_ascii=False)
    assert "collect this image" in recovery_payload
    assert "[Image: reusable reaction]" in recovery_payload
    assert "image_url" not in recovery_payload
    assert base64.b64encode(_PNG_BYTES).decode("ascii") not in recovery_payload
    assert "RISKY_HISTORY_CONTEXT" not in recovery_payload
    assert "RISKY_PROFILE_CONTEXT" not in recovery_payload
    assert "RISKY_MEMORY_CONTEXT" not in recovery_payload
    assert "RISKY_SESSION_CONTEXT" not in recovery_payload
    files = _stored_images(meme_env.meme_dir)
    rows = await _image_rows(meme_env.session_factory)
    assert len(files) == len(rows) == 1
    assert files[0].read_bytes() == data
    assert rows[0].file_path == "memes/1.png"


@pytest.mark.asyncio
async def test_scripted_collection_and_send_smoke(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meme_env.state.tag_result = normalize_generated_image_tags("reaction，happy，sticker")
    meme_env.state.embedding_result = None
    data = _PNG_BYTES + b"scripted-smoke"
    image = Image.of(url="local://smoke")
    session = _RuntimeSession(direct=[image], downloads={"local://smoke": data})
    payloads = _install_completion_script(
        monkeypatch,
        [
            lambda: _model_response(
                tool_calls=[_tool_call("tag-1", "tag_image", {"image_ref": current_image_inputs().input_ref(1)})]
            ),
            _model_response("Visible collection reply"),
        ],
    )
    monkeypatch.setattr(persona_store_module, "get_session", meme_env.session_factory)

    async with (
        _temporary_plugin(_TOOL_RUNTIME_PATH) as tool_runtime,
        _input_scope(session, meme_env.image_dir.parent / "audit", meme_env.session_factory) as inputs,
    ):
        monkeypatch.setattr(tool_runtime.module.image_catalog, "image_dir", meme_env.image_dir)
        monkeypatch.setattr(tool_runtime.module.image_catalog, "session_factory", meme_env.session_factory)

        context = Contexts()
        context[ITEM_SESSION] = session
        response = await generation_module.generate_chat_response(
            [{"role": "user", "content": "collect this image"}],
            system="meme smoke system",
            model="test-model",
            channel_id="channel",
            ctx=context,
            web_limits=DEFAULT_WEB_ACCESS_LIMITS,
            delivery_state=DeliveryState(),
            image_inputs=inputs,
            agent_access=meme_env.access,
        )

        final_text = generation_module.response_content(response)
        assert final_text == "Visible collection reply"
        send_msg = _callable(tool_runtime.module, "send_msg")
        reply_state = DeliveryState()
        with llm_chat_delivery_scope(reply_state):
            async with prepared_media_scope():
                await send_msg(session, [{"type": "text", "text": final_text}])
        for delivered_text in reply_state.delivered_texts:
            await persona_store_module.append_message("channel", "", "bot", "assistant", delivered_text)

        relative_path = "memes/1.png"
        files = _stored_images(meme_env.meme_dir)
        rows = await _image_rows(meme_env.session_factory)
        assert len(files) == len(rows) == 1
        assert rows[0].file_path == relative_path
        tool_messages = [message for message in payloads[1]["messages"] if message["role"] == "tool"]
        assert len(tool_messages) == 1
        assert json.loads(tool_messages[0]["content"])["ok"], tool_messages[0]["content"]
        assert "memes/1.png" not in tool_messages[0]["content"]
        assert meme_env.state.tag_result not in tool_messages[0]["content"]

        async with meme_env.session_factory() as database:
            history = list(
                (
                    await database.execute(
                        select(Conversation).where(Conversation.channel_id == "channel").order_by(Conversation.id)
                    )
                ).scalars()
            )
        assert [row.content for row in history] == ["Visible collection reply"]

        distractor_path = "memes/2.png"
        (meme_env.meme_dir / "2.png").write_bytes(_PNG_BYTES + b"distractor")
        async with meme_env.session_factory() as database:
            database.add(ImageTag(file_path=distractor_path, tags="reaction，happy，sticker", embedding_json=""))
            await database.commit()

        list_image_resources = _callable(tool_runtime.module, "list_image_resources")
        catalog = json.loads(await list_image_resources(limit=2, offset=0))
        catalog_paths = [entry["path"] for entry in catalog["images"]]
        assert catalog_paths == [distractor_path, relative_path]
        assert [entry["tags"] for entry in catalog["images"]] == [
            "reaction，happy，sticker",
            image_tag_catalog_summary(meme_env.state.tag_result),
        ]

        async def no_sleep(_seconds: float) -> None:
            return None

        prepare_image = _callable(tool_runtime.module, "prepare_image")
        batch_state = DeliveryState(sleep=no_sleep)
        with llm_chat_delivery_scope(batch_state):
            async with prepared_media_scope():
                prepared = await prepare_image(session=session, image_paths=catalog_paths)
                assert prepared["status"] == "prepared"
                assert len(prepared["media"]) == 2
                assert session.sent == [MessageChain(final_text)]
                assert batch_state.media_messages == batch_state.delivery_attempts == 0
                assert batch_state.delivered_texts == []
                for item in prepared["media"]:
                    assert item["kind"] == "image"
                    await send_msg(session, [{"type": "media", "media_ref": item["media_ref"]}])
        assert batch_state.confirmed_media_deliveries == 2
        assert len(batch_state.delivered_texts) == 2
        sent_chains = [cast(MessageChain, value) for value in session.sent[-2:]]
        assert [len(chain.get(Image)) for chain in sent_chains] == [1, 1]
        distractor_source = f"data:image/png;base64,{base64.b64encode(_PNG_BYTES + b'distractor').decode('ascii')}"
        collected_source = f"data:image/png;base64,{base64.b64encode(data).decode('ascii')}"
        assert [chain.get(Image)[0].src for chain in sent_chains] == [distractor_source, collected_source]
        assert all("file://" not in chain.get(Image)[0].src for chain in sent_chains)

        explicit_state = DeliveryState()
        with llm_chat_delivery_scope(explicit_state):
            async with prepared_media_scope():
                explicit_result = await prepare_image(session, r"please send memes\2.png")
                assert explicit_result["status"] == "prepared"
                assert explicit_state.media_messages == explicit_state.delivery_attempts == 0
                await send_msg(session, [{"type": "media", "media_ref": explicit_result["media_ref"]}])
        explicit_chain = cast(MessageChain, session.sent[-1])
        assert explicit_chain.get(Image)[0].src == distractor_source
        assert explicit_state.confirmed_media_deliveries == 1
        assert explicit_state.delivered_texts == [batch_state.delivered_texts[0]]

        async with meme_env.session_factory() as database:
            sent_history = list(
                (
                    await database.execute(
                        select(Conversation).where(Conversation.channel_id == "channel").order_by(Conversation.id)
                    )
                ).scalars()
            )
        assert [row.content for row in sent_history] == ["Visible collection reply"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision",
    [
        {"suitable": False, "sensitive": False, "tags": ""},
        {"suitable": True, "sensitive": True, "tags": "reaction"},
        {"suitable": "true", "sensitive": False, "tags": "reaction"},
    ],
)
async def test_snapshot_collection_checks_actual_pixels_and_rejects_unsuitable_or_private(
    meme_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    decision: dict[str, object],
) -> None:
    original = _PNG_BYTES + b"actual-private-source"
    inspected: list[bytes] = []

    async def classify(_config, data_url: str, *_args, **_kwargs) -> str:
        inspected.append(base64.b64decode(data_url.partition(",")[2]))
        return json.dumps(decision)

    monkeypatch.setattr(meme_store_module, "vision_completion", classify)
    with pytest.raises(MemeImportError, match="privacy-safe"):
        await _import_snapshot(
            meme_env.config,
            cast(Session, _MemeSession({"local://private": original})),
            Image.of(url="local://private"),
        )
    assert inspected == [original]
    assert not _stored_images(meme_env.meme_dir)
    assert not await _image_rows(meme_env.session_factory)
