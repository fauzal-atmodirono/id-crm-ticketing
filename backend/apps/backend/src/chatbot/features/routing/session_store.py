"""Task 34 (RFP 4.73) -- the agent session log: sign-in and sign-out.

The workforce history needs each agent's first login and last logout per day.
Nothing recorded either: Chatwoot keeps no sign-in history, and the presence
log only knows statuses. The fork's SPA now posts ``login`` once per fresh
session and ``logout`` just before the sign-out request; this store keeps
them.

**Its own collection, never ``presence_events``.** Routing derives an agent's
current status from the LATEST presence event (`PresenceEventStore.latest`,
called once per candidate on every assignment). A "login" written there
would become that agent's current status and change who gets assigned. So
session events live in ``agent_sessions`` and nothing on the routing path
reads them.

**Append-only.** One document per event; no update, no delete. A sign-out is
never derived from a status (an agent who closes the laptop has no logout),
and nothing here invents one.

**Reads and writes raise.** Unlike the presence store's fail-open reads, a
failure here is the caller's to report: the session endpoint answers 503 (the
browser ignores it), and the history answers 503 rather than showing an
outage as a period in which nobody signed in.

**Index.** `between()` filters ``agent_id ==`` and a range on ``at``, so it
needs a composite index on ``agent_sessions (agent_id ASC, at DESC)`` -- the
same shape as ``presence_events``' existing one. It cannot be created from
application code; see ``deploy/tenants/example.env`` (WORKFORCE_HISTORY_ENABLED)
for the gcloud command. Without it the read fails with "The query requires an
index" and the history answers 503, never a blank report.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import structlog
from google.cloud import firestore

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_COLLECTION = "agent_sessions"

SESSION_EVENTS = frozenset({"login", "logout"})


@dataclass(frozen=True)
class SessionEvent:
    """One sign-in or sign-out. `at` is the backend's clock at receipt, never
    a time the browser claimed."""

    agent_id: int
    event: str
    at: datetime


def _to_document(event: SessionEvent) -> dict[str, Any]:
    return {"agent_id": event.agent_id, "event": event.event, "at": event.at}


def _from_document(doc: Any) -> SessionEvent | None:
    """Skip (log, don't raise) a document this build can't read, the same
    rule as the presence store: one odd document must not take the report
    down."""
    data = doc.to_dict() or {}
    try:
        event = str(data["event"])
        if event not in SESSION_EVENTS:
            raise ValueError(event)
        return SessionEvent(agent_id=int(data["agent_id"]), event=event, at=data["at"])
    except (KeyError, TypeError, ValueError):
        _log.warning("agent_session_unreadable_document", doc=getattr(doc, "id", None))
        return None


class AgentSessionStore:
    """Firestore-backed, append-only log of agent sign-ins and sign-outs."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _collection(self) -> firestore.CollectionReference:
        client = firestore.Client(
            project=self._settings.firestore_project_id,
            database=self._settings.firestore_database_id,
        )
        return client.collection(_COLLECTION)

    async def append(self, event: SessionEvent) -> None:
        """Append `event`. Raises on failure (see the module docstring)."""
        await asyncio.to_thread(lambda: self._collection().add(_to_document(event)))

    async def between(self, agent_id: int, start: datetime, end: datetime) -> list[SessionEvent]:
        """`agent_id`'s events in `[start, end)`, oldest first. Bounded by
        agent and both ends of the range in the query. Raises on failure."""

        def _query() -> list[SessionEvent]:
            docs = (
                self._collection()
                .where("agent_id", "==", agent_id)
                .where("at", ">=", start)
                .where("at", "<", end)
                .order_by("at", direction=firestore.Query.DESCENDING)
                .stream()
            )
            events = [e for e in (_from_document(d) for d in docs) if e is not None]
            events = [e for e in events if start <= e.at < end]
            events.sort(key=lambda e: e.at)
            return events

        return await asyncio.to_thread(_query)


def build_agent_session_store(settings: Settings) -> AgentSessionStore:
    return AgentSessionStore(settings)
