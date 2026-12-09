"""P6 task 5 -- After-Call-Work (ACW).

Two properties matter more than the rest:

`test_acw_auto_exits_after_the_timeout` is the safety property `acw_timeout
_seconds` exists for at all -- without it, an agent who forgets to leave
wrap-up is silently removed from routing for the rest of their shift, which
gets reported (and debugged) as a routing bug, not a wrap-up bug.

`test_an_agent_already_offline_is_not_moved_into_acw` -- an agent who hung
up and went home must not be resurrected into a wrap-up state.

Every fake here routes through the REAL `SEED_STATUSES` catalogue (task 2)
for the `acw`/`available` entries rather than inventing routable/counts_as_
unavailable values for this test file -- `test_an_agent_in_acw_is_not_
routable` and `test_acw_does_not_count_as_unavailable_for_the_threshold_
alerts` would be worthless if they asserted against a hardcoded bool instead
of the same catalogue `pick_agent`/the threshold-alert scan actually read.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from structlog.testing import capture_logs

from chatbot.features.routing.acw import (
    ACW_EXIT_STATUS_KEY,
    ACW_STATUS_KEY,
    ACWController,
    start_acw_sweeper,
)
from chatbot.features.routing.custom_status import (
    SEED_STATUSES,
    CustomStatus,
    CustomStatusStore,
)
from chatbot.features.routing.presence import AgentRecord
from chatbot.features.routing.presence_store import PresenceEvent
from chatbot.platform.config import Settings


def _settings(*, acw_enabled: bool = True, acw_timeout_seconds: int = 120) -> Settings:
    return Settings(
        _env_file=None, acw_enabled=acw_enabled, acw_timeout_seconds=acw_timeout_seconds
    )


def _catalogue_entry(key: str) -> CustomStatus:
    return next(s for s in SEED_STATUSES if s.key == key)


class _FakeAssigner:
    def __init__(self, agent_id: int | None) -> None:
        self._agent_id = agent_id
        self.calls: list[int] = []

    async def resolve_assignee(self, conversation_id: int) -> int | None:
        self.calls.append(conversation_id)
        return self._agent_id


class _RaisingAssigner:
    async def resolve_assignee(self, conversation_id: int) -> int | None:
        raise RuntimeError("chatwoot down")


class _FakeStatusStoreAndPresence:
    """Stands in for BOTH `CustomStatusStore` and `PresenceEventStore` --
    `ACWController` only needs `get`/`set_status` from the former and
    `latest` from the latter, and a single fake covering both keeps the
    "one ordered event log" behaviour easy to assert on directly.

    `set_status` mirrors the REAL `CustomStatusStore.set_status`'s ordering
    contract (native write first, event appended only after) but the
    "native write" here is just a recorded tuple -- this file is not
    re-testing task 2's Chatwoot-write plumbing, only that ACWController
    drives `set_status` correctly.
    """

    def __init__(self) -> None:
        self.native_writes: list[tuple[int, str]] = []
        self.events: list[PresenceEvent] = []

    async def get(self, key: str) -> CustomStatus | None:
        for status in SEED_STATUSES:
            if status.key == key:
                return status
        return None

    async def set_status(
        self, agent_id: int, key: str, *, source: str = "agent", now: datetime | None = None
    ) -> bool:
        status = await self.get(key)
        if status is None:
            return False
        self.native_writes.append((agent_id, status.native))
        previous_events = [e for e in self.events if e.agent_id == agent_id]
        previous = previous_events[-1].status if previous_events else None
        self.events.append(
            PresenceEvent(
                agent_id=agent_id,
                status=key,
                at=now or datetime.now(UTC),
                source=source,
                previous=previous,
            )
        )
        return True

    async def latest(self, agent_id: int) -> PresenceEvent | None:
        matches = [e for e in self.events if e.agent_id == agent_id]
        return matches[-1] if matches else None

    async def recent(self, agent_id: int, limit: int) -> list[PresenceEvent]:
        matches = [e for e in self.events if e.agent_id == agent_id]
        return list(reversed(matches))[:limit]

    def observe(self, agent_id: int, native: str, at: datetime) -> None:
        """What the presence poller appends: a raw native value, source
        `poll`, and NO native write (it only observed Chatwoot)."""
        previous = [e for e in self.events if e.agent_id == agent_id]
        self.events.append(
            PresenceEvent(
                agent_id=agent_id,
                status=native,
                at=at,
                source="poll",
                previous=previous[-1].status if previous else None,
            )
        )


class _FakePresenceFetcher:
    def __init__(
        self,
        availability: dict[int, str] | None = None,
        agents: list[AgentRecord] | None = None,
    ) -> None:
        self._availability = availability or {}
        self._agents = agents or []
        self.availability_checks: list[int] = []

    async def fetch_agent_availability(self, agent_id: int) -> str:
        self.availability_checks.append(agent_id)
        return self._availability.get(agent_id, "online")

    async def fetch_agents(self) -> list[AgentRecord]:
        return self._agents


def _controller(
    assigner: _FakeAssigner | _RaisingAssigner,
    store: _FakeStatusStoreAndPresence,
    fetcher: _FakePresenceFetcher,
    *,
    acw_enabled: bool = True,
) -> ACWController:
    return ACWController(
        _settings(acw_enabled=acw_enabled),
        assigner,
        custom_status_store=store,
        presence_store=store,
        presence_fetcher=fetcher,
    )


async def test_a_call_ending_puts_the_agent_into_acw():
    assigner = _FakeAssigner(agent_id=42)
    store = _FakeStatusStoreAndPresence()
    controller = _controller(assigner, store, _FakePresenceFetcher())

    agent_id = await controller.start_after_call(conversation_id=101)

    assert agent_id == 42
    assert assigner.calls == [101]
    assert store.native_writes == [(42, _catalogue_entry(ACW_STATUS_KEY).native)]
    assert store.events[-1].agent_id == 42
    assert store.events[-1].status == ACW_STATUS_KEY
    assert store.events[-1].source == "system"


async def test_an_agent_in_acw_is_not_routable():
    assigner = _FakeAssigner(agent_id=42)
    store = _FakeStatusStoreAndPresence()
    controller = _controller(assigner, store, _FakePresenceFetcher())

    await controller.start_after_call(conversation_id=101)

    entered_status = await store.get(store.events[-1].status)
    assert entered_status is not None
    assert entered_status.routable is False


async def test_an_agent_can_leave_acw_manually():
    assigner = _FakeAssigner(agent_id=42)
    store = _FakeStatusStoreAndPresence()
    controller = _controller(assigner, store, _FakePresenceFetcher())
    await controller.start_after_call(conversation_id=101)

    left = await controller.leave(42)

    assert left is True
    assert store.events[-1].status == ACW_EXIT_STATUS_KEY
    assert store.events[-1].source == "agent"
    assert store.events[-1].previous == ACW_STATUS_KEY


async def test_acw_auto_exits_after_the_timeout():
    store = _FakeStatusStoreAndPresence()
    controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher())
    t0 = datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC)
    await controller.enter(42, now=t0)

    # Not yet due: well inside the 120s timeout.
    still_due = await controller.expire_if_due(42, now=t0 + timedelta(seconds=30))
    assert still_due is False
    assert store.events[-1].status == ACW_STATUS_KEY

    # Past the timeout: auto-exits, attributed to the system, not the agent.
    exited = await controller.expire_if_due(42, now=t0 + timedelta(seconds=121))
    assert exited is True
    assert store.events[-1].status == ACW_EXIT_STATUS_KEY
    assert store.events[-1].source == "system"


async def test_the_acw_duration_is_recorded_as_a_presence_event():
    store = _FakeStatusStoreAndPresence()
    controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher())
    entered_at = datetime(2026, 8, 9, 9, 0, 0, tzinfo=UTC)
    left_at = entered_at + timedelta(seconds=90)

    await controller.enter(42, now=entered_at)
    await controller.leave(42, now=left_at)

    acw_events = [e for e in store.events if e.status == ACW_STATUS_KEY]
    assert len(acw_events) == 1
    # The duration is DERIVABLE from the two timestamped events -- exactly
    # PresenceEventStore's own convention (task 1) -- not stored anywhere
    # as a separate duration field.
    exit_event = store.events[-1]
    duration = exit_event.at - acw_events[0].at
    assert duration == timedelta(seconds=90)
    assert exit_event.previous == ACW_STATUS_KEY


async def test_acw_does_not_count_as_unavailable_for_the_threshold_alerts():
    assigner = _FakeAssigner(agent_id=42)
    store = _FakeStatusStoreAndPresence()
    controller = _controller(assigner, store, _FakePresenceFetcher())

    await controller.start_after_call(conversation_id=101)

    entered_status = await store.get(ACW_STATUS_KEY)
    assert entered_status is not None
    assert entered_status.counts_as_unavailable is False


async def test_an_agent_already_offline_is_not_moved_into_acw():
    assigner = _FakeAssigner(agent_id=42)
    store = _FakeStatusStoreAndPresence()
    fetcher = _FakePresenceFetcher(availability={42: "offline"})
    controller = _controller(assigner, store, fetcher)

    agent_id = await controller.start_after_call(conversation_id=101)

    assert agent_id is None
    assert store.native_writes == []
    assert store.events == []
    assert fetcher.availability_checks == [42]


async def test_the_flag_off_leaves_call_end_handling_unchanged():
    assigner = _FakeAssigner(agent_id=42)
    store = _FakeStatusStoreAndPresence()
    fetcher = _FakePresenceFetcher()
    controller = _controller(assigner, store, fetcher, acw_enabled=False)

    agent_id = await controller.start_after_call(conversation_id=101)

    assert agent_id is None
    # Completely unchanged: not even the assignee lookup happens -- the
    # exact "byte-identical" property this task's flag exists to protect.
    assert assigner.calls == []
    assert fetcher.availability_checks == []
    assert store.native_writes == []
    assert store.events == []


async def test_start_after_call_skips_when_resolve_assignee_fails():
    """Not one of the eight named tests, but the direct counterpart to
    `resolve_assignee`'s own fail-open contract: a Chatwoot outage during
    assignee resolution must not raise out of the call-end webhook."""
    store = _FakeStatusStoreAndPresence()
    controller = _controller(_RaisingAssigner(), store, _FakePresenceFetcher())

    agent_id = await controller.start_after_call(conversation_id=101)

    assert agent_id is None
    assert store.events == []


async def test_sweep_exits_every_agent_past_the_timeout():
    """Not one of the eight named tests -- covers the explicit "belt"
    sweep mechanism itself, restart-safe by construction since it re-reads
    the stored event timestamp rather than any in-process timer."""
    store = _FakeStatusStoreAndPresence()
    controller = _controller(_FakeAssigner(1), store, _FakePresenceFetcher())
    t0 = datetime(2026, 8, 9, 8, 0, 0, tzinfo=UTC)
    await controller.enter(1, now=t0)
    await controller.enter(2, now=t0)

    agents = [
        AgentRecord(id=1, name="A", availability_status="busy"),
        AgentRecord(id=2, name="B", availability_status="busy"),
    ]
    fetcher = _FakePresenceFetcher(agents=agents)
    controller = _controller(_FakeAssigner(1), store, fetcher)

    exited = await controller.sweep(now=t0 + timedelta(seconds=200))

    assert exited == 2
    assert (await store.latest(1)).status == ACW_EXIT_STATUS_KEY  # type: ignore[union-attr]
    assert (await store.latest(2)).status == ACW_EXIT_STATUS_KEY  # type: ignore[union-attr]


# --- FIX-77: an agent left on "Busy (On Call)" after a call ----------------
#
# Proton, 9 Dec 16:43 UTC (agent 9): ACW entered (native `busy`, event `acw`);
# 21 s later the poller saw Chatwoot report `offline` (auto_offline: no
# presence for 20 s once the browser closed) and appended a `poll` event. The
# latest event was no longer `acw`, so the timeout never fired, Chatwoot's
# stored availability stayed `busy`, and every later login showed the agent
# as `busy` -- the catalogue's "Busy (On Call)" -- until they changed it.


async def test_a_presence_blip_during_acw_does_not_strand_the_agent_on_busy():
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    await store.set_status(42, "available", now=t0 - timedelta(minutes=1))
    controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher({42: "busy"}))
    await controller.enter(42, now=t0)
    store.observe(42, "offline", t0 + timedelta(seconds=21))  # browser closed
    store.observe(42, "busy", t0 + timedelta(seconds=81))  # back: stored still busy

    exited = await controller.expire_if_due(42, now=t0 + timedelta(seconds=200))

    assert exited is True
    assert store.native_writes[-1] == (42, "online")
    assert store.events[-1].status == "available"
    assert store.events[-1].source == "system"


async def test_acw_exit_waits_while_chatwoot_reports_the_agent_offline():
    """Chatwoot says `offline` both for "no browser for 20 s" and for an agent
    who chose Offline in its own menu; the two cannot be told apart. Waiting
    until the agent is seen again (as `busy`: the ACW write is still stored)
    never overwrites a chosen Offline and still releases a stranded agent on
    their next login."""
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    fetcher = _FakePresenceFetcher({42: "offline"})
    controller = _controller(_FakeAssigner(42), store, fetcher)
    await controller.enter(42, now=t0)
    writes_before = list(store.native_writes)
    store.observe(42, "offline", t0 + timedelta(seconds=21))

    exited = await controller.expire_if_due(42, now=t0 + timedelta(seconds=200))

    assert exited is False
    assert store.native_writes == writes_before
    assert store.events[-1].status == "offline"


async def test_acw_exit_restores_the_status_from_before_the_call():
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    await store.set_status(42, "training", now=t0 - timedelta(minutes=5))
    controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher())
    await controller.enter(42, now=t0)

    exited = await controller.expire_if_due(42, now=t0 + timedelta(seconds=121))

    assert exited is True
    assert store.events[-1].status == "training"
    assert store.events[-1].source == "system"


async def test_acw_exit_never_restores_a_system_managed_status():
    """Before the call the log said `offline` (a poll), `online` (a poll) or
    `acw` (a second call): the first is not a status to land in, the second
    is the catalogue's `available`, the third would loop."""
    for before, expected in (("offline", "available"), ("online", "available")):
        store = _FakeStatusStoreAndPresence()
        t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
        store.observe(42, before, t0 - timedelta(minutes=5))
        controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher())
        await controller.enter(42, now=t0)
        await controller.enter(42, now=t0 + timedelta(seconds=1))  # previous = acw

        assert await controller.expire_if_due(42, now=t0 + timedelta(seconds=200)) is True
        assert store.events[-1].status == expected


