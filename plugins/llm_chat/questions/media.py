"""Carry exact image roles through a question without carrying any capabilities."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from hashlib import sha256
from collections.abc import Mapping

from .checkpoint import checkpoint_media
from ..agent_context import current_agent_access
from ..perception import get_channel_perception
from ..image_inputs import ImageInputError, current_image_inputs
from ..core.image_source import IMAGE_FETCH_TIMEOUT, fetch_image_bytes
from ..core.media_delivery import current_media_requirements
from ..message_images.source import MessageImageSource
from ..message_images.protocol import fetch_message_image
from ..image_resources.store import ImageResourceError, acquire_resource, source_state

if TYPE_CHECKING:
    from arclet.entari import Session

    from .runtime import QuestionResume
    from ..image_inputs import ImageInputs


def _scope(session: Session) -> tuple[str, str, str]:
    return str(session.account.platform), str(session.account.self_id), str(session.channel.id)


def _record_matches(
    state: Mapping[str, object] | None, session: Session, message_id: str, index: int,
) -> bool:
    return bool(
        state is not None
        and (state.get("platform"), state.get("account_id"), state.get("channel_id")) == _scope(session)
        and state.get("native_message_id") == message_id
        and not (state.get("deleted") or state.get("no_save"))
        and 0 < index <= cast(int, state["image_count"])
    )


def _saved_record(
    state: Mapping[str, object], session: Session, message_id: str, index: int, cursor: str = "",
) -> dict[str, object] | None:
    if cursor and not message_id:
        message_id = str(state.get("native_message_id", ""))
    if not _record_matches(state, session, message_id, index):
        return None
    return {
        "native_id": message_id,
        "record_ref": state["message_ref"],
        "revision": state["revision"],
        "index": index,
        "cursor": cursor,
    }


async def _quoted_record(session: Session, scope_id: int, quote_id: str) -> dict[str, object] | None:
    state = await source_state(scope_id, quote_id)
    if state is not None and state.get("image_count") == 1:
        return _saved_record(state, session, quote_id, 1)
    if state is not None and (state.get("deleted") or state.get("no_save")):
        return None
    try:
        quoted = await get_channel_perception().replied_message(session)
    except (LookupError, RuntimeError, ValueError):
        return None
    if quoted is None or quoted.get("image_count") != 1:
        return None
    cursor = quoted.get("cursor")
    if not isinstance(cursor, str) or not cursor:
        return None
    state = await source_state(scope_id, quote_id, cursor)
    return _saved_record(state, session, quote_id, 1, cursor) if state is not None else None


async def capture_question_media(session: Session) -> list[dict[str, object]]:
    """Capture bound roles first, then remaining original input positions as candidates."""
    access = current_agent_access()
    inputs = current_image_inputs()
    requirements = current_media_requirements()
    if access is None or inputs is None or requirements is None:
        return []
    # A re-ask must snapshot the restored task bindings, not bind the latest answer
    # image over a source or reference which is already known (or known missing).
    if (
        requirements.intent.media_requested
        and requirements.required_source is None
        and not requirements.required_references
    ):
        try:
            await inputs.bind_media_requirements(session)
        except ImageInputError:
            # Asking is still valid when a source cannot be fetched. Preserve its
            # exact record position below instead of demanding that the fetch succeed.
            pass
    selected = []
    if requirements.required_source is not None:
        selected.append(("source", *requirements.required_source))
    selected.extend(("reference", ref, digest) for ref, digest in requirements.required_references)
    candidates = inputs.input_views()
    known = {ref for _, ref, _ in selected}
    result = []
    if requirements.intent.requires_source_edit and requirements.required_source is None:
        from .runtime import _quote_id

        request = inputs.edit_request_session(session)
        quote_id = _quote_id(request) if access.task_ref is None else ""
        possible = inputs.input_views(session=request)
        if quote_id:
            possible = [view for view in possible if view.get("source") == "quoted"]
        if len(possible) == 1:
            ref = str(possible[0]["image_ref"])
            selected.append(("source", ref, ""))
            known.add(ref)
        elif quote_id and not possible:
            record = await _quoted_record(request, access.scope_id, quote_id)
            result.append({"role": "source", "source": "quoted", "record": record})
    selected.extend(
        ("input", str(view["image_ref"]), "") for view in candidates if view.get("image_ref") not in known
    )
    for role, ref, digest in selected:
        if ref.startswith("unavailable:"):
            # The identified missing entry is already in the previous checkpoint.
            continue
        view = inputs.view(ref)
        item: dict[str, object] = {
            "role": role,
            "source": view["source"],
            "digest": digest,
            "input_index": view.get("original_index", view["index"]),
            "steer_sequence": view.get("steer_sequence", 1),
        }
        location = inputs.native_image_location(ref)
        if location is not None:
            message_id, index, cursor, no_save = location
            if no_save:
                if role != "input":
                    result.append({"role": role, "source": view["source"]})
                continue
            state = await source_state(access.scope_id, message_id, cursor)
            if state is not None and (record := _saved_record(state, session, message_id, index, cursor)) is not None:
                item["record"] = record
        if resource_ref := view.get("resource_ref"):
            item["resource_ref"] = resource_ref
        if role != "input" or "record" in item or "resource_ref" in item:
            result.append(item)
    return result


async def _recover_record(
    session: Session,
    inputs: ImageInputs,
    scope_id: int,
    record: Mapping[str, object],
    digest: str,
    *,
    session_factory=None,
) -> str:
    native_id = cast(str, record["native_id"])
    index = cast(int, record["index"])
    cursor = cast(str, record["cursor"])

    async def current() -> Mapping[str, object] | None:
        state = await source_state(scope_id, native_id, cursor, session_factory=session_factory)
        if (
            state is not None
            and _record_matches(state, session, native_id, index)
            and (state.get("message_ref"), state.get("revision")) == (record["record_ref"], record["revision"])
        ):
            return state
        return None

    state = await current()
    if state is None:
        return ""
    try:
        async with asyncio.timeout(IMAGE_FETCH_TIMEOUT + 4.0):
            if cursor:
                # Recheck public-channel visibility on the same native cursor;
                # any known prior pixel digest is checked before registration.
                urls = await get_channel_perception().message_image_sources(session, cursor)
                data = await fetch_image_bytes(session, urls[index - 1]) if index <= len(urls) else None
            else:
                origin = MessageImageSource(
                    scope_id=scope_id,
                    message_ref=str(state["message_ref"]),
                    revision=cast(int, state["revision"]),
                    index=index - 1,
                    platform=str(state["platform"]),
                    account_id=str(state["account_id"]),
                    channel_id=str(state["channel_id"]),
                    native_message_id=native_id,
                    speaker_id=str(state.get("speaker_id", "")),
                    direction=str(state.get("direction", "")),
                    fingerprint=str(state.get("fingerprint", "")),
                    image_count=cast(int, state["image_count"]),
                    reply_to_native_id=str(state.get("reply_to_native_id", "")),
                )
                fetched = await fetch_message_image(origin, account_resolver=lambda *_: session.account)
                data = fetched[0] if fetched else None
    except (LookupError, OSError, RuntimeError, ValueError):
        return ""
    if not data or (digest and sha256(data).hexdigest() != digest) or await current() != state:
        return ""
    return inputs.register_bytes(
        session, source="channel" if cursor else "quoted", key=("question-record", native_id, index, record["revision"]),
        data=data, source_message_id=native_id, source_cursor=cursor, source_index=index, collection_allowed=False,
    )


async def restore_question_media(
    session: Session | None, resume: QuestionResume, *, session_factory=None,
) -> list[dict[str, object]]:
    """Freshly authorize only this task's images and expose their new refs to the model."""
    access = current_agent_access()
    inputs = current_image_inputs()
    requirements = current_media_requirements()
    if (
        access is None or inputs is None or requirements is None
        or (access.scope_id, access.user_id, access.task_ref) != (resume.scope_id, resume.user_id, resume.task_ref)
    ):
        return []
    session = session or inputs.native_session
    if (
        session is None
        or str(session.user.id) != resume.platform_user_id
        or str(getattr(getattr(session.event, "message", None), "id", "")) != resume.message_id
    ):
        return []
    entries = checkpoint_media(resume.checkpoint)
    facts = []
    references = []
    candidates = []
    has_original_candidates = False
    for position, item in enumerate(entries, 1):
        role, digest = item["role"], str(item.get("digest", ""))
        if role != "input" and not requirements.intent.media_requested:
            continue
        resource_ref, record = item.get("resource_ref"), item.get("record")
        purpose = "edit" if role == "source" else "reference"
        snapshot = None
        if isinstance(resource_ref, str) and resource_ref:
            try:
                acquired = await acquire_resource(session, resource_ref, session_factory=session_factory)
                actual = await inputs.resolve(session, str(acquired["image_ref"]), purpose=purpose)
                if not digest or actual.digest == digest:
                    snapshot = actual
            except (ImageInputError, ImageResourceError):
                pass
        if snapshot is None and isinstance(record, Mapping):
            try:
                image_ref = await _recover_record(
                    session, inputs, access.scope_id, record, digest, session_factory=session_factory,
                )
                if image_ref:
                    snapshot = await inputs.resolve(session, image_ref, purpose=purpose)
            except ImageInputError:
                pass
        item_view: dict[str, object] = {
            "role": role,
            "position": position,
            "available": snapshot is not None,
            "source": item.get("source"),
        }
        if item.get("input_index"):
            item_view.update(input_index=item["input_index"], steer_sequence=item["steer_sequence"])
        binding = (f"unavailable:question-image-{position}", "")
        if snapshot is not None:
            binding = (snapshot.image_ref, snapshot.digest)
            item_view["image_ref"] = snapshot.image_ref
        if role == "source":
            requirements.bind_source(*binding)
        elif role == "reference":
            references.append(binding)
        else:
            has_original_candidates = True
            if snapshot is not None:
                candidates.append(snapshot.image_ref)
        facts.append(item_view)
    if references:
        requirements.bind_references(references)
    if requirements.intent.requires_source_edit and requirements.required_source is None and has_original_candidates:
        inputs.bind_task_image_candidates(candidates)
    return facts
