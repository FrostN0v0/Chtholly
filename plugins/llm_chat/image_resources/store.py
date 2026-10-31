"""Scoped image resource persistence and freshly authorized reacquisition."""

from __future__ import annotations

from typing import TYPE_CHECKING
import asyncio
from secrets import token_hex
from datetime import datetime, timedelta
from collections.abc import Mapping

from sqlalchemy import delete, select, update
from entari_plugin_database import get_session

from .blobs import blob_path, read_blob, write_blob, resource_root, describe_bytes
from .models import ImageResource, ImageResourceUse, ImageResourceBlob
from ..models import ChatScope
from ..agent_context import current_agent_access, current_agent_access_is_live

if TYPE_CHECKING:
    from pathlib import Path

    from arclet.entari import Session

    from ..image_inputs import ImageSnapshot

TTL = timedelta(days=7)
MAX_GLOBAL_BYTES = 256 * 1024 * 1024
MAX_SCOPE_BYTES = 64 * 1024 * 1024
MAX_ACTOR_RESOURCES = 128
MAX_SCOPE_RESOURCES = 512
MAX_GLOBAL_RESOURCES = 4096
_LOCK = asyncio.Lock()


class ImageResourceError(RuntimeError):
    """A safe resource failure, without source URLs or storage paths."""


def _factory(session_factory):
    return session_factory or get_session


def _descriptor(row: ImageResource, blob: ImageResourceBlob) -> dict[str, object]:
    return {
        "resource_ref": row.resource_ref,
        "source": row.source,
        "mime": blob.mime,
        "bytes": blob.byte_count,
        "created_at": row.created_at.isoformat() + "Z",
        "expires_at": row.expires_at.isoformat() + "Z",
        "collection_allowed": row.collection_allowed and not row.no_save,
    }


async def _scope(db, scope_id: int, session: Session) -> ChatScope:
    scope = await db.get(ChatScope, scope_id)
    if scope is None or (scope.platform, scope.account_id, scope.channel_id) != (
        str(session.account.platform),
        str(session.account.self_id),
        str(session.channel.id),
    ):
        raise ImageResourceError("Image resource belongs to another conversation")
    return scope


def history_visibility_config():
    """Use the live native service's actual retention/visibility configuration."""
    from ..perception import get_channel_perception

    try:
        return getattr(get_channel_perception(), "config", None)
    except (LookupError, RuntimeError, ValueError):
        return None


async def source_state(scope_id: int, native_message_id: str, source_cursor: str = "", *, session_factory=None):
    from ..conversation_journal.store import native_message_state

    state = await native_message_state(scope_id, native_message_id, session_factory=_factory(session_factory))
    if state is not None or not source_cursor:
        return state
    # Legacy bounded perception is an explicit source authority, not a fabricated
    # full-journal row. Its retention/deletion/update boundary still applies.
    from plugins.channel_perception.models import AmbientMessage
    from plugins.channel_perception.queries import _readable_filters
    from plugins.channel_perception.schemas import PerceptionScope

    from .restrictions import forbids_saving

    config = history_visibility_config()
    if config is None:
        return None
    try:
        cursor = int(source_cursor)
    except ValueError:
        return None
    async with _factory(session_factory)() as db:
        scope = await db.get(ChatScope, scope_id)
        if scope is None:
            return None
        native_scope = PerceptionScope(scope.platform, scope.account_id, scope.guild_id, scope.channel_id)
        row = await db.scalar(
            select(AmbientMessage).where(
                *_readable_filters(native_scope, config),
                AmbientMessage.id == cursor,
                AmbientMessage.message_id == native_message_id,
            )
        )
        if row is None:
            return None
        return {
            "scope_id": scope_id,
            "platform": row.platform,
            "account_id": row.account_id,
            "channel_id": row.channel_id,
            "native_message_id": row.message_id,
            "message_ref": f"ambient:{row.id}",
            "revision": int(row.updated_at.timestamp() * 1_000_000),
            "deleted": row.deleted_at is not None,
            "no_save": forbids_saving(row.content),
            "image_count": row.image_count,
        }