async def test_a_status_the_agent_picks_during_acw_is_never_overwritten():
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher({42: "busy"}))
    await controller.enter(42, now=t0)
    await store.set_status(42, "break", now=t0 + timedelta(seconds=30))
    store.observe(42, "offline", t0 + timedelta(seconds=60))
    store.observe(42, "busy", t0 + timedelta(seconds=90))
    writes_before = list(store.native_writes)

    exited = await controller.expire_if_due(42, now=t0 + timedelta(seconds=500))

    assert exited is False
    assert store.native_writes == writes_before


async def test_a_native_online_change_during_acw_ends_it_without_a_write():
    """Chatwoot reporting `online` after ACW stored `busy` means someone
    changed the stored availability in Chatwoot itself: ACW is over."""
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    controller = _controller(_FakeAssigner(42), store, _FakePresenceFetcher({42: "busy"}))
    await controller.enter(42, now=t0)
    store.observe(42, "online", t0 + timedelta(seconds=30))
    store.observe(42, "busy", t0 + timedelta(seconds=90))
    writes_before = list(store.native_writes)

    assert await controller.expire_if_due(42, now=t0 + timedelta(seconds=500)) is False
    assert store.native_writes == writes_before


async def test_the_sweep_releases_an_agent_whose_acw_a_poll_event_masked():
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    await store.set_status(9, "available", now=t0 - timedelta(minutes=1))
    controller = _controller(_FakeAssigner(9), store, _FakePresenceFetcher())
    await controller.enter(9, now=t0)
    store.observe(9, "offline", t0 + timedelta(seconds=21))
    store.observe(9, "busy", t0 + timedelta(seconds=81))
    agents = [AgentRecord(id=9, name="Yuda", availability_status="busy")]
    fetcher = _FakePresenceFetcher(agents=agents)
    controller = _controller(_FakeAssigner(9), store, fetcher)

    exited = await controller.sweep(now=t0 + timedelta(seconds=200))

    assert exited == 1
    assert (await store.latest(9)).status == "available"  # type: ignore[union-attr]
    # The sweep already holds every agent's live status: no second lookup.
    assert fetcher.availability_checks == []


