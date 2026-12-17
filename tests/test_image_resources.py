"""Native ORM and byte-level regressions for scoped durable image work assets."""

from __future__ import annotations

import zlib
from email import policy
from types import SimpleNamespace
import base64
import json
import struct
from typing import Any, cast
from pathlib import Path
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from email.parser import BytesParser

import httpx
import pytest
from sqlalchemy import func, select, update
from arclet.entari import Session
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat.models import ChatScope
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat import perception as perception_module
from plugins.llm_chat.image_inputs import ImageInputs, ImageInputError, image_inputs_scope, image_reference_identity
from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
from plugins.llm_chat.core.delivery import DeliveryError, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.core.media_delivery import MediaIntent, media_intent_scope
from plugins.llm_chat.prepared_media import consume_media, resolve_media, prepared_media_scope, media_reference_identity
from plugins.llm_chat.image_resources import blobs, store, register_image_resource_tools
from plugins.llm_chat.tools.inspect_image import register_inspect_image
from plugins.llm_chat.tools.prepare_image_ref import register_prepare_image_ref
from plugins.llm_chat.tools._rendering import prepare_image_bytes
from plugins.llm_chat.tools.edit_image import ImageEditToolContext, register_edit_image
from plugins.llm_chat.tools.generate_image import ImageGenerationToolContext, register_generate_image
from plugins.llm_chat.image_resources.models import ImageResource, ImageResourceBlob
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalMessageVersion
from plugins.llm_chat.tools.capture_web_reference import (
    ReferenceInspection,
    WebReferenceToolContext,
    register_capture_web_reference,
)
from plugins.llm_chat.web.policy import WebAccessError, WebAccessLimits, llm_chat_web_access_scope
from plugins.llm_chat.web import reference_capture


def pixel(red: int, green: int, blue: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes((0, red, green, blue))))
        + chunk(b"IEND", b"")
    )


RED, BLUE, GREEN = pixel(255, 0, 0), pixel(0, 0, 255), pixel(0, 255, 0)


class Dispatcher:
    plugin = SimpleNamespace(module=SimpleNamespace(__name__=__name__))

    def __call__(self, function):
        return function


def session(*, actor="actor", account="bot", channel="room", message="input") -> Session:
    return cast(
        Session,
        SimpleNamespace(
            account=SimpleNamespace(platform="test", self_id=account),
            channel=SimpleNamespace(id=channel),
            user=SimpleNamespace(id=actor),
            event=SimpleNamespace(message=SimpleNamespace(id=message)),
            elements=[],
            quote=None,
        ),
    )


