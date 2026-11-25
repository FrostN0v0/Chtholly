"""Only the selected call and its provable counterpart belong in inline detail."""

import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request, HTTPException

from test_session_activity import PREFIX, _turn, _event, _scope, _session, activity_db

from plugins.llm_chat.agent_webui_api import create_agent_sessions_router


@pytest.mark.asyncio
async def test_selected_legacy_request_recovers_only_its_own_response_and_prior_inputs(activity_db):
    factory, service = activity_db
    async with factory() as db:
        source = await _session(db, await _scope(db))
        turn = await _turn(db, source)
        other = await _turn(db, source)
        question = await _event(db, turn, "user_input", {"input_format": "structured_user_turn", "content": json.dumps({
            "speaker": "Alice", "content": "Question", "reply_to": {"speaker": "Bob", "content": "Quote"},
            "runtime_context": "PRIVATE HOST CONTEXT",
        })})
        req = await _event(db, turn, "model_request", {"model": "reader-model", "request_id": "legacy-a",
            "messages": [{"role": "system", "content": "PRIVATE PROMPT" * 20000}]})
        await _event(db, turn, "user_input", {"content": "Later input"})
        await _event(db, turn, "model_request", {"request_id": "legacy-b"})
        await _event(db, turn, "model_response", {"request_id": "legacy-b", "content": "Different answer"})
        end = await _event(db, turn, "model_response", {"request_id": "legacy-a", "error": {"message": "Timed out"},
            "reasoning": "PRIVATE INTERNAL"}, status="failed")
        end.duration_ms = 321
        elsewhere = await _event(db, other, "model_response", {"request_id": "legacy-a", "content": "Other turn"})
        reminder = await _turn(db, await _session(db, await _scope(db, channel="reminders"), purpose="reminder"))
        background = await _event(db, reminder, "model_response", {"content": "Other archive"})
        await db.commit()

    async def auth(request: Request):
        if request.headers.get("x-test-admin") != "yes":
            raise HTTPException(status_code=401)

    app = FastAPI()
    app.include_router(create_agent_sessions_router(
        service, asset_dir=Path("plugins/llm_chat/webui_sessions"), auth_dependency=auth,
    ))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = f"{PREFIX}/turns/{turn.turn_ref}/bundle"
        params = {"view": "call", "event_ref": req.event_ref}
        assert (await client.get(path, params=params)).status_code == 401
        client.headers["x-test-admin"] = "yes"
        response = await client.get(path, params=params)
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        assert not {"events", "inspection"}.intersection(response.json())
        model = response.json()["item"]
        assert model["kind"] == "model"
        call = model["call"]
        assert (call["response_event_ref"], call["status"], call["duration_ms"]) == (end.event_ref, "failed", 321)
        assert call["input_display"] == {"kind": "messages", "truncated": False, "items": [
            {"role": "user", "content": "Alice：Question\n[引用 Bob] Quote"},
        ]}
        assert call["output_display"]["value"] == {"message": "Timed out"} and call["output_path"] == "error"
        for marker in ("PRIVATE", "Later input", "Different answer", "Other turn"):
            assert marker not in response.text
        direct = (await client.get(path, params={"view": "call", "event_ref": end.event_ref})).json()["item"]
        assert direct["kind"] == "model_response" and direct["call"]["input_display"] is None
        assert direct["call"]["request_event_ref"] is None
        assert (await client.get(path, params={"view": "call"})).status_code == 400
        for ref in (elsewhere.event_ref, question.event_ref):
            assert (await client.get(path, params={"view": "call", "event_ref": ref})).status_code == 404
        response = await client.get(f"{PREFIX}/turns/{reminder.turn_ref}/bundle",
                                    params={"view": "call", "event_ref": background.event_ref})
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_inline_tool_paths_and_bounded_model_output_do_not_fall_back_to_event_roots(activity_db):
    factory, service = activity_db
    async with factory() as db:
        turn = await _turn(db, await _session(db, await _scope(db)))
        call = await _event(db, turn, "assistant_tool_call", {
            "audit_arguments": {"data": {"query": "walk"}, "capture_status": "complete"},
            "context_arguments": {"private": "other arguments"},
        })
        end = await _event(db, turn, "tool_result", {
            "result": {"text": "Do not prefer this over the audit"},
            "audit_result": {
                "data": {"body": "x" * 20_000, "summary": "The walking route"}, "capture_status": "complete",
            },
        }, status="succeeded")
        call.tool_name = end.tool_name = "lookup"
        call.execution_ref = end.execution_ref = "execution-one"
        orphan = await _event(db, turn, "tool_result", {"context_result": "Not a readable result"}, status="unknown")
        orphan.tool_call_id = call.tool_call_id = "provider-id-not-an-execution"
        await _event(db, turn, "user_input", {"input_format": "structured_user_turn", "content": json.dumps({
            "content": "Readable question", "host": "PRIVATE" * 8000,
        })})
        req = await _event(db, turn, "model_request", {"model": "some-model"})
        out = await _event(db, turn, "model_response", {
            "content": [{"type": "text", "text": "response " * 3000}],
        }, status="succeeded")
        req.execution_ref = out.execution_ref = "request-host-owned"
        await db.commit()

    async def selected(event):
        item = (await service.turn_bundle(turn.turn_ref, view="call", event_ref=event.event_ref))["item"]
        return item["call"]

    tool = await selected(call)
    assert (tool["status"], tool["result_event_ref"]) == ("succeeded", end.event_ref)
    assert tool["arguments_path"] == "audit_arguments.data" and tool["arguments_display"]["value"] == {"query": "walk"}
    assert tool["result_path"] == "audit_result.data" and tool["result_display"]["truncated"] is True
    assert tool["result_preview"] == "The walking route"
    assert not any(x in json.dumps(tool) for x in ("other arguments", "Do not prefer", "x" * 20_000))
    missing = await selected(orphan)
    assert missing["status"] == "unknown" and missing["call_event_ref"] is None
    assert missing["result_path"] == "" and missing["result_display"] is None
    model = await selected(req)
    assert model["response_event_ref"] == out.event_ref and model["output_path"] == "content"
    assert model["output_deferred"] and model["output_display"]["truncated"]
    assert model["output_preview"].startswith("response ")
    assert len(model["output_preview"]) == 400
    assert model["input_display"]["items"] == [{"role": "user", "content": "Readable question"}]
    assert model["input_display"]["truncated"] and "PRIVATE" not in json.dumps(model)


