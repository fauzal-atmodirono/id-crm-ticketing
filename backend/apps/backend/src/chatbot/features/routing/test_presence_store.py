"""P6 task 1 -- the presence-event store.

Two behaviours here decide whether every later P6 task (named statuses,
durations, threshold alerts, the workforce dashboard, ACW, fair-share
assignment) can trust what this store hands back:

`test_an_agent_with_no_events_returns_none_not_a_zero_duration`: "no events"
and "zero seconds in status" are different claims -- a dashboard that shows
a brand-new agent as "0 min in Available" is asserting a transition that
never happened.

`test_the_store_is_append_only_and_exposes_no_update_method`: if an
`update`/`set_status`-style mutator existed, someone would eventually use
it and the event log would stop being trustworthy as history.

`test_latest_reads_a_bounded_number_of_documents_regardless_of_history_size`:
`latest()` is called once per online agent on every routing decision
(`RoutingService._is_routable`) -- it must cost the same whether the agent
has 3 events or 300,000. The fake below honours `order_by()`/`limit()`
(not just `where()`) specifically so this test can fail against a query
that streams everything and sorts client-side, the way `latest()` used to.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from chatbot.features.routing.presence_store import (
    PresenceEvent,
    PresenceEventStore,
)
from chatbot.platform.config import get_settings


class _FakeDocRef:
    def __init__(self, collection_store: dict[str, dict[str, Any]], doc_id: str) -> None:
        self._collection_store = collection_store
        self._doc_id = doc_id

    def update(self, fields: dict[str, Any]) -> None:
        self._collection_store[self._doc_id].update(fields)


class _FakeDocSnapshot:
    def __init__(
        self, doc_id: str, data: dict[str, Any], collection_store: dict[str, dict[str, Any]]
    ) -> None:
        self.id = doc_id
        self._data = data
        self._collection_store = collection_store

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)

    @property
    def reference(self) -> _FakeDocRef:
        return _FakeDocRef(self._collection_store, self.id)


class _FakeQuery:
    """Enough of `firestore.Query` to support
    `.where(...).order_by(...).limit(...).stream()`.

    `order_by`/`limit` are honoured for real (sorting/truncating `_docs`),
    not stubbed out -- a fake that accepted but ignored them would let a
    query that streams every document and sorts client-side pass the same
    tests as one that is actually bounded, which is exactly the gap this
    file's bounded-read test exists to close. Every `stream()` call records
    how many documents it returned onto the shared `stream_log`, so a test
    can assert a query read a bounded number of documents rather than only
    asserting the final answer was correct.
    """

    def __init__(
        self,
        collection_store: dict[str, dict[str, Any]],
        docs: list[tuple[str, dict[str, Any]]],
        stream_log: list[int],
        order_field: str | None = None,
        descending: bool = False,
        limit_n: int | None = None,
    ) -> None:
        self._collection_store = collection_store
        self._docs = docs
        self._stream_log = stream_log
        self._order_field = order_field
        self._descending = descending
        self._limit_n = limit_n

    def where(self, field: str, op: str, value: Any) -> _FakeQuery:
        assert op in ("==", ">=", "<=", "<"), "equality filters plus the `at` window bounds"
        if op == "==":
            filtered = [(doc_id, data) for doc_id, data in self._docs if data.get(field) == value]
        elif op == "<=":
            filtered = [
                (doc_id, data)
                for doc_id, data in self._docs
                if data.get(field) is not None and data.get(field) <= value
            ]
        elif op == "<":
            filtered = [
                (doc_id, data)
                for doc_id, data in self._docs
                if data.get(field) is not None and data.get(field) < value
            ]
        else:
            filtered = [
                (doc_id, data)
                for doc_id, data in self._docs
                if data.get(field) is not None and data.get(field) >= value
            ]
        return _FakeQuery(
            self._collection_store,
            filtered,
            self._stream_log,
            self._order_field,
            self._descending,
            self._limit_n,
        )

    def order_by(self, field: str, direction: str = "ASCENDING") -> _FakeQuery:
        return _FakeQuery(
            self._collection_store,
            self._docs,
            self._stream_log,
            order_field=field,
            descending=(direction == "DESCENDING"),
            limit_n=self._limit_n,
        )

    def limit(self, n: int) -> _FakeQuery:
        return _FakeQuery(
            self._collection_store,
            self._docs,
            self._stream_log,
            self._order_field,
            self._descending,
            limit_n=n,
        )

    def stream(self) -> list[_FakeDocSnapshot]:
        docs = list(self._docs)
        if self._order_field is not None:
            docs.sort(key=lambda pair: pair[1].get(self._order_field), reverse=self._descending)
        if self._limit_n is not None:
            docs = docs[: self._limit_n]
        self._stream_log.append(len(docs))
        return [_FakeDocSnapshot(doc_id, data, self._collection_store) for doc_id, data in docs]


class _FakeCollection:
    """Wraps the shared per-collection dict. A fresh `_FakeCollection` is
    built on every `_client().collection(...)` call (mirroring how the real
    store builds a fresh `firestore.Client()` per operation), so doc ids
    must be unique across instances, not per instance -- real Firestore
    assigns globally unique ids the same way regardless of client identity.
    """

    def __init__(self, store: dict[str, dict[str, Any]], stream_log: list[int]) -> None:
        self._store = store
        self._stream_log = stream_log

    def add(self, data: dict[str, Any]) -> tuple[None, _FakeDocRef]:
        doc_id = uuid.uuid4().hex
        self._store[doc_id] = dict(data)
        return None, _FakeDocRef(self._store, doc_id)

    def where(self, field: str, op: str, value: Any) -> _FakeQuery:
        query = _FakeQuery(self._store, list(self._store.items()), self._stream_log)
        return query.where(field, op, value)

    def stream(self) -> list[_FakeDocSnapshot]:
        self._stream_log.append(len(self._store))
        return [_FakeDocSnapshot(doc_id, data, self._store) for doc_id, data in self._store.items()]


class _FakeFirestoreClient:
    def __init__(self) -> None:
        self._collections: dict[str, dict[str, dict[str, Any]]] = {}
        self.stream_log: list[int] = []
        """Number of documents returned by each `.stream()` call this
        client has served, in order -- shared across every `_FakeCollection`
        this client hands out, so a test can inspect exactly how many
        documents a given store method actually read."""

    def collection(self, name: str) -> _FakeCollection:
        return _FakeCollection(self._collections.setdefault(name, {}), self.stream_log)


def _store(**overrides: Any) -> PresenceEventStore:
    settings = get_settings().model_copy(update=overrides)
    return PresenceEventStore(settings)


def _dt(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 8, day, hour, minute, tzinfo=UTC)


AGENT = 42


def _event(status: str, at: datetime, previous: str | None, source: str = "agent") -> PresenceEvent:
    return PresenceEvent(agent_id=AGENT, status=status, at=at, source=source, previous=previous)


@pytest.mark.asyncio
async def test_appending_an_event_makes_it_the_latest():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("available", _dt(8), previous=None))
        await store.append(_event("on_call", _dt(9), previous="available"))

        latest = await store.latest(AGENT)
        assert latest is not None
        assert latest.status == "on_call"
        assert latest.previous == "available"


@pytest.mark.asyncio
async def test_elapsed_is_computed_from_the_latest_event_not_stored():
    """Elapsed time is derived fresh from `latest()`, never a value cached
    on some earlier event -- appending a newer event must shift what
    `elapsed_in_current_status` returns."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("available", _dt(8), previous=None))
        await store.append(_event("on_call", _dt(9, 30), previous="available"))

        now = _dt(10)
        elapsed = await store.elapsed_in_current_status(AGENT, now)

        assert elapsed == now - _dt(9, 30)
        assert elapsed != now - _dt(8)