async def _source_valid(row: ImageResource, *, session_factory=None) -> bool:
    if row.produced and row.source in {"generated", "web"}:
        return not row.no_save
    if not row.source_message_id or not row.source_message_ref:
        return False
    state = await source_state(row.scope_id, row.source_message_id, row.source_cursor, session_factory=session_factory)
    if not isinstance(state, Mapping):
        return False
    if state.get("deleted") or state.get("no_save") or state.get("revision") != row.source_revision:
        return False
    if (state.get("platform"), state.get("account_id"), state.get("channel_id"), state.get("message_ref")) != (
        row.platform,
        row.account_id,
        row.channel_id,
        row.source_message_ref,
    ):
        return False
    if row.source == "channel":
        from plugins.channel_perception.models import AmbientMessage
        from plugins.channel_perception.queries import _readable_filters
        from plugins.channel_perception.schemas import PerceptionScope

        config = history_visibility_config()
        if config is None:
            return False
        try:
            cursor = int(row.source_cursor)
        except ValueError:
            return False
        scope = PerceptionScope(row.platform, row.account_id, "", row.channel_id)
        async with _factory(session_factory)() as db:
            native = await db.scalar(
                select(AmbientMessage.message_id).where(
                    *_readable_filters(scope, config),
                    AmbientMessage.id == cursor,
                )
            )
        if native != row.source_message_id:
            return False
    return row.source_index > 0 and row.source_index <= int(state.get("image_count", 0))


async def _sweep(db, *, root: Path | None = None, now: datetime | None = None) -> None:
    moment = now or datetime.utcnow()
    await db.execute(
        delete(ImageResource).where((ImageResource.expires_at <= moment) | ImageResource.revoked.is_(True))
    )
    await db.execute(
        delete(ImageResourceUse).where(~ImageResourceUse.resource_ref.in_(select(ImageResource.resource_ref)))
    )
    unused = list(
        (
            await db.scalars(
                select(ImageResourceBlob).where(~ImageResourceBlob.digest.in_(select(ImageResource.digest)))
            )
        ).all()
    )
    for blob in unused:
        blob_path(blob.digest, root=root).unlink(missing_ok=True)
        await db.delete(blob)


async def initialize_image_resource_store(*, session_factory=None, root: Path | None = None) -> None:
    """Idempotently create native tables and reclaim expired/unreferenced work blobs."""
    async with _LOCK:
        async with _factory(session_factory)() as db:
            connection = await db.connection()
            await connection.run_sync(
                lambda conn: ImageResourceBlob.metadata.create_all(
                    conn, tables=[ImageResourceBlob.__table__, ImageResource.__table__, ImageResourceUse.__table__]
                )
            )
            await _sweep(db, root=root)
            await db.commit()
            digests = set((await db.scalars(select(ImageResourceBlob.digest))).all())
        for path in resource_root(root).iterdir():
            if path.is_file() and not path.is_symlink() and (path.name.startswith(".") or path.name not in digests):
                path.unlink(missing_ok=True)


