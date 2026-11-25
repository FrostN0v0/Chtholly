"""Active turns keep their native origins; retired sessions remain readable."""

import pytest

from native_chat_helpers import native_rows, scope
from plugins.llm_chat import context_builder, session_manager
from plugins.llm_chat.models import AgentTurn, ContextSession

pytest_plugins = ["native_chat_helpers"]
pytestmark = pytest.mark.asyncio


def baseline():
    return context_builder.build_baseline_fingerprint(model_name="test-model", persona="Alpha", tool_schemas=())


async def start_turn(context, trigger):
    return await session_manager.start_turn(
        context, trigger_kind=trigger, trigger_message_id="", user_id="alice-unified", user_name="Alice",
        conversation_user_id=None, fresh_context=True,
    )


@pytest.mark.parametrize(("purpose", "expected"), [("chat", "message"), ("reminder", "scheduled")])
async def test_live_turn_cannot_cross_session_purpose(chat_db, purpose, expected):
    native_scope = await scope(chat_db)
    context = await session_manager.create_session(
        native_scope.id, baseline(), start_reason="purpose-boundary", purpose=purpose,
        reminder_task_ref="existing-task" if purpose == "reminder" else "",
    )
    for trigger in {"message", "scheduled", "autonomous", "reflection"} - {expected}:
        with pytest.raises(ValueError, match="trigger must match"):
            await start_turn(context, trigger)
    assert await native_rows(chat_db, AgentTurn) == []


@pytest.mark.parametrize(("purpose", "trigger"), [("companion", "autonomous"), ("companion_reflection", "reflection")])
async def test_retired_session_can_be_read_but_not_started(chat_db, purpose, trigger):
    native_scope = await scope(chat_db)
    with pytest.raises(ValueError, match="Unknown context session purpose"):
        await session_manager.create_session(native_scope.id, baseline(), start_reason="retired", purpose=purpose)
    async with chat_db.factory() as db, db.begin():
        row = ContextSession(scope_id=native_scope.id, sequence=1, purpose=purpose, status="closed")
        db.add(row)
        await db.flush()
        session_ref = row.session_ref
    archived = await session_manager.get_session_by_ref(session_ref, purpose=purpose)
    assert archived is not None and archived.status == "closed"
    assert await session_manager.get_session_by_ref(session_ref) is None
    with pytest.raises(ValueError, match="trigger must match"):
        await start_turn(archived, trigger)
    assert await native_rows(chat_db, AgentTurn) == []