@pytest.mark.asyncio
async def test_an_agent_with_no_events_returns_none_not_a_zero_duration():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        assert await store.latest(AGENT) is None
        assert await store.elapsed_in_current_status(AGENT, _dt(12)) is None


@pytest.mark.asyncio
async def test_since_returns_events_in_chronological_order():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        # Appended out of chronological order on purpose.
        await store.append(_event("on_call", _dt(9), previous="available"))
        await store.append(_event("available", _dt(8), previous=None))
        await store.append(_event("wrap_up", _dt(10), previous="on_call"))

        events = await store.since(AGENT, _dt(0))

        assert [e.status for e in events] == ["available", "on_call", "wrap_up"]
        assert [e.at for e in events] == sorted(e.at for e in events)


@pytest.mark.asyncio
async def test_since_reads_only_the_window_server_side():
    # Regression: since() streamed the agent's whole history and filtered
    # client-side; on proton that took >20 s per agent and the Workforce page
    # never loaded. The read must be bounded by `at` in the query itself.
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()
        for hour in range(0, 8):
            await store.append(_event("available", _dt(hour), previous=None))
        await store.append(_event("on_call", _dt(10), previous="available"))
        await store.append(_event("wrap_up", _dt(11), previous="on_call"))

        client.stream_log.clear()
        events = await store.since(AGENT, _dt(10))

        assert [e.status for e in events] == ["on_call", "wrap_up"]
        assert client.stream_log == [2], "since() must not stream events before the window"