async def save_snapshot(
    session: Session,
    snapshot: ImageSnapshot,
    *,
    source_message_id: str = "",
    source_index: int = 0,
    source_cursor: str = "",
    no_save: bool = False,
    session_factory=None,
    root: Path | None = None,
) -> str:
    """Cache exact original bytes, never a protocol locator or an audit attachment."""
    access = current_agent_access()
    if access is None or not current_agent_access_is_live() or no_save or snapshot.no_save:
        return ""
    if snapshot.resource_ref:
        return snapshot.resource_ref
    if snapshot.source not in {"direct", "quoted", "channel", "generated"} and not (
        snapshot.produced and snapshot.source == "web"
    ):
        return ""
    state = None
    if not snapshot.produced:
        if not source_message_id:
            return ""
        state = await source_state(access.scope_id, source_message_id, source_cursor, session_factory=session_factory)
        if not isinstance(state, Mapping) or state.get("deleted") or state.get("no_save"):
            return ""
        if source_index < 1 or source_index > int(state.get("image_count", 0)):
            return ""
    digest, mime = describe_bytes(snapshot.data)
    ref = "asset_" + token_hex(16)
    async with _LOCK:
        async with _factory(session_factory)() as db:
            scope = await _scope(db, access.scope_id, session)
            if state is not None and (state.get("platform"), state.get("account_id"), state.get("channel_id")) != (
                scope.platform,
                scope.account_id,
                scope.channel_id,
            ):
                return ""
            await _sweep(db, root=root)
            rows = list(
                (
                    await db.execute(
                        select(ImageResource, ImageResourceBlob).join(
                            ImageResourceBlob, ImageResource.digest == ImageResourceBlob.digest
                        )
                    )
                ).all()
            )
            actor_rows = [row for row, _ in rows if row.scope_id == access.scope_id and row.user_id == access.user_id]
            scope_count = sum(row.scope_id == access.scope_id for row, _ in rows)
            scope_bytes = sum(blob.byte_count for row, blob in rows if row.scope_id == access.scope_id)
            blobs = list((await db.scalars(select(ImageResourceBlob))).all())
            global_bytes = sum(blob.byte_count for blob in blobs)
            existing_blob = next((blob for blob in blobs if blob.digest == digest), None)
            if (
                len(rows) >= MAX_GLOBAL_RESOURCES
                or scope_count >= MAX_SCOPE_RESOURCES
                or len(actor_rows) >= MAX_ACTOR_RESOURCES
                or scope_bytes + len(snapshot.data) > MAX_SCOPE_BYTES
                or (existing_blob is None and global_bytes + len(snapshot.data) > MAX_GLOBAL_BYTES)
            ):
                await db.commit()
                return ""
            write_blob(snapshot.data, digest, root=root)
            if existing_blob is None:
                db.add(ImageResourceBlob(digest=digest, mime=mime, byte_count=len(snapshot.data)))
            row = ImageResource(
                resource_ref=ref,
                scope_id=access.scope_id,
                user_id=access.user_id,
                platform=scope.platform,
                account_id=scope.account_id,
                channel_id=scope.channel_id,
                actor_id=str(session.user.id),
                digest=digest,
                source=snapshot.source,
                produced=snapshot.produced,
                source_message_id=source_message_id,
                source_message_ref=str(state.get("message_ref", "")) if state is not None else "",
                source_revision=int(state.get("revision", 0)) if state is not None else 0,
                source_index=source_index,
                source_cursor=source_cursor,
                collection_allowed=snapshot.collection_allowed,
                no_save=False,
                created_at=datetime.utcnow(),
                expires_at=datetime.utcnow() + TTL,
            )
            db.add(row)
            db.add(
                ImageResourceUse(
                    resource_ref=ref,
                    scope_id=access.scope_id,
                    user_id=access.user_id,
                    turn_id=access.turn_id,
                    task_ref=str(getattr(access, "task_ref", None) or ""),
                )
            )
            if row.source_message_ref and not row.source_message_ref.startswith("ambient:"):
                from ..conversation_journal.store import touch_message

                await db.flush()
                await touch_message(db, scope_id=row.scope_id, message_ref=row.source_message_ref)
            await db.commit()
    return ref


