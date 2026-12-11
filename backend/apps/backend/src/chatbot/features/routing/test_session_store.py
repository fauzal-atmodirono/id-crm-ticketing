"""Task 34 -- the agent session log (sign-in / sign-out).

Kept in its own Firestore collection, never in `presence_events`: routing
derives an agent's current status from the latest presence event, so a
"login" written there would change who gets assigned. These tests pin that
separation, the append-only shape, the bounded range read, and that a read
or write failure raises (the history report must not show an outage as a
period with nobody signed in).

The Firestore fake is the presence store's own, which honours
`where`/`order_by`/`limit` for real and logs how many documents each
`stream()` returned.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from chatbot.features.routing.session_store import (
    AgentSessionStore,
    SessionEvent,
)
from chatbot.features.routing.test_presence_store import _FakeFirestoreClient
from chatbot.platform.config import get_settings

AGENT = 7


def _store(**overrides: Any) -> AgentSessionStore:
    return AgentSessionStore(get_settings().model_copy(update=overrides))


def _dt(hour: int, minute: int = 0, day: int = 8) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_session_event_is_written_to_its_own_collection_not_presence_events():
    with patch("chatbot.features.routing.session_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()

        await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(1)))

        assert "presence_events" not in client._collections
        (doc,) = client._collections["agent_sessions"].values()
        assert doc == {"agent_id": AGENT, "event": "login", "at": _dt(1)}


@pytest.mark.asyncio
async def test_between_returns_the_agents_events_in_the_range_oldest_first():
    with patch("chatbot.features.routing.session_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()
        await store.append(SessionEvent(agent_id=AGENT, event="logout", at=_dt(10)))
        await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(1)))
        await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(0)))  # before range
        await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(12)))  # == end
        await store.append(SessionEvent(agent_id=AGENT + 1, event="login", at=_dt(2)))

        events = await store.between(AGENT, _dt(0, 30), _dt(12))

        assert [(e.event, e.at) for e in events] == [("login", _dt(1)), ("logout", _dt(10))]


@pytest.mark.asyncio
async def test_between_is_bounded_by_agent_and_range_in_the_query():
    with patch("chatbot.features.routing.session_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()
        for day in range(1, 8):
            await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(1, day=day)))
        await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(1)))

        client.stream_log.clear()
        events = await store.between(AGENT, _dt(0), _dt(23))

        assert len(events) == 1
        assert client.stream_log == [1]


@pytest.mark.asyncio
async def test_an_unreadable_or_unknown_document_is_skipped():
    with patch("chatbot.features.routing.session_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()
        await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(1)))
        sessions = client._collections["agent_sessions"]
        sessions["odd"] = {"agent_id": AGENT, "event": "heartbeat", "at": _dt(2)}
        sessions["broken"] = {"agent_id": AGENT, "at": _dt(3)}

        events = await store.between(AGENT, _dt(0), _dt(23))

        assert [e.event for e in events] == ["login"]


@pytest.mark.asyncio
async def test_a_store_outage_raises_on_read_and_write():
    with patch("chatbot.features.routing.session_store.firestore.Client", autospec=True) as C:
        C.side_effect = RuntimeError("firestore down")
        store = _store()

        with pytest.raises(RuntimeError):
            await store.append(SessionEvent(agent_id=AGENT, event="login", at=_dt(1)))
        with pytest.raises(RuntimeError):
            await store.between(AGENT, _dt(0), _dt(1))


def test_the_session_log_is_append_only():
    public = {
        name
        for name, _member in inspect.getmembers(AgentSessionStore, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
    assert public == {"append", "between"}