@pytest.mark.asyncio
async def test_time_in_status_since_reads_a_bounded_number_of_documents():
    # Regression: _latest_at_or_before streamed the agent's whole history.
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()
        for hour in range(0, 9):
            await store.append(_event("available", _dt(hour), previous=None))
        await store.append(_event("on_call", _dt(10), previous="available"))

        client.stream_log.clear()
        await store.time_in_status_since(AGENT, _dt(10), _dt(11))

        assert max(client.stream_log) < 9, client.stream_log


@pytest.mark.asyncio
async def test_two_appends_at_the_same_instant_are_both_retained():
    same_instant = _dt(9)
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("available", same_instant, previous=None, source="poll"))
        await store.append(_event("on_call", same_instant, previous="available", source="agent"))

        events = await store.since(AGENT, _dt(0))

        assert len(events) == 2
        assert {e.status for e in events} == {"available", "on_call"}


@pytest.mark.asyncio
async def test_the_store_is_append_only_and_exposes_no_update_method():
    """Design assertion: no general mutator exists on the store. `stamp_alert`
    is the one sanctioned, narrowly-scoped exception -- it patches only
    `alerts_sent`, never `status`/`at`/`previous`."""
    disallowed_names = {"update", "set", "set_status", "edit", "replace", "delete", "patch"}
    public_methods = {
        name
        for name, _member in inspect.getmembers(PresenceEventStore, predicate=inspect.isfunction)
        if not name.startswith("_")
    }

    assert not (public_methods & disallowed_names)
    assert public_methods == {
        "append",
        "since",
        "latest",
        "recent",
        "elapsed_in_current_status",
        "time_in_status_since",
        "stamp_alert",
        "window",
    }


@pytest.mark.asyncio
async def test_todays_time_in_each_status_is_derivable_from_the_event_list():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        start_of_day = _dt(0)
        await store.append(_event("available", _dt(8), previous=None))
        await store.append(_event("on_call", _dt(9, 30), previous="available"))
        await store.append(_event("available", _dt(10), previous="on_call"))

        now = _dt(11)
        totals = await store.time_in_status_since(AGENT, start_of_day, now)

        assert totals["available"] == timedelta(hours=1, minutes=30) + timedelta(hours=1)
        assert totals["on_call"] == timedelta(minutes=30)


@pytest.mark.asyncio
async def test_stamp_alert_only_touches_alerts_sent_on_the_latest_event():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("available", _dt(8), previous=None))
        await store.append(_event("unavailable", _dt(9), previous="available"))

        current = await store.latest(AGENT)
        assert current is not None
        await store.stamp_alert(AGENT, "10min_unavailable", current)
        latest = await store.latest(AGENT)

        assert latest is not None
        assert latest.status == "unavailable"
        assert latest.previous == "available"
        assert latest.at == _dt(9)
        assert "10min_unavailable" in latest.alerts_sent

        # Stamping is idempotent under a repeat fire, and never rewrites the
        # earlier event's status/at/previous. Re-using `current` (captured
        # before the first stamp, so its own `alerts_sent` is still empty)
        # must still match -- `stamp_alert`'s identity guard ignores
        # `alerts_sent` precisely so a caller can hold one `latest()` read
        # across more than one stamp.
        await store.stamp_alert(AGENT, "10min_unavailable", current)
        events = await store.since(AGENT, _dt(0))
        assert events[0].status == "available"
        assert events[0].alerts_sent == frozenset()