async def acquire_resource(session: Session, resource_ref: str, *, session_factory=None, root: Path | None = None):
    """Reauthorize an identifier and issue a NEW local snapshot, never an old capability."""
    from ..image_inputs import current_image_inputs

    inputs = current_image_inputs()
    access = current_agent_access()
    if inputs is None or access is None or not current_agent_access_is_live():
        raise ImageResourceError("Image resources require an active generation")
    if not isinstance(resource_ref, str) or len(resource_ref) != 38 or not resource_ref.startswith("asset_"):
        raise ImageResourceError("Unknown image resource")
    async with _factory(session_factory)() as db:
        await _scope(db, access.scope_id, session)
        row = await db.get(ImageResource, resource_ref)
        if (
            row is None
            or (row.scope_id, row.user_id, row.actor_id) != (access.scope_id, access.user_id, str(session.user.id))
            or (row.platform, row.account_id, row.channel_id)
            != (str(session.account.platform), str(session.account.self_id), str(session.channel.id))
        ):
            raise ImageResourceError("Image resource is not available to this actor")
        if (
            row.revoked
            or row.no_save
            or row.expires_at <= datetime.utcnow()
            or not await _source_valid(row, session_factory=session_factory)
        ):
            raise ImageResourceError("Image resource source was deleted, changed, restricted, or expired")
        blob = await db.get(ImageResourceBlob, row.digest)
        if blob is None:
            raise ImageResourceError("Image resource bytes are no longer available")
        try:
            data = read_blob(row.digest, blob.mime, blob.byte_count, root=root)
        except (OSError, ValueError):
            raise ImageResourceError("Image resource bytes are unavailable or failed integrity checks") from None
        ref = inputs.register_bytes(
            session,
            source=row.source,
            key=("resource", row.resource_ref, access.turn_id),
            data=data,
            resource_ref=row.resource_ref,
            no_save=row.no_save,
            collection_allowed=row.collection_allowed,
            source_message_id=row.source_message_id,
            source_index=row.source_index,
            source_cursor=row.source_cursor,
            produced=row.produced,
        )
        use = await db.scalar(
            select(ImageResourceUse).where(
                ImageResourceUse.resource_ref == resource_ref, ImageResourceUse.turn_id == access.turn_id
            )
        )
        if use is None:
            db.add(
                ImageResourceUse(
                    resource_ref=resource_ref,
                    scope_id=access.scope_id,
                    user_id=access.user_id,
                    turn_id=access.turn_id,
                    task_ref=str(getattr(access, "task_ref", None) or ""),
                )
            )
        await db.commit()
        return {**_descriptor(row, blob), **inputs.view(ref)}


async def list_resources(session: Session, *, limit: int = 20, session_factory=None) -> list[dict[str, object]]:
    access = current_agent_access()
    if access is None or not current_agent_access_is_live():
        raise ImageResourceError("Image resources require an active generation")
    async with _factory(session_factory)() as db:
        await _scope(db, access.scope_id, session)
        rows = (
            await db.execute(
                select(ImageResource, ImageResourceBlob)
                .join(ImageResourceBlob, ImageResource.digest == ImageResourceBlob.digest)
                .where(
                    ImageResource.scope_id == access.scope_id,
                    ImageResource.user_id == access.user_id,
                    ImageResource.actor_id == str(session.user.id),
                    ImageResource.revoked.is_(False),
                    ImageResource.no_save.is_(False),
                    ImageResource.expires_at > datetime.utcnow(),
                )
                .order_by(ImageResource.created_at.desc())
                .limit(min(50, max(1, limit)))
            )
        ).all()
    return [_descriptor(row, blob) for row, blob in rows if await _source_valid(row, session_factory=session_factory)]


async def _resources_for(
    scope_id: int, user_id: str, *, turn_id: int | None = None, task_ref: str = "", session_factory=None
) -> list[dict[str, object]]:
    async with _factory(session_factory)() as db:
        query = (
            select(ImageResource, ImageResourceBlob, ImageResourceUse.required_role)
            .join(ImageResourceBlob, ImageResource.digest == ImageResourceBlob.digest)
            .join(ImageResourceUse, ImageResourceUse.resource_ref == ImageResource.resource_ref)
            .where(
                ImageResource.scope_id == scope_id,
                ImageResource.user_id == user_id,
                ImageResourceUse.scope_id == scope_id,
                ImageResourceUse.user_id == user_id,
                ImageResourceUse.required_role.in_(("", "source", "reference")),
            )
        )
        query = (
            query.where(ImageResourceUse.turn_id == turn_id)
            if turn_id is not None
            else query.where(ImageResourceUse.task_ref == task_ref)
        )
        rows = (
            await db.execute(
                query.distinct()
                .order_by(ImageResourceUse.required_role.desc(), ImageResource.created_at.desc())
                .limit(32)
            )
        ).all()
    result: dict[str, dict[str, object]] = {}
    for row, blob, role in rows:
        valid = (
            not row.revoked
            and not row.no_save
            and row.expires_at > datetime.utcnow()
            and await _source_valid(row, session_factory=session_factory)
        )
        if valid or role:
            item = {**_descriptor(row, blob), "available": valid}
            if role:
                item["required_role"] = role
            result.setdefault(row.resource_ref, item)
    return list(result.values())