async def test_the_sweep_skips_the_history_read_for_an_ordinary_offline_agent():
    """The deep read only happens for an agent Chatwoot reports `busy` whose
    latest event is a poll -- not for the usual offline agent every tick."""
    store = _FakeStatusStoreAndPresence()
    t0 = datetime(2026, 12, 9, 16, 43, 34, tzinfo=UTC)
    store.observe(7, "offline", t0)
    reads: list[int] = []
    original = store.recent

    async def _counting_recent(agent_id: int, limit: int) -> list[PresenceEvent]:
        reads.append(agent_id)
        return await original(agent_id, limit)

    store.recent = _counting_recent  # type: ignore[method-assign]
    agents = [AgentRecord(id=7, name="Off", availability_status="offline")]
    controller = _controller(_FakeAssigner(7), store, _FakePresenceFetcher(agents=agents))

    assert await controller.sweep(now=t0 + timedelta(hours=1)) == 0
    assert reads == []


# --- the timeout sweeper's scheduler wiring (P6 task 11) ------------------


class _RecordingScheduler:
    def __init__(self) -> None:
        self.jobs: list[dict[str, object]] = []
        self.started = False

    def add_job(self, func: object, **kwargs: object) -> None:
        self.jobs.append(kwargs)

    def start(self) -> None:
        self.started = True