@pytest.mark.asyncio
async def test_stamp_alert_is_a_no_op_when_a_newer_event_has_landed():
    """The expected-event guard closes the race task 1's own report flagged:
    a caller decides an alert is due from a `latest()` read, but if a new
    transition (e.g. from the presence poller) lands before the caller
    calls back in to stamp it, the stamp must not land on that new event --
    doing so would both lose the record that the old period's alert fired
    (so it re-fires) and wrongly pre-arm the new period's alert (so it
    never fires)."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("unavailable", _dt(9), previous="available"))
        stale = await store.latest(AGENT)
        assert stale is not None

        # A poll appends a new transition between the caller's decision and
        # its `stamp_alert` call.
        await store.append(_event("available", _dt(9, 5), previous="unavailable"))

        await store.stamp_alert(AGENT, "10min_unavailable", stale)

        events = await store.since(AGENT, _dt(0))
        assert all("10min_unavailable" not in e.alerts_sent for e in events)


@pytest.mark.asyncio
async def test_time_in_status_since_counts_the_segment_already_open_when_the_window_starts():
    """`since()` filters `at >= window_start`, which on its own drops the
    event that established the agent's status *before* the window opened --
    an agent who has been `available` since 08:55 must still show time in
    `available` for a 09:00-17:00 window, not `{}`. This is the scenario
    the brief's own boundary-blind test (start-of-day 00:00, first event at
    08:00) never exercised."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("available", _dt(8, 55), previous=None))

        totals = await store.time_in_status_since(AGENT, _dt(9), _dt(17))

        assert totals == {"available": timedelta(hours=8)}