async def resources_for_turn(scope_id: int, user_id: str, turn_id: int, *, session_factory=None):
    result = await _resources_for(scope_id, user_id, turn_id=turn_id, session_factory=session_factory)
    access = current_agent_access()
    if access is not None and (access.scope_id, access.user_id, access.turn_id) == (scope_id, user_id, turn_id):
        from ..image_inputs import current_image_inputs
        from ..core.media_delivery import current_media_requirements

        inputs = current_image_inputs()
        requirements = current_media_requirements()
        if inputs is not None and requirements is not None:
            bound = [(requirements.required_source, "source")] if requirements.required_source else []
            bound.extend((binding, "reference") for binding in requirements.required_references)
            for binding, role in bound:
                try:
                    view = inputs.view(binding[0])
                except RuntimeError:
                    view = {}
                if not view.get("resource_ref"):
                    result.append(
                        {
                            "resource_ref": "",
                            "source": str(view.get("source", "unavailable")),
                            "available": False,
                            "required_role": role,
                            "collection_allowed": False,
                        }
                    )
    return result[:32]


async def resources_for_task(scope_id: int, user_id: str, task_ref: str, *, session_factory=None):
    if not task_ref:
        return []
    return await _resources_for(scope_id, user_id, task_ref=task_ref, session_factory=session_factory)


async def bind_resources_to_task(
    scope_id: int, user_id: str, turn_id: int, task_ref: str, *, session_factory=None
) -> None:
    if not task_ref or len(task_ref) > 200:
        raise ValueError("Invalid image resource task reference")
    async with _factory(session_factory)() as db:
        await db.execute(
            update(ImageResourceUse)
            .where(
                ImageResourceUse.scope_id == scope_id,
                ImageResourceUse.user_id == user_id,
                ImageResourceUse.turn_id == turn_id,
                ImageResourceUse.task_ref.in_(("", task_ref)),
            )
            .values(task_ref=task_ref)
        )
        await db.commit()


async def mark_required_resource(resource_ref: str, role: str, *, session_factory=None) -> None:
    access = current_agent_access()
    if access is None or not current_agent_access_is_live() or role not in {"source", "reference"}:
        return
    async with _factory(session_factory)() as db:
        await db.execute(
            update(ImageResourceUse)
            .where(
                ImageResourceUse.resource_ref == resource_ref,
                ImageResourceUse.turn_id == access.turn_id,
                ImageResourceUse.scope_id == access.scope_id,
                ImageResourceUse.user_id == access.user_id,
            )
            .values(required_role=role)
        )
        await db.commit()


async def restore_required_resources(session, descriptors, *, session_factory=None, root: Path | None = None) -> None:
    """Freshly reauthorize required source identities; never downgrade missing pixels."""
    from ..image_inputs import ImageInputError, current_image_inputs
    from ..core.media_delivery import current_media_requirements

    inputs = current_image_inputs()
    requirements = current_media_requirements()
    if inputs is None or requirements is None or not requirements.intent.media_requested:
        return
    session = session or inputs.native_session
    if session is None:
        raise ImageResourceError("Required image sources need a real current input session")
    required = [
        item
        for item in descriptors[:32]
        if isinstance(item, Mapping) and item.get("required_role") in {"source", "reference"}
    ]
    new_inputs = inputs.input_views(session=session)
    references = []
    for item in required:
        role = item["required_role"]
        resource_ref = str(item.get("resource_ref", ""))
        binding = ("unavailable:" + resource_ref, "")
        try:
            # A genuine new answer image supersedes an older requested image; task
            # metadata must never force uploading stale pixels instead of that answer.
            if len(new_inputs) == 1:
                image_ref = str(new_inputs[0]["image_ref"])
            elif new_inputs:
                raise ImageResourceError("Multiple new answer images require an explicit source selection")
            else:
                acquired = await acquire_resource(session, resource_ref, session_factory=session_factory, root=root)
                image_ref = str(acquired["image_ref"])
            snapshot = await inputs.resolve(session, image_ref, purpose="edit" if role == "source" else "reference")
            binding = (snapshot.image_ref, snapshot.digest)
            if snapshot.resource_ref:
                await mark_required_resource(snapshot.resource_ref, str(role), session_factory=session_factory)
        except (ImageResourceError, ImageInputError):
            pass
        if role == "source":
            requirements.bind_source(*binding)
        else:
            references.append(binding)
    if references:
        requirements.bind_references(references)


