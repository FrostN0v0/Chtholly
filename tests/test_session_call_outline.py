"""Conversation call outline metadata, ordering, and bounded reads."""

from datetime import timedelta

import pytest
from sqlalchemy import event as sqlalchemy_event

from test_session_activity import AT, _event, _scope, _session, _turn, activity_db

from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.model_audit_runtime import audit_sdk_request, model_audit_scope
from plugins.llm_chat.models import AgentEvent
from plugins.llm_chat.session_call_outline import _CALL_STEP_LIMIT, _QUERY_BYTES, _TOOL_NAME_BYTES


@pytest.mark.asyncio
async def test_conversation_outline_mixes_actual_order_and_legacy_gaps(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        legacy = await _turn(db, source, at=AT - timedelta(seconds=1))
        legacy.final_text = "Legacy final message"

        async def add(kind, *, attempt=1, ref="", status="recorded", duration=0, name="", payload=None):
            row = await _event(db, turn, kind, payload or {}, status=status)
            row.attempt = attempt
            row.execution_ref = ref
            row.tool_name = name
            row.duration_ms = duration
            return row

        incoming = await add("user_input", payload={"content": "Direct question"})
        old_request = await add("model_request", payload={"request_id": "old", "content": "PRIVATE PROMPT"})
        new_request = await add("model_request", ref="request_first")
        call = await add("assistant_tool_call", ref="tool_first", name="lookup")
        first_delivery = await add("message_delivery", status="confirmed", payload={"content": "Partial reply"})
        first_delivery.effect = "confirmed"
        retry = await add("model_request", ref="request_retry")
        await add("model_response", ref="request_retry", status="succeeded", duration=7)
        await add("model_response", ref="request_first", status="failed", duration=12)
        old_response = await add(
            "model_response", status="cancelled", duration=11, payload={"request_id": "old", "content": "PRIVATE BODY"},
        )
        await add("tool_result", ref="tool_first", status="failed", duration=23, name="lookup")
        orphan = await add("tool_result", ref="tool_other", status="succeeded", duration=3, name="lookup")
        missed = await add("assistant_tool_call", ref="tool_missing", name="lookup")
        missed.tool_call_id = orphan.tool_call_id = "reused_provider_call_id"
        model_orphan = await add("model_response", attempt=2, ref="request_orphan", status="succeeded", duration=2)
        await add("model_attempt", status="succeeded", duration=99)
        await add("model_attempt", attempt=2, status="succeeded", duration=99)
        aggregate = await add("model_attempt", attempt=3, status="failed", duration=4)
        last_delivery = await add("message_delivery", status="confirmed", payload={"content": "Final reply"})
        last_delivery.effect = "confirmed"
        # The stored sequence, not the timestamp or related event's position, orders the outline.
        call.created_at = AT + timedelta(days=1)
        await db.commit()

    page = await service.list_activity(source.session_ref, view="conversation")
    by_ref = {item["turn"]["turn_ref"]: item for item in page["items"]}
    item = by_ref[turn.turn_ref]
    assert item["call_steps"] == [
        {"kind": kind, "event_ref": row.event_ref, "sequence": row.sequence, "name": name,
         "number": number, "status": status, "duration_ms": duration}
        for kind, row, name, number, status, duration in [
            ("model", old_request, "", 1, "not_recorded", None),
            ("model", new_request, "", 2, "failed", 12),
            ("tool", call, "lookup", None, "failed", 23),
            ("model", retry, "", 3, "succeeded", 7),
            ("model_response", old_response, "", None, "cancelled", 11),
            ("tool", orphan, "lookup", None, "succeeded", 3),
            ("tool", missed, "lookup", None, "not_recorded", None),
            ("model_response", model_orphan, "", None, "succeeded", 2),
            ("model_attempt", aggregate, "", None, "failed", 4),
        ]
    ]
    assert item["call_steps_truncated"] is False
    assert [(row["sequence"], row["event_ref"]) for row in item["reading"]] == [
        (row.sequence, row.event_ref) for row in (incoming, first_delivery, last_delivery)
    ]
    fallback = by_ref[legacy.turn_ref]
    assert fallback["call_steps"] == [] and fallback["call_steps_truncated"] is False
    message, = fallback["reading"]
    assert (message["sequence"], message["event_ref"], message["content"]) == (None, None, "Legacy final message")


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "terminal"), [
    ("model_request", "model_response"), ("assistant_tool_call", "tool_result"),
])
async def test_conversation_outline_keeps_ambiguous_and_reversed_rows_independent(activity_db, start, terminal):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        events = []
        for ref, kinds in (
            ("reversed", (terminal, start)),
            ("extra_terminal", (start, terminal, terminal)),
            ("extra_start", (start, start, terminal)),
            ("only_terminals", (terminal, terminal)),
        ):
            for kind in kinds:
                row = await _event(db, turn, kind, {}, status="failed" if kind == terminal else "requested")
                row.execution_ref = ref
                row.duration_ms = row.sequence if kind == terminal else 0
                events.append(row)
        await db.commit()

    page = await service.list_activity(source.session_ref, view="conversation")
    item, = page["items"]
    steps = item["call_steps"]
    assert [step["event_ref"] for step in steps] == [row.event_ref for row in events]
    for step, row in zip(steps, events):
        is_terminal = row.event_type == terminal
        assert step["sequence"] == row.sequence
        assert step["status"] == ("failed" if is_terminal else "not_recorded")
        assert step["duration_ms"] == (row.duration_ms if is_terminal else None)
    expected_numbers = [None, 1, 2, None, None, 3, 4, None, None, None] if start == "model_request" else [None] * 10
    assert [step["number"] for step in steps] == expected_numbers


