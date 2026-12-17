"""Exact media and respondent evidence across clarification generations."""

from __future__ import annotations

from types import SimpleNamespace
from dataclasses import replace

import pytest
from satori import Channel, ChannelType, MessageObject
from sqlalchemy import update
from test_image_resources import RED, BLUE, GREEN, pixel, generation
from test_image_resources import resources as resources
from test_questions_workflow import open_question
from test_questions_workflow import questions_db as questions_db
from test_message_image_protocol import inline

from plugins.llm_chat.models import AgentTurn
from plugins.llm_chat.questions import store, runtime
from plugins.llm_chat.agent_context import agent_access_scope, current_agent_access
from plugins.llm_chat.image_inputs import ImageInputError
from plugins.llm_chat.core.media_delivery import MediaIntent, media_intent_scope
from plugins.llm_chat.image_resources import blobs
from plugins.llm_chat.questions.media import capture_question_media, restore_question_media
from plugins.llm_chat.questions.checkpoint import build_checkpoint
from plugins.llm_chat.conversation_journal.models import JournalMessageVersion
from plugins.llm_chat.conversation_journal.projection import project, incoming_message_elements

pytest_plugins = ["native_chat_helpers"]


async def _record(resources, *images: bytes) -> MessageObject:
    message = MessageObject(
        id="input",
        content="".join(f'<img src="{inline(image)}"/>' for image in images),
        channel=Channel(id="room", type=ChannelType.TEXT),
    )
    elements, reply_to = incoming_message_elements(message)
    projection = project(elements, reply_to=reply_to)
    async with resources.factory() as db, db.begin():
        await db.execute(update(JournalMessageVersion).where(JournalMessageVersion.message_id == 1).values(
            fingerprint=projection.fingerprint, image_count=projection.image_count,
        ))
    return message


def _resume(checkpoint, *, message: str = "turn-2") -> runtime.QuestionResume:
    return runtime.QuestionResume(
        question_ref="question-color",
        task_ref="task-design",
        scope_id=1,
        session_id=1,
        user_id="unified:actor",
        platform_user_id="actor",
        message_id=message,
        source_revision="answer-version",
        original_work="Edit the base and use the references in this order.",
        answer="Use navy; the attached image explains the color, not the base.",
        question="What color?",
        checkpoint=checkpoint,
        persona_key="alpha",
        persona_hash="persona-current",
    )


def _transport(native, message):
    reads = []

    async def get(channel_id, message_id):
        reads.append((channel_id, message_id))
        return message

    native.account.connected = SimpleNamespace(is_set=lambda: True)
    native.account.protocol = SimpleNamespace(message_get=get)
    return reads


@pytest.mark.asyncio
async def test_base_and_ordered_refs_survive_cache_loss_without_using_the_answer_image(resources):
    message = await _record(resources, RED, BLUE, GREEN)
    async with generation(resources, raw="Edit this image with the other two as references") as (native, inputs):
        with media_intent_scope(MediaIntent(True, True)) as requirements:
            originals = [
                await inputs.resolve(
                    native,
                    inputs.register_bytes(
                        native, source="direct", key=index, data=data, index=index,
                        source_message_id="input", source_index=index,
                    ),
                    purpose="edit" if index == 1 else "reference",
                )
                for index, data in enumerate((RED, BLUE, GREEN), 1)
            ]
            requirements.bind_source(originals[0].image_ref, originals[0].digest)
            requirements.bind_references([(image.image_ref, image.digest) for image in originals[1:]])
            checkpoint = build_checkpoint([], [], media=await capture_question_media(native))
        assert all(image.resource_ref for image in originals)
    # The base uses the work cache; both reference positions require a real exact record lookup.
    for image in originals[1:]:
        blobs.blob_path(image.digest, root=resources.root).unlink()

    resume = _resume(checkpoint)
    async with generation(resources, turn=2) as (native, inputs):
        reads = _transport(native, message)
        answer = inputs.register_bytes(native, source="direct", key="answer", data=pixel(5, 6, 7), index=1)
        access = current_agent_access()
        assert access is not None
        with (
            agent_access_scope(replace(access, task_ref=resume.task_ref)),
            media_intent_scope(MediaIntent(True, True)) as requirements,
        ):
            facts = await restore_question_media(native, resume, session_factory=resources.factory)
            assert [item["role"] for item in facts] == ["source", "reference", "reference"]
            refs = [item["image_ref"] for item in facts]
            assert answer not in refs
            assert all(image.image_ref not in refs for image in originals)
            assert requirements.required_source == (refs[0], originals[0].digest)
            assert requirements.required_references == ((refs[1], originals[1].digest), (refs[2], originals[2].digest))
            assert [
                (await inputs.resolve(native, ref, purpose="reference")).data for ref in refs
            ] == [RED, BLUE, GREEN]
        assert reads and set(reads) == {("room", "input")}


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["deleted", "changed", "wrong-body", "wrong-actor", "wrong-account"])
async def test_exact_source_never_falls_back_to_unrelated_answer(resources, invalid):
    message = await _record(resources, RED)
    async with generation(resources, raw="Edit the quoted image") as (native, inputs):
        native.quote = SimpleNamespace(id="input")
        inputs.register_bytes(native, source="direct", key="unrelated", data=GREEN, index=1)
        with media_intent_scope(MediaIntent(True, True)):
            checkpoint = build_checkpoint([], [], media=await capture_question_media(native))
    resume = _resume(checkpoint)
    if invalid in {"deleted", "changed"}:
        async with resources.factory() as db, db.begin():
            field = {"deleted": True} if invalid == "deleted" else {"version": 2}
            await db.execute(update(JournalMessageVersion).where(JournalMessageVersion.message_id == 1).values(**field))
    elif invalid == "wrong-body":
        # Native responses have fresh parsed elements, not a cached parse of RED.
        message = MessageObject(id=message.id, channel=message.channel, content=f'<img src="{inline(BLUE)}"/>')
    params = {"actor": "other"} if invalid == "wrong-actor" else {}
    if invalid == "wrong-account":
        params["account"] = "other-bot"
    async with generation(resources, turn=2, **params) as (native, inputs):
        reads = _transport(native, message)
        inputs.register_bytes(native, source="direct", key="answer", data=GREEN, index=1)
        access = current_agent_access()
        assert access is not None
        with (
            agent_access_scope(replace(access, task_ref=resume.task_ref)),
            media_intent_scope(MediaIntent(True, True)) as requirements,
        ):
            facts = await restore_question_media(native, resume, session_factory=resources.factory)
            assert all("image_ref" not in item for item in facts)
            if invalid == "wrong-actor":
                assert not facts and requirements.required_source is None
            else:
                assert [item["available"] for item in facts if item["role"] == "source"] == [False]
                assert requirements.required_source is not None
                assert requirements.required_source[0].startswith("unavailable:")
        assert reads == ([("room", "input")] if invalid == "wrong-body" else [])