def test_the_acw_sweeper_does_not_exist_with_the_flag_off():
    """Flag off must mean no scheduler at all, not a scheduler that ticks and
    finds nothing: the latter still calls Chatwoot's agent list every minute on
    a tenant that never asked for After-Call-Work."""
    sched = _RecordingScheduler()
    controller = _controller(
        _FakeAssigner(1), _FakeStatusStoreAndPresence(), _FakePresenceFetcher()
    )

    result = start_acw_sweeper(
        _settings(acw_enabled=False), controller, scheduler=sched, job=lambda: None
    )

    assert result is None
    assert sched.jobs == []
    assert sched.started is False


def test_the_acw_sweeper_ticks_on_the_presence_poll_cadence():
    """One tunable for one class of work: the sweep is the same shape and cost
    as a presence-poller tick, so it reuses that interval rather than adding a
    second number for an operator to get wrong."""
    sched = _RecordingScheduler()
    settings = _settings()
    controller = _controller(
        _FakeAssigner(1), _FakeStatusStoreAndPresence(), _FakePresenceFetcher()
    )

    result = start_acw_sweeper(settings, controller, scheduler=sched, job=lambda: None)

    assert result is sched
    assert sched.started is True
    assert len(sched.jobs) == 1
    assert sched.jobs[0]["id"] == "acw_timeout_sweep"
    assert sched.jobs[0]["seconds"] == settings.presence_poll_seconds