async def load_message_image(
    scope_id: int, message_ref: str, index: int, *, session_factory=None, root: Path | None = None
) -> tuple[bytes, str] | None:
    from ..conversation_journal.store import authorize_message_image

    state = await authorize_message_image(scope_id, message_ref, index, session_factory=_factory(session_factory))
    if not isinstance(state, Mapping) or state.get("deleted") or state.get("no_save"):
        return None
    async with _factory(session_factory)() as db:
        rows = (
            await db.execute(
                select(ImageResource, ImageResourceBlob)
                .join(ImageResourceBlob, ImageResource.digest == ImageResourceBlob.digest)
                .where(
                    ImageResource.scope_id == scope_id,
                    ImageResource.source_message_ref == message_ref,
                    ImageResource.source_revision == state.get("revision"),
                    ImageResource.source_index == index + 1,
                    ImageResource.revoked.is_(False),
                    ImageResource.no_save.is_(False),
                    ImageResource.expires_at > datetime.utcnow(),
                )
                .limit(1)
            )
        ).first()
    if rows is None or not await _source_valid(rows[0], session_factory=session_factory):
        return None
    try:
        return read_blob(rows[0].digest, rows[1].mime, rows[1].byte_count, root=root), rows[1].mime
    except (OSError, ValueError):
        return None


async def available_message_images_batch(
    scope_id: int, sources: list[tuple[str, int]], *, session_factory=None, root: Path | None = None
) -> dict[str, dict[int, bool]]:
    """One bounded metadata query; no image bodies or network on timeline lists."""
    revisions = dict(sources[:101])
    if not revisions:
        return {}
    async with _factory(session_factory)() as db:
        rows = (
            await db.execute(
                select(ImageResource, ImageResourceBlob)
                .join(ImageResourceBlob, ImageResource.digest == ImageResourceBlob.digest)
                .where(
                    ImageResource.scope_id == scope_id,
                    ImageResource.source_message_ref.in_(revisions),
                    ImageResource.revoked.is_(False),
                    ImageResource.no_save.is_(False),
                    ImageResource.expires_at > datetime.utcnow(),
                )
                .limit(MAX_GLOBAL_RESOURCES)
            )
        ).all()
    available: dict[str, dict[int, bool]] = {}
    present_blobs: dict[str, bool] = {}
    for row, blob in rows:
        if row.source_revision != revisions.get(row.source_message_ref):
            continue
        if row.digest not in present_blobs:
            try:
                path = blob_path(row.digest, root=root)
                present_blobs[row.digest] = path.is_file() and path.stat().st_size == blob.byte_count
            except (OSError, ValueError):
                present_blobs[row.digest] = False
        if present_blobs[row.digest]:
            available.setdefault(row.source_message_ref, {})[row.source_index - 1] = True
    return available


async def available_message_images(
    scope_id: int, message_ref: str, revision: int, *, session_factory=None, root: Path | None = None
) -> dict[int, bool]:
    result = await available_message_images_batch(
        scope_id, [(message_ref, revision)], session_factory=session_factory, root=root
    )
    return result.get(message_ref, {})