@pytest.fixture
async def resources(tmp_path: Path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'resources.sqlite'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    root = tmp_path / "work-blobs"
    root.mkdir()
    monkeypatch.setattr(store, "get_session", factory)
    original_root = blobs.resource_root
    monkeypatch.setattr(blobs, "resource_root", lambda override=None: original_root(override or root))
    monkeypatch.setattr(store, "resource_root", lambda override=None: original_root(override or root))
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as db, db.begin():
        db.add(ChatScope(id=1, platform="test", account_id="bot", channel_id="room"))
        db.add(ChatScope(id=2, platform="test", account_id="other-bot", channel_id="room"))
        db.add(
            JournalMessage(
                id=1,
                message_ref="message_native",
                scope_id=1,
                native_message_id="input",
                direction="incoming",
                speaker_id="actor",
                version=1,
                revision=1,
            )
        )
        db.add(JournalMessageVersion(message_id=1, version=1, fingerprint="original", image_count=1))
    await store.initialize_image_resource_store(session_factory=factory, root=root)
    try:
        yield SimpleNamespace(factory=factory, engine=engine, root=root, audit=tmp_path / "audit")
    finally:
        await engine.dispose()


@asynccontextmanager
async def generation(resources, *, turn=1, actor="actor", account="bot", scope=1, raw=""):
    native = session(actor=actor, account=account, message=f"turn-{turn}")
    inputs = ImageInputs(attachment_root=resources.audit)
    inputs.bind_session(native)
    with (
        agent_access_scope(AgentAccessContext(scope, 1, turn, "unified:" + actor, raw_user_text=raw)),
        image_inputs_scope(inputs),
        llm_chat_delivery_scope(DeliveryState()),
    ):
        async with prepared_media_scope():
            try:
                yield native, inputs
            finally:
                await inputs.aclose()


@pytest.mark.asyncio
async def test_prepared_output_reuses_actual_bytes_after_consumption_and_fresh_registry(resources):
    async with generation(resources) as (native, inputs):
        prepared = await prepare_image_bytes(native, BLUE, warn=lambda _: None, tool_name="generate_image")
        source_ref = str(prepared["image_ref"])
        durable_ref = str(prepared["resource_ref"])
        assert source_ref.startswith("image_")
        assert durable_ref.startswith("asset_")
        assert (await inputs.resolve(native, source_ref, purpose="edit")).data == BLUE
        original_identity = await image_reference_identity(native, source_ref)
        assert media_reference_identity(native, str(prepared["media_ref"])) == original_identity
        consume_media(resolve_media(native, [str(prepared["media_ref"])]))
        assert (await inputs.resolve(native, source_ref, purpose="reference")).data == BLUE
        old_media = str(prepared["media_ref"])
    # Startup cleanup and a new registry model process restart: only SQLite and
    # LocalData survive; neither a media_ref nor old image_ref is accepted.
    await store.initialize_image_resource_store(session_factory=resources.factory, root=resources.root)
    async with generation(resources, turn=2) as (native, inputs):
        registered = register_image_resource_tools(cast(Any, Dispatcher()))
        listed = await registered["list_image_assets"](native)
        assert listed["assets"][0]["resource_ref"] == durable_ref
        acquired = await registered["acquire_image_resource"](native, durable_ref)
        assert acquired["image_ref"] != source_ref
        assert (await inputs.resolve(native, acquired["image_ref"], purpose="edit")).data == BLUE
        assert await image_reference_identity(native, acquired["image_ref"]) == original_identity
        fresh = inputs.register_bytes(native, source="direct", key="new-answer-pixels", data=GREEN)
        assert await image_reference_identity(native, fresh) != original_identity
        with pytest.raises(ImageInputError):
            await inputs.resolve(native, source_ref, purpose="edit")
        with pytest.raises(DeliveryError):
            resolve_media(native, [old_media])


@pytest.mark.asyncio
async def test_historical_original_provider_multipart_and_generated_output_are_distinct(resources):
    import litellm
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    async with generation(resources) as (native, inputs):
        original = inputs.register_bytes(
            native, source="quoted", key="history", data=RED, source_message_id="input", source_index=1
        )
        snapshot = await inputs.resolve(native, original, purpose="reference")
        historical = snapshot.resource_ref
        assert historical
    uploads = []

    async def receive(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/images/edits"
        envelope = f"Content-Type: {request.headers['content-type']}\r\nMIME-Version: 1.0\r\n\r\n".encode()
        multipart = BytesParser(policy=policy.default).parsebytes(envelope + await request.aread())
        uploaded = [
            part.get_payload(decode=True)
            for part in multipart.iter_parts()
            if part.get_param("name", header="content-disposition") == "image[]"
        ]
        uploads.append(uploaded)
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": base64.b64encode(BLUE).decode()}]})

    class Transport(AsyncHTTPHandler):
        def create_client(self, *_args, **_kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False)

    transport = Transport()
    model = SimpleNamespace(name="openai/gpt-image-2", api_key="test", base_url="https://image.test/v1", extra={})

    async def provider(**kwargs):
        return await cast(Any, litellm.aimage_edit)(client=transport, **kwargs)

    async def forbidden(**kwargs):
        pytest.fail("Requested image references must never use text-only generation")

    generate = register_generate_image(
        cast(Any, Dispatcher()),
        ImageGenerationToolContext(
            resolve_model=lambda _: model,
            generate=forbidden,
            edit=provider,
            warn=lambda _: None,
            timeout_seconds=10,
            quality="high",
            output_format="png",
            output_compression=100,
        ),
    )
    edit = register_edit_image(
        cast(Any, Dispatcher()),
        ImageEditToolContext(
            resolve_model=lambda _: model,
            edit=provider,
            warn=lambda _: None,
            timeout_seconds=10,
            quality="high",
            output_format="png",
            output_compression=100,
        ),
    )
    try:
        async with generation(resources, turn=2) as (native, inputs):
            acquired = await store.acquire_resource(native, historical)
            extra_pixels = [pixel(red, 1, 0) for red in range(4)]
            extra_refs = [
                inputs.register_bytes(native, source="web", key=index, data=data)
                for index, data in enumerate(extra_pixels)
            ]
            generated = await generate(
                native, "Use image one as the actual red reference", reference_image_refs=[acquired["image_ref"], *extra_refs]
            )
            assert (await inputs.resolve(native, generated["image_ref"], purpose="inspect")).data == BLUE
            await edit(
                native,
                "Edit the blue output",
                source_image_ref=generated["image_ref"],
                reference_image_refs=[acquired["image_ref"]],
            )
            assert uploads == [[RED, *extra_pixels], [BLUE, RED]]
            generated_durable = generated["resource_ref"]
        async with generation(resources, turn=3) as (native, inputs):
            acquired = await store.acquire_resource(native, generated_durable)
            await generate(native, "Use the prior blue output", reference_image_refs=[acquired["image_ref"]])
            assert uploads[-1] == [BLUE]
    finally:
        await transport.client.aclose()


@pytest.mark.asyncio
async def test_scope_actor_revision_expiry_integrity_and_no_save_fail_closed(resources):
    async with generation(resources) as (native, inputs):
        ref = inputs.register_bytes(
            native, source="quoted", key="source", data=RED, source_message_id="input", source_index=1
        )
        durable = (await inputs.resolve(native, ref, purpose="edit")).resource_ref
    for kwargs in ({"actor": "stranger"}, {"account": "other-bot", "scope": 2}):
        async with generation(resources, turn=2, **kwargs) as (native, _inputs):
            with pytest.raises(store.ImageResourceError):
                await store.acquire_resource(native, durable)
    async with resources.factory() as db, db.begin():
        await db.execute(update(JournalMessage).where(JournalMessage.id == 1).values(version=2))
        db.add(JournalMessageVersion(message_id=1, version=2, fingerprint="edited", image_count=1))
    async with generation(resources, turn=3) as (native, _inputs):
        with pytest.raises(store.ImageResourceError, match="changed"):
            await store.acquire_resource(native, durable)
    async with generation(resources, turn=4, raw="不要保存这张图片") as (native, inputs):
        prepared = await prepare_image_bytes(native, GREEN, warn=lambda _: None, tool_name="generate_image")
        assert "resource_ref" not in prepared
        with pytest.raises(ImageInputError, match="collection"):
            await inputs.resolve(native, prepared["image_ref"], purpose="collect")
    async with generation(resources, turn=5) as (native, _inputs):
        prepared = await prepare_image_bytes(native, BLUE, warn=lambda _: None, tool_name="generate_image")
        generated = str(prepared["resource_ref"])
    async with resources.factory() as db, db.begin():
        row = await db.get(ImageResource, generated)
        digest = row.digest
    blobs.blob_path(digest, root=resources.root).write_bytes(GREEN)
    async with generation(resources, turn=6) as (native, _inputs):
        with pytest.raises(store.ImageResourceError, match="integrity"):
            await store.acquire_resource(native, generated)
    async with resources.factory() as db, db.begin():
        await db.execute(
            update(ImageResource)
            .where(ImageResource.resource_ref == generated)
            .values(expires_at=datetime.utcnow() - timedelta(seconds=1))
        )
    await store.initialize_image_resource_store(session_factory=resources.factory, root=resources.root)
    async with resources.factory() as db:
        assert await db.get(ImageResource, generated) is None
        assert await db.get(ImageResourceBlob, digest) is None
    assert not blobs.blob_path(digest, root=resources.root).exists()


@pytest.mark.asyncio
async def test_dedup_never_upgrades_collection_and_quota_reclaims_last_blob(resources, monkeypatch):
    async with generation(resources) as (native, inputs):
        web = inputs.register_bytes(native, source="web", key="web", data=RED)
        assert (await inputs.resolve(native, web, purpose="reference")).resource_ref == ""
        with pytest.raises(ImageInputError):
            await inputs.resolve(native, web, purpose="collect")
        restricted = await prepare_image_bytes(
            native, RED, warn=lambda _: None, tool_name="generate_image", collection_allowed=False
        )
        own = await prepare_image_bytes(native, RED, warn=lambda _: None, tool_name="generate_image")
        assert restricted["resource_ref"] != own["resource_ref"]
        with pytest.raises(ImageInputError):
            await inputs.resolve(native, restricted["image_ref"], purpose="collect")
        assert (await inputs.resolve(native, own["image_ref"], purpose="collect")).data == RED
    async with resources.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ImageResourceBlob)) == 1
    monkeypatch.setattr(store, "MAX_ACTOR_RESOURCES", 2)
    async with generation(resources, turn=2) as (native, _inputs):
        capped = await prepare_image_bytes(native, GREEN, warn=lambda _: None, tool_name="generate_image")
        assert "resource_ref" not in capped
    async with resources.factory() as db, db.begin():
        await db.execute(
            update(ImageResource).where(ImageResource.resource_ref == restricted["resource_ref"]).values(revoked=True)
        )
    await store.initialize_image_resource_store(session_factory=resources.factory, root=resources.root)
    async with resources.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ImageResourceBlob)) == 1