# --- review-final I2, from THIS module's side of the boundary ----------------
#
# The fix lived in `CustomStatusStore.get`. These two tests do not take that on
# trust: they drive `ACWController` against the REAL store, with only Firestore
# and the Chatwoot availability PATCH faked at the edge, because the trap was
# exactly a seam between the two modules that each one's own suite looked green
# across.


class _RecordingWriter:
    """The Chatwoot `PATCH /agents/{id}` leg of `set_status`."""

    def __init__(self) -> None:
        self.writes: list[tuple[int, str]] = []

    async def set_availability(self, agent_id: int, native: str) -> bool:
        self.writes.append((agent_id, native))
        return True


class _CapturingSink:
    """`PresenceEventStore`'s two methods, so an appended event is visible."""

    def __init__(self) -> None:
        self.events: list[PresenceEvent] = []

    async def latest(self, agent_id: int) -> PresenceEvent | None:
        matches = [e for e in self.events if e.agent_id == agent_id]
        return matches[-1] if matches else None

    async def append(self, event: PresenceEvent) -> None:
        self.events.append(event)


class _AbsentSnapshot:
    """A document read that SUCCEEDED and found nothing -- the state of a
    tenant that never ran the seed, i.e. one with ACW on and custom statuses
    off."""

    exists = False

    def to_dict(self) -> dict[str, object] | None:
        return None


