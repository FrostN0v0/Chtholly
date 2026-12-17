"""Real speaker attribution across a turn's conversation and request views."""

from datetime import UTC, timedelta
import json

import pytest

from test_session_activity import AT, _event, _scope, _session, _turn, activity_db

from plugins.llm_chat.conversation_journal.projection import MessageProjection
from plugins.llm_chat.conversation_journal.store import observe_message


async def _receipt(db, turn, sequence, native_id, *, contribution=True):
    return await _event(db, turn, "steer_received", {
        "steer_sequence": sequence, "group_contribution": contribution, "source_message_id": native_id,
        "content": "receipt is not the speaker's applied content",
    }, status="received")


async def _contribution(db, turn, sequence, *, speaker="Bob", text="Try the wider frame.", visible=False):
    row = await _event(db, turn, "group_contribution", {
        "steer_sequence": sequence, "speaker": speaker, "speaker_id": "member-identity-not-for-display",
        "content": text, "source_time": {"event_at": AT.replace(tzinfo=UTC).isoformat()},
        "reply_to_ref": "host-opaque-quote-not-for-display",
    }, status="applied", visible=visible)
    row.role = "user"
    return row


@pytest.mark.asyncio
async def test_conversation_keeps_applied_input_at_its_actual_speaker_and_receive_position(activity_db):
    factory, service = activity_db
    literal = '{"speaker":"Not Bob","content":"Typed JSON is the message"}'
    async with factory() as db:
        session = await _session(db, await _scope(db))
        turn = await _turn(db, session, user="Alice")
        root = await _event(db, turn, "user_input", {"speaker": "Alice", "content": "Draw the scene."})
        bob_received = await _receipt(db, turn, 2, "original-bob-id")
        first = await _event(db, turn, "model_request", {"model": "example", "request_id": "first"})
        await _receipt(db, turn, 3, "pending-user-id")
        bob_applied = await _contribution(db, turn, 2, text=literal)
        alice_received = await _receipt(db, turn, 4, "original-alice-id", contribution=False)
        alice_applied = await _event(db, turn, "user_input", {
            "speaker": "Alice", "steer_sequence": 4, "input_format": "structured_user_turn",
            "raw_user_text": "Use the same colors.",
            "content": json.dumps({
                "speaker": "Alice", "content": "Use the same colors. Model-only image notes.",
                "reply_to": {"speaker": "Casey", "content": "The sample palette.", "native_id": "opaque-casey-id"},
            }),
        }, status="applied", visible=True)
        await _contribution(db, turn, 4, speaker="Wrong match", text="Owner's receipt is not a collaborator's.")
        await _receipt(db, turn, 5, "unapplied-visibility")
        await _contribution(db, turn, 5, speaker="Visible event", visible=True)
        second = await _event(db, turn, "model_request", {"model": "example", "request_id": "second"})
        await db.commit()

    page = await service.list_activity(session.session_ref, view="conversation")
    row = next(item for item in page["items"] if item["kind"] == "turn")
    assert [(entry["event_ref"], entry["speaker"]["name"], entry.get("input_kind")) for entry in row["reading"]] == [
        (root.event_ref, "Alice", None), (bob_applied.event_ref, "Bob", "contribution"),
        (alice_applied.event_ref, "Alice", "supplement"),
    ]
    _, bob, alice = row["reading"]
    assert bob["sequence"] == bob_received.sequence < first.sequence < bob_applied.sequence
    assert alice["sequence"] == alice_received.sequence
    assert bob["created_at"] == AT.replace(tzinfo=UTC).isoformat()
    assert bob["content"] == literal and bob["reply_to"] is None
    assert alice["content"] == "Use the same colors."
    assert alice["reply_to"]["speaker"] == "Casey"
    assert alice["reply_to"]["content"] == "The sample palette."
    assert [step["number"] for step in row["call_steps"]] == [1, 2]

    first_detail = (await service.turn_bundle(turn.turn_ref, view="call", event_ref=first.event_ref))["item"]["call"]
    second_detail = (await service.turn_bundle(turn.turn_ref, view="call", event_ref=second.event_ref))["item"]["call"]
    assert [item.get("name") for item in first_detail["input_display"]["items"]] == ["Alice"]
    assert [(item.get("name"), item.get("contribution")) for item in second_detail["input_display"]["items"]] == [
        ("Alice", None), ("Bob", True), ("Alice", None),
    ]
    assert second_detail["input_display"]["items"][1]["content"] == literal

    detail = await service.turn_bundle(turn.turn_ref, view="reading")
    assert [event["event_ref"] for event in detail["events"] if event["event_type"] == "group_contribution"] == [
        bob_applied.event_ref,
    ]
    presentation = json.dumps([page, detail, first_detail, second_detail])
    assert not any(raw in presentation for raw in (
        "receipt is not the speaker", "original-bob-id", "member-identity-not-for-display", "host-opaque-quote-not-for-display",
        "opaque-casey-id",
    ))