@pytest.mark.asyncio
async def test_time_in_status_since_ends_the_carried_segment_at_the_first_in_window_event():
    """The carried-forward segment must stop exactly at the next event's
    `at`, not spill into it -- otherwise the boundary fix would double-count
    time into the following status."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()

        await store.append(_event("available", _dt(8, 55), previous=None))
        await store.append(_event("on_call", _dt(9, 30), previous="available"))

        totals = await store.time_in_status_since(AGENT, _dt(9), _dt(10))

        assert totals["available"] == timedelta(minutes=30)
        assert totals["on_call"] == timedelta(minutes=30)


@pytest.mark.asyncio
async def test_latest_reads_a_bounded_number_of_documents_regardless_of_history_size():
    """The regression this whole fix is about: `latest()` must cost O(1),
    not O(history). Before the fix, `latest()` did `where(...).stream()`
    with no `order_by`/`limit` and took `max()` client-side -- correct, but
    it would have read all 300 documents below. `_FakeQuery.stream()`
    records how many documents each query actually returned; asserting
    that number stays small (and constant regardless of how many events
    exist) is what would catch a regression back to the full scan, which
    asserting only `latest()`'s return value never would."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()

        for minute in range(300):
            await store.append(
                _event("available", _dt(0, minute % 60, day=1 + minute // 60), previous=None)
            )
        client.stream_log.clear()  # only count reads from here on

        result = await store.latest(AGENT)

        assert result is not None
        assert len(client.stream_log) == 1
        assert client.stream_log[0] <= 5, (
            "latest() must not read anywhere near the full 300-event history"
        )


@pytest.mark.asyncio
async def test_stamp_alert_reads_a_bounded_number_of_documents_regardless_of_history_size():
    """Same regression, for `stamp_alert`'s own latest-event resolution --
    it used to do the identical unbounded `where(...).stream()` + `max()`."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()

        for minute in range(300):
            await store.append(
                _event("available", _dt(0, minute % 60, day=1 + minute // 60), previous=None)
            )
        current = await store.latest(AGENT)
        assert current is not None
        client.stream_log.clear()  # only count reads from stamp_alert itself

        await store.stamp_alert(AGENT, "x", current)

        assert len(client.stream_log) == 1
        assert client.stream_log[0] <= 5, (
            "stamp_alert() must not read anywhere near the full 300-event history"
        )


@pytest.mark.asyncio
async def test_recent_returns_the_newest_events_first_and_reads_only_that_many():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()
        for minute in range(30):
            await store.append(_event(f"s{minute}", _dt(8, minute), previous=None))
        client.stream_log.clear()

        events = await store.recent(AGENT, 3)

        assert [e.status for e in events] == ["s29", "s28", "s27"]
        assert client.stream_log == [3]


@pytest.mark.asyncio
async def test_a_store_outage_fails_open_rather_than_raising():
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.side_effect = RuntimeError("firestore down")
        store = _store()

        assert await store.latest(AGENT) is None
        assert await store.since(AGENT, _dt(0)) == []
        assert await store.recent(AGENT, 10) == []
        assert await store.elapsed_in_current_status(AGENT, _dt(1)) is None
        assert await store.time_in_status_since(AGENT, _dt(0), _dt(1)) == {}
        # None of these may raise, including the write path and the alert stamp.
        await store.append(_event("available", _dt(8), previous=None))
        await store.stamp_alert(AGENT, "x", _event("available", _dt(8), previous=None))


# --- Task 34: the bounded, strict range read behind the attendance history --


@pytest.mark.asyncio
async def test_window_returns_the_carried_event_and_the_events_inside_the_range():
    """The history report needs two things per agent: the status already in
    force when the range opens (or the first KL day of the range would lose
    its morning) and every transition inside the range, oldest first. An
    event at or after `end` belongs to the next range and is not returned."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.return_value = _FakeFirestoreClient()
        store = _store()
        await store.append(_event("available", _dt(7), previous=None))
        await store.append(_event("lunch", _dt(8), previous="available"))
        await store.append(_event("acw", _dt(11), previous="lunch"))
        await store.append(_event("available", _dt(10), previous="lunch"))
        await store.append(_event("offline", _dt(12), previous="acw"))

        carried, events = await store.window(AGENT, _dt(9), _dt(12))

        assert carried is not None
        assert carried.status == "lunch"
        assert [(e.status, e.at) for e in events] == [("available", _dt(10)), ("acw", _dt(11))]


@pytest.mark.asyncio
async def test_window_reads_only_the_range_server_side():
    """Bounded by agent AND both ends of the range in the query itself -- a
    92-day report over months of poller events must not stream the agent's
    whole history, and the carried-event read is a fixed-size lookup."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        client = _FakeFirestoreClient()
        C.return_value = client
        store = _store()
        for hour in range(0, 9):
            await store.append(_event("available", _dt(hour), previous=None))
        await store.append(_event("on_call", _dt(10), previous="available"))
        for hour in range(12, 24):
            await store.append(_event("available", _dt(hour), previous=None))
        await store.append(
            PresenceEvent(
                agent_id=AGENT + 1, status="lunch", at=_dt(10, 30), source="agent", previous=None
            )
        )

        client.stream_log.clear()
        _carried, events = await store.window(AGENT, _dt(9, 30), _dt(11))

        assert [e.status for e in events] == ["on_call"]
        assert len(client.stream_log) == 2
        assert max(client.stream_log) <= 5, client.stream_log


@pytest.mark.asyncio
async def test_window_raises_on_an_outage_instead_of_failing_open():
    """Every other read on this store fails open, because a routing decision
    must not die with Firestore. A report is the opposite case: an outage
    rendered as an empty list would print a period of blanks that reads as
    "nobody worked". The caller turns this into a 503."""
    with patch("chatbot.features.routing.presence_store.firestore.Client", autospec=True) as C:
        C.side_effect = RuntimeError("firestore down")
        store = _store()

        with pytest.raises(RuntimeError):
            await store.window(AGENT, _dt(0), _dt(1))