class _UnseededDocRef:
    def get(self) -> _AbsentSnapshot:
        return _AbsentSnapshot()


class _UnseededFirestore:
    def __init__(self, *a: object, **k: object) -> None:
        pass

    def collection(self, name: str) -> _UnseededFirestore:
        return self

    def document(self, key: str) -> _UnseededDocRef:
        return _UnseededDocRef()


class _UnreachableFirestore:
    def __init__(self, *a: object, **k: object) -> None:
        raise RuntimeError("firestore is unreachable")


def _real_store(writer: _RecordingWriter, sink: _CapturingSink) -> CustomStatusStore:
    return CustomStatusStore(_settings(), presence_store=sink, availability_writer=writer)


async def test_acw_entry_works_on_a_tenant_that_never_seeded_the_catalogue(monkeypatch):
    """`ACW_ENABLED=true` with `PRESENCE_CUSTOM_STATUSES_ENABLED=false` used to
    log `custom_status_set_unknown_key` + `acw_enter_failed` on every completed
    call, forever, because the `acw` document only existed if the flag-gated
    startup seed had written it. Nothing about ACW should require that flag:
    ACW is not a status an agent selects.
    """
    monkeypatch.setattr(
        "chatbot.features.routing.custom_status.firestore.Client", _UnseededFirestore
    )
    writer, sink = _RecordingWriter(), _CapturingSink()
    controller = ACWController(
        _settings(),
        _FakeAssigner(agent_id=42),
        custom_status_store=_real_store(writer, sink),
        presence_store=sink,
        presence_fetcher=_FakePresenceFetcher(),
    )

    with capture_logs() as logs:
        agent_id = await controller.start_after_call(conversation_id=101)

    assert agent_id == 42
    assert writer.writes == [(42, _catalogue_entry(ACW_STATUS_KEY).native)]
    assert [(e.agent_id, e.status, e.source) for e in sink.events] == [
        (42, ACW_STATUS_KEY, "system")
    ]
    logged = {entry.get("event") for entry in logs}
    assert "custom_status_set_unknown_key" not in logged
    assert "acw_enter_failed" not in logged


async def test_a_catalogue_outage_records_nothing_and_never_raises(monkeypatch):
    """The other half of the same boundary: an outage must still answer `None`
    (fail-open), and this module must handle that answer by writing nothing at
    all rather than by raising out of a call-end webhook. A presence event
    claiming wrap-up with no matching native Chatwoot write is worse than no
    wrap-up state, because `pick_agent` reads the native status.
    """
    monkeypatch.setattr(
        "chatbot.features.routing.custom_status.firestore.Client", _UnreachableFirestore
    )
    writer, sink = _RecordingWriter(), _CapturingSink()
    controller = ACWController(
        _settings(),
        _FakeAssigner(agent_id=42),
        custom_status_store=_real_store(writer, sink),
        presence_store=sink,
        presence_fetcher=_FakePresenceFetcher(),
    )

    with capture_logs() as logs:
        agent_id = await controller.start_after_call(conversation_id=101)

    assert agent_id is None
    assert writer.writes == []
    assert sink.events == []
    assert "acw_enter_failed" in {entry.get("event") for entry in logs}
