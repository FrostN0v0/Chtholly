"""Ordinary reading reveals only bounded, retained, same-event context."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import event as sqlalchemy_event

from test_session_activity import AT, PREFIX, _event, _scope, _session, _turn, activity_db
from test_session_activity_reading import _link, _message


def _attachment(char, source, index, *, kind="input"):
    return {"attachment_ref": f"{kind}_{char * 32}", "mime": "image/png", "source": source, "index": index}


def _image(event, attachment):
    ref = attachment["attachment_ref"]
    return {"url": f"{PREFIX}/events/{event.event_ref}/attachments/{ref}", "alt": "Image", "index": attachment["index"]}


async def _input(db, turn, body, attachments=()):
    return await _event(db, turn, "user_input", {
        "input_format": "structured_user_turn", "content": json.dumps(body), "attachments": list(attachments),
    }, visible=True)


async def _receipt(db, turn, body, attachments=(), *, visible=False, status="confirmed"):
    event = await _event(db, turn, "message_delivery", {
        "message": body, "attachments": list(attachments), "capture_status": "complete",
    }, status=status, visible=visible)
    event.effect = "confirmed"
    return event


def _reading(page, turn):
    return next(row for row in page["items"] if row["key"] == f"turn:{turn.turn_ref}")["reading"]


@pytest.mark.asyncio
async def test_ordinary_reading_retains_attributed_quotes_and_forward_order(activity_db):
    factory, service = activity_db
    direct_first = _attachment("a", "direct", 1)
    direct_second = _attachment("b", "direct", 2)
    quote = _attachment("c", "quoted", 1)
    forward_first = _attachment("d", "forward", 1)
    forward_second = _attachment("e", "forward", 2)
    wrong_source = _attachment("f", "quoted", 9)
    unmatched = _attachment("0", "forward", 7)
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        incoming = await _input(db, turn, {
            "speaker": "Alice", "content": "Start [图片 1] then [图片 2]",
            "input_images": [{"source": "direct", "index": 1}, {"source": "quoted", "index": 1},
                             {"source": "direct", "index": 2}],
            "reply_to": {"speaker": "Bot", "speaker_role": "assistant", "speaker_id": "PRIVATE_AUTHOR",
                         "content": "Reply [Image]", "images": [{"source": "quoted", "index": 1}]},
            "forwarded_messages": [
                {"speaker": "Bob", "speaker_role": "participant", "content": "First [Image] [Image]",
                 "node_ref": "PRIVATE_NODE", "source": "direct",
                 "images": [{"source": "forward", "index": 1, "url": "https://external.invalid/forged"},
                            {"source": "forward", "index": 2}]},
                {"speaker": "Carol", "content": "Second", "source": "quoted"},
                {"speaker": "Dana", "content": "Third", "images": [{"source": "forward", "index": 9}]},
            ],
            "runtime_prompt": "PRIVATE_RUNTIME",
        }, [direct_first, quote, forward_second, forward_first, wrong_source, unmatched, direct_second])
        await _event(db, turn, "model_request", {
            "forwarded_messages": [{"content": "PRIVATE_PROVIDER_CONTEXT"}],
        })
        await db.commit()
    message, = _reading(await service.list_activity(source.session_ref, view="conversation"), turn)
    assert (message["event_ref"], message["speaker"], message["content"]) == (
        incoming.event_ref, {"name": "Alice", "role": "user"}, "Start [图片 1] then [图片 2]",
    )
    assert message["images"] == [_image(incoming, direct_first), _image(incoming, direct_second)]
    assert message["reply_to"] == {
        "speaker": "Bot", "role": "assistant", "content": "Reply [Image]", "images": [_image(incoming, quote)],
        "reply_to": None, "forwarded_messages": [], "truncated": False,
    }
    first, second, third = message["forwarded_messages"]
    assert [(child["speaker"], child["content"]) for child in (first, second, third)] == [
        ("Bob", "First [Image] [Image]"), ("Carol", "Second"), ("Dana", "Third"),
    ]
    assert first["images"] == [_image(incoming, forward_first), _image(incoming, forward_second)]
    assert not second["images"] and not third["images"]
    assert third["truncated"] is True and message["content_truncated"] is True
    serialized = json.dumps(message)
    for excluded in ("PRIVATE_", "external.invalid", wrong_source["attachment_ref"], unmatched["attachment_ref"]):
        assert excluded not in serialized


@pytest.mark.asyncio
async def test_delivery_context_never_resolves_covered_or_reference_only_inputs(activity_db):
    factory, service = activity_db
    output = _attachment("a", "confirmed_inline", 1, kind="output")
    forwarded = _attachment("b", "confirmed_public_url", 2, kind="output")
    unowned = _attachment("c", "confirmed_inline", 3, kind="output")
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        hidden_source = await _message(db, scope, None, "hidden-source", "")
        hidden = await _input(db, turn, {"content": "PRIVATE_RESTRICTED", "forwarded_messages": [{"content": "PRIVATE_FORWARD"}]})
        version = await _link(db, source, turn, hidden_source, hidden)
        version.no_save = True
        version.content_available = False
        receipt = await _receipt(db, turn, {
            "speaker": "Bot", "content": "Sent [图片 1]", "image_indexes": [1],
            "reply_to": {"reply_to_sequence": hidden.sequence, "content": "PRIVATE_COPIED_REPLY"},
            "forwarded_messages": [{"speaker": "Alice", "role": "participant", "content": "Retained",
                                    "reply_to": {"content": "Independently retained quote", "speaker": "Carol"},
                                    "forwarded_messages": [{"content": "Inside [图片 2]", "image_indexes": [2]}]}],
        }, [unowned, forwarded, output])
        await _receipt(db, turn, {"content": "PRIVATE_FAILED", "forwarded_messages": [{"content": "PRIVATE_NODE"}]}, status="failed")
        await _receipt(db, turn, {"content": "PRIVATE_VISIBLE_TO_MODEL"}, visible=True)
        await db.commit()
    page = await service.list_activity(source.session_ref, view="conversation")
    message, = _reading(page, turn)
    assert message["event_ref"] == receipt.event_ref and message["delivery"] == "confirmed"
    assert message["reply_to"] is None and message["content_truncated"] is True
    assert message["images"] == [_image(receipt, output)]
    child, = message["forwarded_messages"]
    inside, = child["forwarded_messages"]
    assert child["content"] == "Retained" and not child["images"]
    assert child["reply_to"]["content"] == "Independently retained quote"
    assert inside["images"] == [_image(receipt, forwarded)]
    assert "PRIVATE_" not in json.dumps(page) and "reply_to_sequence" not in json.dumps(page)
    assert unowned["attachment_ref"] not in json.dumps(page)


@pytest.mark.asyncio
async def test_forward_only_reading_rejects_ambiguous_pixels_and_fake_children(activity_db):
    factory, service = activity_db
    image = _attachment("a", "forward", 1)
    redacted = _attachment("b", "quoted", 2)
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        await _input(db, turn, {"content": "", "forwarded_messages": [
            {"speaker": "One", "content": "First [Image]", "images": [{"source": "forward", "index": 1}]},
            {"speaker": "Two", "content": "Second [Image]", "images": [{"source": "forward", "index": 1}]},
        ]}, [image])
        await _input(db, turn, {"content": "Only the parent", "reply_to": {"no_save": True, "content": "Do not expose"},
                                "forwarded_messages": [{"speaker": "Merged forward", "content": "[Forwarded content unavailable]"},
                                                       {"speaker": "Empty", "content": "", "images": [{"index": 4, "url": "https://untrusted.invalid"}]},
                                                       "bad-node", {}]}, [redacted])
        await db.commit()
    forward, unavailable = _reading(await service.list_activity(source.session_ref, view="conversation"), turn)
    assert not forward["content"] and forward["content_available"] is True and forward["content_truncated"] is True
    assert not forward["images"] and not forward["reply_to"]
    assert [node["speaker"] for node in forward["forwarded_messages"]] == ["One", "Two"]
    assert all(node["truncated"] and not node["images"] for node in forward["forwarded_messages"])
    assert not unavailable["images"] and unavailable["reply_to"] is None and unavailable["forwarded_messages"] == []
    assert unavailable["content_truncated"] is True


@pytest.mark.asyncio
async def test_retained_snapshots_bound_hydration_by_page_event_bytes_and_nodes(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        older = await _turn(db, source, at=AT - timedelta(days=1))
        await _input(db, older, {"content": "OLDER", "forwarded_messages": [{"content": "UNSELECTED_TURN"}]})
        turn = await _turn(db, source)
        oversize = await _input(db, turn, {
            "content": "Oversized context", "reply_to": {"content": "界" * 20000},
            "forwarded_messages": [{"content": f"node-{index}"} for index in range(50)],
        })
        broken = await _input(db, turn, {})
        broken.payload_json = json.dumps({"input_format": "structured_user_turn", "content": "[not JSON"})
        for index in range(14):
            await _input(db, turn, {"content": f"ordinary {index}"})
        outside = await _input(db, turn, {"content": "UNSELECTED_ROW", "reply_to": {"content": "never hydrated"}})
        await db.commit()
    engine = factory.kw["bind"].sync_engine
    hydrated = []

    def capture(_connection, _cursor, statement, params, _context, _many):
        if " AS evidence_attachments" in statement:
            hydrated.append(params)

    sqlalchemy_event.listen(engine, "before_cursor_execute", capture)
    try:
        page = await service.list_activity(source.session_ref, view="conversation", limit=1)
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", capture)
    item, = page["items"]
    assert item["reading_truncated"] is True and len(item["reading"]) == 15
    first = item["reading"][0]
    assert first["event_ref"] == oversize.event_ref and first["content"] == "Oversized context"
    assert first["reply_to"] is None and first["content_truncated"] is True
    assert [child["content"] for child in first["forwarded_messages"]] == [f"node-{i}" for i in range(12)]
    params, = hydrated
    assert tuple(params[-16:]) == tuple(range(oversize.id, outside.id))
    assert "UNSELECTED" not in json.dumps(page)


@pytest.mark.asyncio
async def test_nested_text_bound_preserves_parent_and_reports_truncation(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        await _input(db, turn, {
            "content": "Parent stays intact",
            "forwarded_messages": [{"content": str(i) * 1300} for i in range(4)],
        })
        await db.commit()
    message, = _reading(await service.list_activity(source.session_ref, view="conversation"), turn)
    assert message["content"] == "Parent stays intact" and message["content_truncated"] is True
    assert [child["content"] for child in message["forwarded_messages"]] == [str(i) * 1200 for i in range(3)]
    assert all(child["truncated"] for child in message["forwarded_messages"])
