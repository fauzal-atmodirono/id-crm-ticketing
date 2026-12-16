from unittest.mock import AsyncMock

import pytest

from app.services import lifecycle, lifecycle_store, orchestrator


@pytest.fixture(autouse=True)
def _enable_lifecycle(monkeypatch):
    monkeypatch.setattr(
        orchestrator.get_settings(), "lifecycle_enabled", True, raising=False
    )


def _msg(conversation_id, content, status="open"):
    return {
        "event": "message_created",
        "message_type": "incoming",
        "content": content,
        "sender": {"type": "contact"},
        "conversation": {"id": conversation_id, "status": status},
    }


async def test_awaiting_survey_reply_routes_to_lifecycle_not_gemini(monkeypatch):
    routed = AsyncMock()
    monkeypatch.setattr(lifecycle, "handle_lifecycle_reply", routed)
    gemini_spy = AsyncMock()
    monkeypatch.setattr(orchestrator.gemini, "decide", gemini_spy)

    await lifecycle_store.transition(80, lifecycle.AWAITING_SURVEY, survey_variant="ai")
    result = await orchestrator.handle_bot_event(_msg(80, "5", status="resolved"))

    assert result is None
    routed.assert_awaited_once()
    gemini_spy.assert_not_awaited()


async def test_idle_warned_reply_resets_to_active(monkeypatch):
    # A pending conversation past the warning: a fresh customer message should
    # reset lifecycle to ACTIVE (activity resets the idle clock) and then fall
    # through to the normal (debounced) bot path.
    monkeypatch.setattr(orchestrator, "_debounced_process", AsyncMock())
    await lifecycle_store.transition(81, lifecycle.IDLE_WARNED)
    task = await orchestrator.handle_bot_event(_msg(81, "hello", status="pending"))
    if task is not None:
        await task
    assert await lifecycle_store.get_state(81) == "active"


async def test_a_non_rating_reply_to_the_survey_goes_to_the_ai(monkeypatch):
    """Proton 9 Dec: after an agent resolves a WhatsApp chat the survey asks for
    a 1-5 rating, and the customer's next message ("Hi") was taken as the
    answer: they got "Thank you for your feedback!" and the AI never saw it.
    Chatwoot already moves the resolved chat to `pending` (the bot's queue), so
    a message with no rating must end the survey and reach the AI."""
    routed = AsyncMock()
    monkeypatch.setattr(lifecycle, "handle_lifecycle_reply", routed)
    monkeypatch.setattr(lifecycle, "_mirror_state", AsyncMock())
    processed = AsyncMock()
    monkeypatch.setattr(orchestrator, "_debounced_process", processed)

    await lifecycle_store.transition(82, lifecycle.AWAITING_SURVEY, survey_variant="agent")
    task = await orchestrator.handle_bot_event(_msg(82, "Hi", status="pending"))
    assert task is not None
    await task

    routed.assert_not_awaited()
    processed.assert_awaited_once()
    assert await lifecycle_store.get_state(82) == lifecycle.ACTIVE


async def test_a_rating_reply_to_the_agent_survey_still_records_the_rating(monkeypatch):
    routed = AsyncMock()
    monkeypatch.setattr(lifecycle, "handle_lifecycle_reply", routed)
    processed = AsyncMock()
    monkeypatch.setattr(orchestrator, "_debounced_process", processed)

    await lifecycle_store.transition(83, lifecycle.AWAITING_SURVEY, survey_variant="agent")
    result = await orchestrator.handle_bot_event(_msg(83, "4 thanks", status="pending"))

    assert result is None
    routed.assert_awaited_once()
    processed.assert_not_awaited()