@pytest.mark.asyncio
async def test_unresolved_base_selection_uses_original_candidates_only(resources):
    message = await _record(resources, RED, BLUE)
    async with generation(resources, raw="Edit this image") as (native, inputs):
        for index, data in enumerate((RED, BLUE), 1):
            inputs.register_bytes(
                native, source="direct", key=index, data=data, index=index,
                source_message_id="input", source_index=index,
            )
        with media_intent_scope(MediaIntent(True, True)):
            checkpoint = build_checkpoint([], [], media=await capture_question_media(native))

    resume = _resume(checkpoint)
    async with generation(resources, turn=2) as (native, inputs):
        _transport(native, message)
        native.quote = SimpleNamespace(id="question-receipt")
        unrelated = inputs.register_bytes(native, source="direct", key="answer", data=GREEN, index=1)
        access = current_agent_access()
        assert access is not None
        with (
            agent_access_scope(replace(access, task_ref=resume.task_ref)),
            media_intent_scope(MediaIntent(True, True)) as requirements,
        ):
            restored = await restore_question_media(native, resume, session_factory=resources.factory)
            assert [item["input_index"] for item in restored] == [1, 2]
            with pytest.raises(ImageInputError):
                await inputs.bind_media_requirements(native, edit_ref=unrelated)
            selected = str(restored[1]["image_ref"])
            await inputs.bind_media_requirements(native, edit_ref=selected)
            exact = await inputs.resolve(native, selected, purpose="edit")
            assert requirements.required_source == (selected, exact.digest)
            assert exact.data == BLUE


@pytest.mark.asyncio
async def test_prior_answer_withdrawal_revokes_only_its_own_followup(questions_db, native_transport):
    task, first = await open_question(questions_db)
    assert await store.accept_answer(
        first.question_ref, user_id="alice", platform_user_id="platform-alice", message_id="first-answer",
        answer="navy", session_factory=questions_db.factory,
    )
    async with questions_db.factory() as db, db.begin():
        continued = AgentTurn(
            session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice",
            trigger_message_id="first-answer",
        )
        independent = AgentTurn(session_id=questions_db.session.id, sequence=3, user_id="alice", user_name="Alice")
        db.add_all([continued, independent])
        await db.flush()
    with pytest.raises(ValueError, match="no longer authorized"):
        await store.bind_resume(
            first.question_ref, turn_id=independent.id, scope_id=questions_db.scope.id,
            session_id=questions_db.session.id, user_id="alice", platform_user_id="platform-alice",
            message_id="first-answer", source_revision="", session_factory=questions_db.factory,
        )
    await store.bind_resume(
        first.question_ref, turn_id=continued.id, scope_id=questions_db.scope.id, session_id=questions_db.session.id,
        user_id="alice", platform_user_id="platform-alice", message_id="first-answer", source_revision="",
        session_factory=questions_db.factory,
    )
    _, followup = await open_question(
        questions_db, access=replace(questions_db.access, turn_id=continued.id, task_ref=task.task_ref),
    )
    _, unrelated = await open_question(questions_db, access=replace(questions_db.access, turn_id=independent.id))
    await store.finish_resume(first.question_ref, "waiting_input", session_factory=questions_db.factory)
    native = native_transport.session(message="first-answer")
    event = SimpleNamespace(account=native.account, channel=native.channel, message=native.event.message)
    await runtime.invalidate_question_input(event, deleted=True, session_factory=questions_db.factory)
    assert not await store.accept_answer(
        followup.question_ref, user_id="alice", platform_user_id="platform-alice", message_id="followup-answer",
        answer="round", session_factory=questions_db.factory,
    )
    assert await store.accept_answer(
        unrelated.question_ref, user_id="alice", platform_user_id="platform-alice", message_id="independent-answer",
        answer="round", session_factory=questions_db.factory,
    )