@pytest.mark.asyncio
async def test_conversation_outline_projects_only_each_search_invocations_query(activity_db):
    factory, service = activity_db
    trace = ToolTraceRecorder()
    recorder = AgentTurnRecorder()
    query = "宁波 东钱湖 湖边步道"
    long_prefix = "界" * ((_QUERY_BYTES - 1) // len("界".encode("utf-8")))
    exact_query = "é" * (_QUERY_BYTES // 2)
    for text in (query, long_prefix + "🧭 not retained in the outline", exact_query):
        recorder.record_tool_start(trace.start("web_search", {"query": text}, tool_call_id="reused_provider_id"))
    first, second, exact = recorder.events
    unrelated = {"audit_arguments": {"capture_status": "complete", "data": {"query": "PRIVATE DISTRACTOR"}}}

    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)

        async def add(kind, ref, name, payload, *, status="requested", duration=0):
            row = await _event(db, turn, kind, payload, status=status)
            row.execution_ref, row.tool_name, row.duration_ms = ref, name, duration
            row.tool_call_id = "reused_provider_id"
            return row.event_ref

        first_ref = await add(first.event_type, first.execution_ref, first.tool_name, first.payload)
        model_ref = await add("model_request", "model", "web_search", unrelated)
        page_ref = await add("assistant_tool_call", "page", "read_web_page", unrelated)
        second_ref = await add(second.event_type, second.execution_ref, second.tool_name, second.payload)
        exact_ref = await add(exact.event_type, exact.execution_ref, exact.tool_name, exact.payload)
        await add("tool_result", second.execution_ref, "web_search", unrelated, status="failed", duration=17)
        await add("tool_result", first.execution_ref, "web_search", {"result": {"query": "PRIVATE RESULT"}},
                  status="succeeded", duration=41)
        orphan_ref = await add("tool_result", "orphan", "web_search", unrelated, status="succeeded")
        renamed_ref = await add("assistant_tool_call", "renamed", "lookup", unrelated)
        await add("tool_result", "renamed", "web_search", unrelated, status="succeeded")
        await db.commit()

    page = await service.list_activity(source.session_ref, view="conversation")
    item, = page["items"]
    steps = {step["event_ref"]: step for step in item["call_steps"]}
    assert list(steps) == [first_ref, model_ref, page_ref, second_ref, exact_ref, orphan_ref, renamed_ref]
    assert (steps[first_ref]["name"], steps[first_ref]["query"]) == ("web_search", query)
    assert (steps[first_ref]["status"], steps[first_ref]["duration_ms"]) == ("succeeded", 41)
    assert "query_truncated" not in steps[first_ref]
    assert (steps[second_ref]["status"], steps[second_ref]["duration_ms"]) == ("failed", 17)
    assert (steps[second_ref]["query"], steps[second_ref]["query_truncated"]) == (long_prefix, True)
    assert steps[exact_ref]["query"] == exact_query and "query_truncated" not in steps[exact_ref]
    for ref in (model_ref, page_ref, orphan_ref, renamed_ref):
        assert {"query", "query_truncated", "arguments", "result"}.isdisjoint(steps[ref])


@pytest.mark.asyncio
async def test_conversation_outline_keeps_unavailable_search_queries_private(activity_db):
    factory, service = activity_db
    arguments = {"query": "private unaudited query"}
    secret = "password=do-not-show-this"
    recorder = AgentTurnRecorder()
    recorder.record_tool_start(ToolTraceRecorder().start("web_search", {"query": secret}))
    audit = {"capture_status": "complete", "data": arguments}
    payloads = [
        recorder.events[0].payload,
        {"arguments": arguments},
        {"context_arguments": arguments, "audit_arguments": {}},
        {"audit_arguments": {"data": arguments}},
        {"audit_arguments": audit, "capture_status": "invalid"},
        {"audit_arguments": {**audit, "redactions": [{"path": "$.query", "type": "credential"}]}},
        {"audit_arguments": {**audit, "redactions": "invalid shape"}},
        {"audit_arguments": {**audit, "data": {"prompt": "private prompt"}}, "arguments": arguments},
        *({"arguments": arguments, "audit_arguments": {**audit, "capture_status": status}}
          for status in ("redacted", "overflow", "partial", "invalid", "not_recorded")),
        *({"arguments": arguments, "audit_arguments": {**audit, "data": {"query": value}}}
          for value in (None, {"query": "private nested query"}, ["private array"], 12, True, "", " \t\n")),
    ]
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        for payload in payloads:
            row = await _event(db, turn, "assistant_tool_call", payload, status="requested")
            row.tool_name = "web_search"
        malformed = await _event(db, turn, "assistant_tool_call", {}, status="requested")
        malformed.tool_name = "web_search"
        malformed.payload_json = '{"audit_arguments": {"capture_status": "complete", "data": {"query": "private"}'
        ambiguous = ("assistant_tool_call", "tool_result", "assistant_tool_call")
        for kind in ambiguous:
            row = await _event(db, turn, kind, {"audit_arguments": audit})
            row.tool_name, row.execution_ref = "web_search", "ambiguous"
        await db.commit()

    page = await service.list_activity(source.session_ref, view="conversation")
    item, = page["items"]
    assert len(item["call_steps"]) == len(payloads) + len(ambiguous) + 1
    for step in item["call_steps"]:
        assert step["name"] == "web_search"
        assert set(step) == {"kind", "event_ref", "sequence", "name", "number", "status", "duration_ms"}


@pytest.mark.asyncio
async def test_conversation_outline_one_bounded_metadata_read_for_selected_turns(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        off_page = await _turn(db, source, at=AT - timedelta(seconds=2))
        exact = await _turn(db, source, at=AT - timedelta(seconds=1))
        overflow = await _turn(db, source)
        unrelated = await _turn(db, await _session(db, scope), at=AT + timedelta(seconds=1))
        overflow.status = exact.status = "running"
        overflow.finished_at = exact.finished_at = None
        huge_archive_body = "INTENTIONALLY_INVALID_ARCHIVE_JSON" * 16_384
        long_name = "x" + "🧭" * 1024

        def add(turn, sequence, kind, *, ref="", attempt=1, name="", status="requested", duration=0, body="invalid"):
            db.add(AgentEvent(
                turn_id=turn.id, sequence=sequence, event_type=kind, execution_ref=ref, attempt=attempt,
                payload_json=body, tool_name=name, status=status, duration_ms=duration,
                model_visible=False,
            ))

        # A terminal result outside the displayed prefix must still settle its exact call.
        add(overflow, 1, "model_attempt", attempt=3, status="failed")
        add(overflow, 2, "assistant_tool_call", ref="cross_window", name=long_name)
        add(overflow, 3, "assistant_tool_call", ref="other_session", name="pending tool")
        add(overflow, 4, "model_request", ref="request_running", body=huge_archive_body)
        for sequence in range(5, _CALL_STEP_LIMIT + 3):
            add(overflow, sequence, "assistant_tool_call", ref=f"overflow_{sequence}", name="lookup")
        add(overflow, _CALL_STEP_LIMIT + 3, "model_request", attempt=3, ref="request_past_cutoff")
        add(overflow, _CALL_STEP_LIMIT + 4, "tool_result", ref="cross_window", name=long_name,
            status="failed", duration=51, body=huge_archive_body)
        add(unrelated, 1, "tool_result", ref="other_session", status="succeeded")
        add(off_page, 1, "model_response", ref="request_running", status="succeeded")
        for sequence in range(1, _CALL_STEP_LIMIT + 1):
            add(exact, sequence, "model_request", ref=f"request_{sequence}")
            add(exact, sequence + _CALL_STEP_LIMIT, "model_response", ref=f"request_{sequence}", status="succeeded")
        await db.commit()

    reads = []

    def capture(_conn, _cursor, statement, params, _context, _executemany):
        reads.append((statement.lower(), params))

    engine = factory.kw["bind"]
    sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        page = await service.list_activity(source.session_ref, view="conversation", limit=2)
    finally:
        sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert page["next_cursor"]
    items = {item["turn"]["turn_ref"]: item for item in page["items"]}
    assert set(items) == {exact.turn_ref, overflow.turn_ref}
    assert all("payload_json" not in statement for statement, _ in reads if "terminal_sequence" not in statement)
    (outline_read, params), = ((statement, params) for statement, params in reads if "terminal_sequence" in statement)
    assert "substr(cast(json_extract(chat_agent_events.payload_json," in outline_read
    assert "$.audit_arguments.data.query" in params and _QUERY_BYTES + 1 in params
    prefix, turn_filter, _ = outline_read.partition("chat_agent_events.turn_id in (?, ?)")
    assert turn_filter
    first_id = prefix.count("?")
    assert set(params[first_id:first_id + 2]) == {exact.id, overflow.id}
    assert params[-1] == _CALL_STEP_LIMIT + 1

    bounded = items[overflow.turn_ref]
    assert len(bounded["call_steps"]) == _CALL_STEP_LIMIT and bounded["call_steps_truncated"] is True
    first, pending, request, *_ = bounded["call_steps"]
    assert (first["sequence"], first["status"], first["duration_ms"]) == (2, "failed", 51)
    assert first["name"] == long_name.encode("utf-8")[:_TOOL_NAME_BYTES].decode("utf-8", errors="ignore")
    assert (pending["sequence"], pending["status"], pending["duration_ms"]) == (3, "running", None)
    assert (request["number"], request["status"], request["duration_ms"]) == (1, "running", None)
    exact_item = items[exact.turn_ref]
    assert exact_item["call_steps_truncated"] is False
    assert [step["number"] for step in exact_item["call_steps"]] == list(range(1, _CALL_STEP_LIMIT + 1))
    assert all(step["status"] == "succeeded" for step in exact_item["call_steps"])


@pytest.mark.asyncio
async def test_model_audit_puts_host_request_identity_in_compact_metadata():
    recorder = AgentTurnRecorder()
    recorder.next_attempt()

    async def fail():
        raise RuntimeError("request failed")

    with model_audit_scope(recorder), pytest.raises(RuntimeError, match="request failed"):
        await audit_sdk_request({"request_id": "provider-controlled", "messages": []}, fail)

    request, response = recorder.events
    assert (request.event_type, response.event_type, response.status) == ("model_request", "model_response", "failed")
    assert request.execution_ref.startswith("request_") and request.execution_ref != "provider-controlled"
    assert request.execution_ref == request.payload["request_id"] == response.execution_ref == response.payload["request_id"]