@pytest.mark.asyncio
async def test_native_contribution_copy_is_scoped_and_never_revived_after_edit(activity_db):
    factory, service = activity_db
    recorded = "Bob's original version."
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        await _receipt(db, turn, 2, "shared-native-id")
        contribution = await _contribution(db, turn, 2, text=recorded)
        request = await _event(db, turn, "model_request", {"request_id": "after-contribution"})
        other_account = await _scope(db, account="another-bot")
        await _session(db, other_account)
        await observe_message(db, scope=other_account, native_message_id="shared-native-id", direction="incoming",
            speaker_id="other", speaker_name="Other speaker", observed_at=AT,
            projection=MessageProjection("Unrelated", 0, "", False, "unrelated-fingerprint"))
        await db.commit()

    async def conversation():
        return (await service.list_activity(session.session_ref, view="conversation"))["items"]

    items = await conversation()
    assert next(item for item in items if item["kind"] == "turn")["reading"][0]["event_ref"] == contribution.event_ref
    async with factory() as db:
        await observe_message(db, scope=scope, native_message_id="shared-native-id", direction="incoming",
            speaker_id="bob", speaker_name="Bob", observed_at=AT,
            projection=MessageProjection(recorded, 0, "", False, "native-initial"))
        await db.commit()

    items = await conversation()
    assert next(item for item in items if item["kind"] == "turn")["reading"] == []
    assert [item["message"]["content"] for item in items if item["kind"] == "message"] == [recorded]
    detail = await service.turn_bundle(turn.turn_ref, view="reading")
    saved = next(event for event in detail["events"] if event["event_ref"] == contribution.event_ref)
    assert saved["steering"]["in_timeline"] is True

    async with factory() as db:
        await observe_message(db, scope=scope, native_message_id="shared-native-id", direction="incoming",
            speaker_id="bob", speaker_name="Bob", observed_at=AT + timedelta(seconds=1), mutation="update",
            projection=MessageProjection("Bob edited this.", 0, "", False, "native-edited"))
        await db.commit()
    assert recorded not in json.dumps(await conversation())
    assert recorded not in json.dumps(await service.turn_bundle(turn.turn_ref, view="reading"))
    assert recorded not in json.dumps(await service.turn_bundle(turn.turn_ref, view="call", event_ref=request.event_ref))


@pytest.mark.asyncio
async def test_member_style_is_captured_for_explicit_turn_detail_only(activity_db):
    factory, service = activity_db
    async with factory() as db:
        session = await _session(db, await _scope(db))
        turn = await _turn(db, session, user="Alice")
        persona = await _event(db, turn, "persona_state", {
            "relationship_style": {"familiarity": "familiar", "trust": "slightly more cautious"},
            "provider_only": "discard this internal context",
        })
        legacy = await _turn(db, session, user="Bob")
        await _event(db, legacy, "persona_state", {"relationship": {"affection": 9}})
        await db.commit()

    detail = await service.turn_bundle(turn.turn_ref, view="reading")
    assert detail["inspection"]["turn"]["user_name"] == "Alice"
    assert detail["inspection"]["relationship_style"] == [
        {"label": "熟悉度", "value": "熟悉"}, {"label": "信任", "value": "略显谨慎"},
    ]
    assert persona.event_ref not in json.dumps(detail["events"])
    assert "discard this internal context" not in json.dumps(detail)
    assert "relationship_style" not in json.dumps(await service.list_activity(session.session_ref, view="conversation"))
    history = await service.turn_bundle(legacy.turn_ref, view="reading")
    assert history["inspection"]["relationship_style"] == []
