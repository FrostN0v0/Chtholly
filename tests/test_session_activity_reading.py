"""The ordinary reader selects keys before reading conversation bodies."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import event as sqlalchemy_event, select

from test_session_activity import AT, PREFIX, _event, _scope, _session, _turn, activity_db

from plugins.llm_chat.activity_changes import ActivityChangeState, record_activity_change, record_turn_change
from plugins.llm_chat.agent_admin import AgentAdminError
from plugins.llm_chat.agent_webui_api import create_agent_sessions_router
from plugins.llm_chat.conversation_journal import store as journal_store
from plugins.llm_chat.conversation_journal.models import JournalMessageVersion, JournalReceiptBinding, JournalTurnSource
from plugins.llm_chat.conversation_journal.projection import MessageProjection
from plugins.llm_chat.questions.models import PendingQuestion


async def _message(db, scope, session, native, body, *, at=AT, direction="incoming", images=0):
    message = await journal_store.observe_message(
        db, scope=scope, native_message_id=native, direction=direction,
        speaker_id="native-id", speaker_name="Speaker", observed_at=at, created_at=at,
        projection=MessageProjection(body, images, "", False, native),
    )
    message.receive_session_id = session.id if session else None
    return message


async def _link(db, session, turn, message, event, relation="input"):
    version = await db.scalar(select(JournalMessageVersion).where(JournalMessageVersion.message_id == message.id))
    db.add(JournalTurnSource(
        turn_id=turn.id, session_id=session.id, message_id=message.id, version_id=version.id,
        event_id=event.id, relation=relation,
    ))
    return version


@pytest.mark.asyncio
async def test_conversation_route_selects_before_decode_and_keeps_explicit_audit(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        other = await _session(db, scope)
        history = await _turn(db, source, at=AT - timedelta(days=2))
        await _event(db, history, "user_input", {"content": "older body" * 5000})
        unrelated = await _turn(db, other, at=AT + timedelta(days=1))
        await _event(db, unrelated, "user_input", {"content": "UNRELATED"})
        content = "new message " * 200
        message = await _message(db, scope, source, "newest", content, images=1)
        await db.commit()

    async def auth(request: Request):
        if request.headers.get("x-admin") != "yes":
            raise HTTPException(status_code=401)

    app = FastAPI()
    app.include_router(create_agent_sessions_router(
        service, asset_dir=Path("plugins/llm_chat/webui_sessions"), auth_dependency=auth,
    ))
    reads = []

    def capture(_conn, _cursor, statement, _params, _context, _executemany):
        reads.append(statement.lower())

    path = f"{PREFIX}/sessions/{source.session_ref}/turns"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.get(path, params={"view": "conversation"})
        assert denied.status_code == 401
        client.headers["x-admin"] = "yes"
        engine = factory.kw["bind"]
        sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            response = await client.get(path, params={"view": "conversation", "limit": 1})
        finally:
            sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", capture)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        page = response.json()
        assert page["next_cursor"]
        item, = page["items"]
        assert item["key"] == f"message:{message.message_ref}"
        assert item["message"]["content_truncated"] is True
        assert item["message"]["content_available"] is True
        assert item["message"]["content"] == content[:800]
        assert "detail_available" not in item["message"]
        assert "decisions" not in item["message"]
        assert item["message"]["images"] == [{"index": 0, "loadable": True}]
        statements = "\n".join(reads)
        assert "chat_agent_events.payload_json" not in statements
        assert "chat_agent_turns.final_text" not in statements
        assert "chat_context_sessions.handoff_json" not in statements
        assert "chat_journal_admission" not in statements
        assert "chat_companion_reviews" not in statements
        assert "chat_reminder_tasks" not in statements
        assert "count(" not in statements
        message_path = f"{PREFIX}/sessions/{source.session_ref}/messages/{message.message_ref}"
        reading_detail = await client.get(message_path, params={"view": "conversation"})
        assert reading_detail.status_code == 200
        current = reading_detail.json()["item"]["message"]
        assert current["content"] == content and current["content_truncated"] is False
        assert current["source_revision"] == item["message"]["source_revision"]
        assert "versions" not in current
        audit_detail = await client.get(message_path)
        assert audit_detail.status_code == 200
        assert "decisions" not in audit_detail.json()["item"]["message"]
        assert audit_detail.json()["item"]["message"]["versions"][0]["content"] == content
        full = await client.get(path, params={"view": "activity"})
        assert full.status_code == 200
        assert any("input_preview" in row.get("turn", {}) for row in full.json()["items"])
        wrong = await client.get(path, params={"view": "activity", "cursor": page["next_cursor"]})
        assert wrong.status_code == 400 and wrong.json()["code"] == "invalid_cursor"


@pytest.mark.asyncio
async def test_conversation_supplements_only_uncovered_turn_content_and_labels_receipts(activity_db):
    factory, service = activity_db
    attach = "input_" + "a" * 32
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        other = await _session(db, scope)
        turn = await _turn(db, source)
        turn.final_text = "Private redundant final_text"
        recorded = await _message(db, scope, other, "linked", "Recorded in a previous session")
        hidden = await _message(db, scope, other, "not-linked", "Other session's message")
        incoming = await _event(db, turn, "user_input", {"content": "Redundant audit input"}, visible=True)
        await _link(db, source, turn, recorded, incoming)
        supplement = await _event(db, turn, "user_input", {
            "content": json.dumps({"speaker": "Participant", "content": "Supplement"}),
            "input_format": "structured_user_turn",
            "attachments": [{"attachment_ref": attach, "mime": "image/png", "source": "direct", "index": 1}],
        }, visible=True)
        await _event(db, turn, "model_request", {"content": "PRIVATE PROVIDER PROMPT" * 2000})
        await _event(db, turn, "assistant_output", {"content": "Private candidate"})
        failed = await _event(db, turn, "message_delivery", {"content": "Failed body"}, status="failed")
        failed.effect = "unknown"
        delivered = await _event(db, turn, "message_delivery", {"content": "Confirmed partial prefix"}, status="confirmed")
        delivered.effect = "confirmed"
        outgoing = await _message(db, scope, source, "out", "Visible echo", direction="outgoing")
        archived = await _event(db, turn, "message_delivery", {
            "native_message_ids": [outgoing.native_message_id], "content": "Redundant audit delivery",
        }, status="confirmed")
        archived.effect = "confirmed"
        version = await _link(db, source, turn, outgoing, archived, relation="delivery")
        db.add(JournalReceiptBinding(
            event_id=archived.id, scope_id=scope.id, turn_id=turn.id, session_id=source.id,
            native_message_id=outgoing.native_message_id, fingerprint=version.fingerprint,
        ))
        await db.commit()
    page = await service.list_activity(source.session_ref, view="conversation")
    assert {row["key"] for row in page["items"]} == {
        f"turn:{turn.turn_ref}", f"message:{recorded.message_ref}", f"message:{outgoing.message_ref}",
    }
    assert hidden.message_ref not in json.dumps(page)
    summary = next(row for row in page["items"] if row["kind"] == "turn")
    user, bot = summary["reading"]
    assert (user["event_ref"], user["speaker"]["name"], user["content"]) == (
        supplement.event_ref, "Participant", "Supplement",
    )
    assert user["images"] == [{
        "index": 1, "alt": "Image", "url": f"{PREFIX}/events/{supplement.event_ref}/attachments/{attach}",
    }]
    assert (bot["event_ref"], bot["delivery"], bot["content"]) == (
        delivered.event_ref, "confirmed", "Confirmed partial prefix",
    )
    assert "private" not in json.dumps(page).lower()

    async with factory() as db:
        await journal_store.observe_message(
            db, scope=scope, native_message_id=recorded.native_message_id, direction="incoming",
            speaker_id="native-id", speaker_name="Speaker", observed_at=AT + timedelta(seconds=1),
            mutation="update", projection=MessageProjection("Edited body", 0, "", False, "edit"),
        )
        await db.commit()
    delta = await service.list_activity(source.session_ref, view="conversation", after=page["change_cursor"])
    changed = next(item for item in delta["items"] if item["kind"] == "message")
    assert changed["key"] == f"message:{recorded.message_ref}"
    assert changed["message"]["source_revision"] == 2 and changed["message"]["edited"] is True
    assert changed["message"]["content"] == "Edited body"
    assert "Redundant audit input" not in json.dumps(delta)


@pytest.mark.asyncio
async def test_conversation_legacy_keysets_and_deltas_preserve_visibility(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        other = await _session(db, scope)
        turns = [await _turn(db, source, at=AT) for _ in range(4)]
        turns[0].final_text = "Historical answer"
        await _event(db, turns[0], "user_input", {"content": "Historical question"})
        await db.commit()
    first = await service.list_activity(source.session_ref, view="conversation", limit=1)
    async with factory() as db:
        backdated = await _turn(db, source, at=AT - timedelta(days=3))
        await record_turn_change(db, backdated.id)
        question = PendingQuestion(
            task_ref="question-task", scope_id=scope.id, session_id=source.id, source_turn_id=turns[0].id,
            user_id="alice", platform_user_id="participant", text="Persisted question", expires_at=AT + timedelta(days=1),
        )
        db.add(question)
        await db.flush()
        await record_activity_change(db, scope_id=scope.id, session_id=source.id, kind="question", ref=question.question_ref)
        await record_activity_change(db, scope_id=scope.id, session_id=other.id, kind="turn", ref="another-turn", deleted=True)
        await db.commit()
    seen = list(first["items"])
    cursor = first["next_cursor"]
    with pytest.raises(AgentAdminError, match="Invalid conversation cursor"):
        await service.list_activity(other.session_ref, view="conversation", cursor=cursor)
    while cursor:
        older = await service.list_activity(source.session_ref, view="conversation", limit=1, cursor=cursor)
        assert older["change_cursor"] == first["change_cursor"]
        seen.extend(older["items"])
        cursor = older["next_cursor"]
        assert len(seen) <= len(turns)
    assert [row["key"] for row in seen] == sorted((f"turn:{turn.turn_ref}" for turn in turns), reverse=True)
    legacy = next(row for row in seen if row["turn"]["turn_ref"] == turns[0].turn_ref)
    assert [(msg["content"], msg["delivery"]) for msg in legacy["reading"]] == [
        ("Historical question", None), ("Historical answer", "legacy_unverified"),
    ]
    delta = await service.list_activity(source.session_ref, view="conversation", after=first["change_cursor"])
    assert {row["key"] for row in delta["items"]} == {f"turn:{backdated.turn_ref}", f"question:{question.question_ref}"}
    assert not delta["removed_keys"] and not delta["reset_required"]
    assert not (await service.list_activity(source.session_ref, view="conversation", after=delta["change_cursor"]))["items"]
    async with factory() as db:
        state = await db.get(ActivityChangeState, 1)
        state.epoch = "replaced"
        await db.commit()
    expired = await service.list_activity(source.session_ref, view="conversation", after=delta["change_cursor"])
    assert expired["reset_required"] and not expired["items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", [None, "old", "crossed", "competing", "duplicate", "stale", "redacted", "no_save", "edited"])
async def test_reader_journal_image_origin_requires_one_exact_current_receipt(activity_db, defect):
    factory, service = activity_db
    generated = {"kind": "generated", "prompt": "A lighthouse on a snowy cliff"}
    web = {"kind": "web", "site": "cdn.example.org"}
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        other_turn = await _turn(db, source, at=AT + timedelta(seconds=1))
        message = await _message(db, scope, source, "native-echo", "[Image][Image]", direction="outgoing", images=2)
        origins = [
            {"native_message_id": "native-echo", "fingerprint": "native-echo", "index": 0, "origin": web},
            {"native_message_id": "native-echo", "fingerprint": "native-echo", "index": 1, "origin": generated},
        ]
        if defect == "duplicate":
            origins.append({**origins[0], "origin": generated})
        if defect == "stale":
            origins[1]["fingerprint"] = "previous-receipt"
        payload = {
            "native_message_ids": ["native-echo"], "capture_status": "redacted" if defect == "redacted" else "complete",
            "message": {"content": "Delivery card", "image_indexes": [1, 2]},
        }
        if defect != "old":
            payload["receipt_image_origins"] = origins
        delivery = await _event(db, turn, "message_delivery", payload, status="confirmed")
        delivery.effect = "confirmed"
        # Plausible but unrelated neighboring tool result; never a source of image provenance.
        await _event(db, other_turn, "tool_result", {"result": {"origin": generated}})
        version = await _link(db, source, other_turn if defect == "crossed" else turn, message, delivery, "delivery")
        if defect == "no_save":
            version.no_save = True
        db.add(JournalReceiptBinding(
            event_id=delivery.id, scope_id=scope.id, turn_id=turn.id, session_id=source.id,
            native_message_id=message.native_message_id, fingerprint=version.fingerprint,
        ))
        if defect == "competing":
            competing = await _event(db, other_turn, "message_delivery", payload, status="confirmed")
            competing.effect = "confirmed"
            await _link(db, source, other_turn, message, competing, "delivery")
            db.add(JournalReceiptBinding(
                event_id=competing.id, scope_id=scope.id, turn_id=other_turn.id, session_id=source.id,
                native_message_id=message.native_message_id, fingerprint=version.fingerprint,
            ))
        if defect == "edited":
            await journal_store.observe_message(
                db, scope=scope, native_message_id=message.native_message_id, direction="outgoing",
                speaker_id="native-id", speaker_name="Speaker", observed_at=AT + timedelta(seconds=2),
                mutation="update", projection=MessageProjection("[Image][Image]", 2, "", False, "native-echo"),
            )
        await db.commit()

    page = await service.list_activity(source.session_ref, view="conversation")
    row = next(item for item in page["items"] if item["key"] == f"message:{message.message_ref}")
    detail = await service.message_detail(source.session_ref, message.message_ref, view="conversation")
    expected = [{"index": index, "loadable": defect != "no_save"} for index in range(2)]
    if defect is None:
        expected[0]["origin"], expected[1]["origin"] = web, generated
        card = next(item for item in page["items"] if item["key"] == f"turn:{turn.turn_ref}")
        assert card["reading"] == []  # Reader only sees the journal image, not the audit delivery card.
    assert row["message"]["images"] == detail["message"]["images"] == expected
    assert "receipt_image_origins" not in json.dumps(page)


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_status", ["complete", "redacted", None])
async def test_reader_attachment_origin_uses_only_confirmed_top_level_evidence(activity_db, capture_status):
    factory, service = activity_db
    origin = {"kind": "edited", "prompt": "Add a swan to the lake"}
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        delivery = await _event(db, turn, "message_delivery", {
            "capture_status": capture_status,
            "message": {"content": "[Image][Image]", "image_indexes": [1, 2]},
            "attachments": [{
                "attachment_ref": "output_" + "a" * 32, "mime": "image/png", "source": "confirmed_inline",
                "index": 1, "origin": {**origin, "provider_context": "never expose"},
            }],
            "evidence": {"attachments": [{
                "attachment_ref": "output_" + "b" * 32, "mime": "image/png", "source": "confirmed_inline",
                "index": 2, "origin": {"kind": "web", "site": "not-proven.example.org"},
            }]},
        }, status="confirmed")
        delivery.effect = "confirmed"
        await db.commit()

    page = await service.list_activity(source.session_ref, view="conversation")
    row, = page["items"]
    first, second = row["reading"][0]["images"]
    assert first.get("origin") == (origin if capture_status == "complete" else None)
    assert "origin" not in second
    assert "provider_context" not in json.dumps(page)