@pytest.mark.asyncio
async def test_source_no_save_blocks_reacquisition_and_explicit_admin_pixels(resources):
    async with generation(resources) as (native, inputs):
        ref = inputs.register_bytes(
            native, source="quoted", key="native", data=RED, source_message_id="input", source_index=1
        )
        durable = (await inputs.resolve(native, ref, purpose="inspect")).resource_ref
    assert await store.load_message_image(1, "message_native", 0) == (RED, "image/png")
    async with resources.factory() as db, db.begin():
        await db.execute(
            update(JournalMessageVersion).where(JournalMessageVersion.message_id == 1).values(no_save=True)
        )
    async with generation(resources, turn=2) as (native, _inputs):
        with pytest.raises(store.ImageResourceError):
            await store.acquire_resource(native, durable)
    assert await store.load_message_image(1, "message_native", 0) is None
    assert await store.load_message_image(2, "message_native", 0) is None


@pytest.mark.asyncio
async def test_selected_web_source_reaches_provider_and_failed_edit_prepares_no_output(resources):
    calls = []
    model = SimpleNamespace(name="openai/gpt-image-2", api_key="test", base_url="https://image.test/v1", extra={})

    async def provider(**kwargs):
        calls.append(kwargs)
        return {"data": [{"b64_json": base64.b64encode(GREEN).decode()}]}

    async def refused_provider(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("provider declined the edit")

    def make_edit(call):
        return register_edit_image(
            cast(Any, Dispatcher()),
            ImageEditToolContext(
                resolve_model=lambda _: model,
                edit=call,
                warn=lambda _: None,
                timeout_seconds=10,
                quality="high",
                output_format="png",
                output_compression=100,
            ),
        )

    async with generation(resources, raw="把这张网页截图的背景删掉") as (native, inputs):
        screenshot = await prepare_image_bytes(native, BLUE, warn=lambda _: None, tool_name="screenshot_web_page")
        assert str(screenshot["resource_ref"]).startswith("asset_")
        source_ref = str(screenshot["image_ref"])
        reference_bytes = [pixel(0, green, 0) for green in range(1, 6)]
        refs = [
            inputs.register_bytes(native, source="web", key=("web", index), data=data)
            for index, data in enumerate(reference_bytes)
        ]
        with media_intent_scope(MediaIntent(True, True)):
            with pytest.raises(DeliveryError, match="image editing service is unavailable"):
                await make_edit(refused_provider)(native, "Change the background", source_ref, refs)
            result = await make_edit(provider)(native, "Change the background", source_ref, refs)
        assert (await inputs.resolve(native, result["image_ref"], purpose="inspect")).data == GREEN
        assert [call["image"] for call in calls] == [[BLUE, *reference_bytes], [BLUE, *reference_bytes]]
        with pytest.raises(ImageInputError):
            await inputs.resolve(native, source_ref, purpose="collect")
    async with generation(resources, turn=2) as (native, inputs):
        reacquired = await store.acquire_resource(native, str(screenshot["resource_ref"]))
        assert not reacquired["collection_allowed"]
        for purpose in ("reference", "edit", "send"):
            assert (await inputs.resolve(native, reacquired["image_ref"], purpose=purpose)).data == BLUE


@pytest.mark.asyncio
async def test_capture_without_intent_uses_exact_web_pixels_even_without_vision(resources, monkeypatch):
    originals = {f"https://images.example.org/{i}.png": pixel(i, 0, 0) for i in range(1, 7)}

    async def fetch_direct(url):
        return originals[url], "image/png"

    monkeypatch.setattr(reference_capture, "_fetch_public_direct_image", fetch_direct)

    async def describe(data, _purpose):
        if data == next(iter(originals.values())):
            raise RuntimeError("vision service unavailable")
        return ReferenceInspection(False, "The requested subject is absent.")

    dispatcher = cast(Any, Dispatcher())
    runtime = WebReferenceToolContext(pytest.fail, describe, lambda _: None)
    target = register_capture_web_reference(dispatcher, runtime)
    prepare = register_prepare_image_ref(dispatcher)
    async with generation(resources) as (native, inputs):
        with llm_chat_web_access_scope(WebAccessLimits(0, 7, 7)):
            with pytest.raises(WebAccessError):
                await target(native, "http://127.0.0.1/photo.png")
            results = [
                json.loads(await target(native, url, purpose="portrait" if index < 2 else ""))
                for index, url in enumerate(originals)
            ]
        unavailable, mismatch, *_ = results
        assert unavailable["matched_subject"] is None and unavailable["description"] == ""
        assert mismatch["matched_subject"] is False and mismatch["description"] == "The requested subject is absent."
        for result, data in zip(results, originals.values(), strict=True):
            ref = result["image_ref"]
            assert (await inputs.resolve(native, ref, purpose="inspect")).data == data
            prepared = await prepare(ref, session=native)
            (item,) = resolve_media(native, [prepared["media_ref"]])
            assert base64.b64decode(item.element.src.partition(",")[2]) == data
            assert item.origin == {"kind": "web", "site": "images.example.org"}
    async with generation(resources, turn=2) as (native, _inputs):
        with pytest.raises(ImageInputError, match="Unknown image reference"):
            await prepare(results[0]["image_ref"], session=native)


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["sparse", "sparse_no_save", "confirmed_empty", "withdrawn"])
async def test_history_image_uses_readable_ambient_revision_for_a_bodyless_receipt(resources, monkeypatch, receipt):
    async with resources.factory() as db, db.begin():
        db.add(JournalMessage(
            id=2, message_ref="bot-receipt", scope_id=1, native_message_id="historical",
            direction="outgoing", speaker_id="bot", version=1, revision=1,
        ))
        db.add(JournalMessageVersion(
            message_id=2, version=1, fingerprint="receipt", image_count=0,
            content_available=receipt == "confirmed_empty", deleted=receipt == "withdrawn",
            no_save=receipt == "sparse_no_save",
        ))

    revision = 1
    downloads = []

    async def message_image_state(_platform, _account, _channel, _cursor):
        return {"native_message_id": "historical", "revision": revision, "content": "[Image]", "image_count": 1}

    monkeypatch.setattr(
        perception_module, "get_channel_perception", lambda: SimpleNamespace(message_image_state=message_image_state),
    )

    async def load():
        downloads.append(revision)
        return RED

    async with generation(resources) as (native, inputs):
        ref = inputs.register(
            native, source="channel", key="history", source_cursor="visible", source_index=1, load=load,
        )
        if receipt in {"confirmed_empty", "withdrawn"}:
            with pytest.raises(ImageInputError, match="no longer visible"):
                await inputs.resolve(native, ref, purpose="edit")
            assert not downloads
            return
        observed = await inputs.resolve(native, ref, purpose="inspect")
        assert (await inputs.resolve(native, ref, purpose="edit")).data == observed.data == RED
        assert downloads == [1]
        if receipt == "sparse_no_save":
            assert observed.no_save and not observed.resource_ref
            return

    async with generation(resources, turn=2) as (native, inputs):
        acquired = await store.acquire_resource(native, observed.resource_ref)
        assert (await inputs.resolve(native, acquired["image_ref"], purpose="edit")).data == RED
    revision = 2
    async with generation(resources, turn=3) as (native, _inputs):
        with pytest.raises(store.ImageResourceError, match="changed"):
            await store.acquire_resource(native, observed.resource_ref)