@pytest.mark.asyncio
async def test_ambiguous_legacy_payload_id_and_reversed_terminal_never_invent_a_pair(activity_db):
    factory, service = activity_db
    async with factory() as db:
        turn = await _turn(db, await _session(db, await _scope(db)))
        first = await _event(db, turn, "model_request", {"request_id": "duplicate"})
        second = await _event(db, turn, "model_request", {"request_id": "duplicate"})
        await _event(db, turn, "model_response", {"request_id": "duplicate", "content": "Ambiguous result"})
        await _event(db, turn, "model_response", {"request_id": "reversed", "content": "Unrelated result"})
        last = await _event(db, turn, "model_request", {"request_id": "reversed"})
        await db.commit()
    for req in (first, second, last):
        call = (await service.turn_bundle(turn.turn_ref, view="call", event_ref=req.event_ref))["item"]["call"]
        assert call["status"] == "not_recorded" and call["response_event_ref"] is None
        assert call["output_display"] is None and call["duration_ms"] is None


@pytest.mark.asyncio
async def test_action_details_expose_only_exact_search_titles_or_safe_image_prompt(activity_db):
    factory, service = activity_db
    async with factory() as db:
        turn = await _turn(db, await _session(db, await _scope(db)))

        async def pair(name, ref, arguments, result, *, capture="complete", terminal=None, result_redactions=()):
            start = await _event(db, turn, "assistant_tool_call", {
                "audit_arguments": {"data": arguments, "capture_status": capture}, "arguments": {"prompt": "RAW"},
            })
            end = await _event(db, turn, "tool_result", {
                "audit_result": {"data": result, "capture_status": "redacted" if result_redactions else capture,
                                 "redactions": list(result_redactions)}, "result": "UNFILTERED",
            }, status="succeeded")
            start.tool_name, end.tool_name = name, terminal or name
            start.execution_ref = end.execution_ref = ref
            return start

        # A URL may be redacted independently of its title. A private title is never projected.
        search = await pair("web_search", "s", {"query": "lake"}, {
            "results": [{"title": "Lake walk", "url": "[REDACTED]"}, {"title": "PRIVATE"}],
        }, result_redactions=[{"path": "$.results[0].url"}, {"path": "$.results[1].title"}])
        drawn = await pair("generate_image", "g", {"prompt": "Paint the lake in blue", "model": "RAW"}, {})
        hidden = await pair("edit_image", "e", {"prompt": "PRIVATE"}, {}, capture="redacted")
        unsafe = await pair("generate_image", "p", {"prompt": "use /private/image.png"}, {})
        crossed = await pair("web_search", "x", {}, {"results": [{"title": "WRONG"}]}, terminal="generate_image")
        finish = await pair("finish_turn", "f", {"outcome": "delivered"}, {"guidance": "UNFILTERED"})
        await db.commit()

    async def facts(event):
        return (await service.turn_bundle(turn.turn_ref, view="call", event_ref=event.event_ref))["item"]["call"]

    assert (await facts(search))["titles"] == ["Lake walk"]
    assert (await facts(drawn))["prompt"] == "Paint the lake in blue"
    for event in (hidden, unsafe):
        assert "prompt" not in await facts(event)
    assert "titles" not in await facts(crossed)
    for event in (search, drawn, hidden, unsafe, crossed, finish):
        response = json.dumps(await facts(event))
        assert not any(s in response for s in ("RAW", "UNFILTERED", "WRONG", "arguments_display", "result_display"))