@pytest.mark.asyncio
async def test_lazy_history_uses_live_visibility_service_and_preserves_original_for_edit(resources, monkeypatch):
    from arclet.entari.plugin.model import current_plugin

    from plugins.llm_chat.core.image_source import fetch_image_bytes

    lookups = []
    downloads = []
    uploaded = []

    async def message_image_state(platform, account_id, channel_id, cursor):
        lookups.append((platform, account_id, channel_id, cursor))
        if cursor != "visible":
            return None
        return {"native_message_id": "historical", "revision": 1, "content": "不要保存这张图片", "image_count": 1}

    monkeypatch.setattr(
        perception_module, "get_channel_perception", lambda: SimpleNamespace(message_image_state=message_image_state)
    )

    async def provider(**request):
        uploaded.extend(request["image"])
        return {"data": [{"b64_json": base64.b64encode(GREEN).decode()}]}

    dispatcher = cast(Any, Dispatcher())
    inspect = register_inspect_image(dispatcher, LLMChatConfig(), pytest.fail)
    edit = register_edit_image(
        dispatcher,
        ImageEditToolContext(
            lambda _: SimpleNamespace(name="image", api_key="key", base_url="https://image.test/v1", extra={}),
            provider, pytest.fail, 1, "high", "png", 100,
        ),
    )
    async with generation(resources) as (native, inputs):
        async def download(url):
            downloads.append(url)
            return RED

        native.download = download
        inputs.supports_image_input = True

        async def load():
            return await fetch_image_bytes(native, "local://original")

        ref = inputs.register(native, source="channel", key="visible", source_cursor="visible", source_index=1, load=load)
        expired = inputs.register(native, source="channel", key="gone", source_cursor="gone", source_index=1, load=load)
        token = current_plugin.set(None)
        try:
            observed = await inspect(ref, session=native)
            assert observed["inspection"] == "pixels_queued_for_next_model_request"
            assert inputs.drain_inspections()[0].data == RED
            result = await edit(native, "Replace the background", ref)
            assert uploaded == [RED] and downloads == ["local://original"]
            assert "resource_ref" not in result
            for purpose in ("inspect", "edit"):
                with pytest.raises(ImageInputError, match="no longer visible"):
                    await inputs.resolve(native, expired, purpose=purpose)
            assert downloads == ["local://original"]
            assert not list(resources.audit.glob("*.png"))
        finally:
            current_plugin.reset(token)
    assert lookups[0] == ("test", "bot", "room", "visible")


@pytest.mark.asyncio
async def test_history_truncation_registers_only_visible_rows_and_fetches_each_message_once(tmp_path):
    from plugins.llm_chat.channel_message_refs import ChannelMessageReferences, channel_message_scope
    from plugins.llm_chat.tools.read_channel_messages import register_read_channel_messages

    native = session()
    downloads = []
    source_reads = []

    async def download(source):
        downloads.append(source)
        return RED if source.endswith("first") else BLUE

    native.download = download

    class Perception:
        async def recent_messages(self, *_args, **_kwargs):
            return [
                {"cursor": "1", "content": "hidden" * 3000, "image_count": 8},
                {"cursor": "2", "content": "visible", "image_count": 2},
            ], ""

        async def message_image_sources(self, _session, cursor):
            source_reads.append(cursor)
            return ["local://first", "local://second"]

    inputs = ImageInputs(attachment_root=tmp_path / "audit")
    target = register_read_channel_messages(cast(Any, Dispatcher()), lambda: cast(Any, Perception()))
    try:
        with image_inputs_scope(inputs), channel_message_scope(ChannelMessageReferences()):
            result = json.loads(await target(session=native))
            assert len(result["messages"]) == 1
            assert result["messages"][0]["content"] == "visible"
            assert result["truncated"] is True
            assert inputs.source_count("channel") == 2
            first, second = result["messages"][0]["images"]
            assert (await inputs.resolve(native, first["image_ref"], purpose="reference")).data == RED
            assert (await inputs.resolve(native, second["image_ref"], purpose="reference")).data == BLUE
            assert source_reads == ["2"]
            assert downloads == ["local://first", "local://second"]
    finally:
        await inputs.aclose()


@pytest.mark.asyncio
async def test_tag_image_accepts_own_generated_meme_but_autonomous_work_has_no_write_grant(resources):
    from plugins.llm_chat.config import LLMChatConfig
    from plugins.llm_chat.meme_store import MemeImportError, MemeImportResult
    from plugins.llm_chat.tools.tag_image import TagImageToolContext, register_tag_image

    imported = []

    async def import_snapshot(_config, snapshot):
        imported.append(snapshot.data)
        return MemeImportResult("created", "memes/private-path.png", "private-tags")

    target = register_tag_image(
        cast(Any, Dispatcher()),
        TagImageToolContext(
            config=LLMChatConfig(),
            import_snapshot=import_snapshot,
        ),
    )
    async with generation(resources) as (native, _inputs):
        prepared = await prepare_image_bytes(native, BLUE, warn=lambda _: None, tool_name="generate_image")
        result = await target(native, str(prepared["image_ref"]))
        assert "private" not in result
        assert imported == [BLUE]
        with agent_access_scope(AgentAccessContext(1, 1, 1, "unified:actor", trigger_kind="autonomous")):
            with pytest.raises(MemeImportError, match="no user collection write permission"):
                await target(native, str(prepared["image_ref"]))
        assert imported == [BLUE]
