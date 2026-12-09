"""P6 task 5 -- After-Call-Work (ACW): a first-class presence state entered
automatically when a phone call ends, and exited by the agent or by a
timeout. Requirement 4.69 also asks for average-handling-time; that half
stays blocked on the missing call-queue instrumentation and is
deliberately NOT attempted here.

**Which agent gets ACW.** The phone call-end webhook (Twilio's
``<Dial action>`` callback) knows a ``CallSid`` and a dialled number, never
an agent id -- Phase 1's handoff dials a static hunt-group number with no
per-agent identity (see ``features/chat/phone/handoff_target.py``). This
module resolves the agent from the conversation's CURRENT Chatwoot assignee
at call-end time instead of guessing: ``start_after_call`` looks the ticket
up via the caller-supplied ``_AssigneeResolver`` (``RoutingAssigner.
resolve_assignee`` in production), and when there is no assignee it logs and
skips -- no ACW is entered, nothing is guessed.

**Restart safety (the reason ``ACW_TIMEOUT_SECONDS`` exists at all).** ACW's
timeout is derived, not scheduled: entering ACW appends a single
``PresenceEvent`` (via ``CustomStatusStore.set_status``, so the native
Chatwoot write and the event append happen in the catalogue's usual
ordering) carrying a real wall-clock timestamp. Whether that event is
"expired" is a pure function of ``now - event.at`` computed fresh on every
call to ``expire_if_due``/``sweep`` -- there is no ``asyncio.create_task``
sleeper, timer thread, or in-memory scheduler anywhere in this file. A
process restart loses no state because there was never any in-process state
to lose: any process -- the one that handled the call, a restarted
replacement, or an unrelated worker running ``sweep()`` on its own
schedule -- reads the same ``PresenceEventStore`` and reaches the identical
answer. This is also why the "enter" and "exit" paths are careful to always
go through ``CustomStatusStore``/``PresenceEventStore`` rather than any
local cache.

Two mechanisms both rely on that same derived check, per the task brief's
"derivable read, explicit sweep as the belt to that braces":

- ``expire_if_due(agent_id)`` -- call this from anywhere that is about to
  look at one agent's status (e.g. before assigning them new work): if
  they've been in ``acw`` longer than ``settings.acw_timeout_seconds``,
  it exits them -- back to the status they had before the call -- and
  returns ``True``. "In ``acw``" includes an ACW period the presence
  poller's observations have landed on top of (FIX-77; see its docstring).
- ``sweep()`` -- the explicit belt: iterates every Chatwoot agent (via the
  injected ``_PresenceProbe.fetch_agents``) and calls ``expire_if_due`` on
  each. ``start_acw_sweeper`` (bottom of this file) puts it on the presence
  poller's own cadence, which is what turns the worst-case detection window
  from "whenever something next looks at that agent" into a fixed interval.

This module is inert unless ``settings.acw_enabled`` is True: both
``start_after_call`` (the call-end entry point) and, for defense in depth,
``enter`` check the flag/agent-state before writing anything.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from apscheduler.schedulers.background import BackgroundScheduler

from chatbot.features.routing.custom_status import (
    SYSTEM_MANAGED_KEYS,
    build_custom_status_store,
    catalogue_key_for,
)
from chatbot.features.routing.presence import AgentRecord, PresenceFetcher
from chatbot.features.routing.presence_store import (
    PresenceEvent,
    build_presence_event_store,
)

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# The seeded catalogue key entered automatically on call-end (task-2
# report). Never chosen by an agent directly.
ACW_STATUS_KEY = "acw"
# Where a manual exit lands, and where the auto exit lands when there is no
# pre-call status to restore (FIX-77: see `expire_if_due`). "available" is
# the sole routable, native "online" status in the seeded catalogue -- the
# ordinary resting state.
ACW_EXIT_STATUS_KEY = "available"
# The one native value that means "gone for the day" -- see enter()'s
# docstring for why this specific value (not any custom-status key) is
# checked.
_OFFLINE = "offline"
# FIX-77: how far back `expire_if_due` looks for the `acw` event that
# presence-poller observations landed on top of. The poller appends only on a
# change, so each poll event is one real flip -- this is dozens of logins and
# logouts deep (proton's stranded agent had 16 by the next day) -- and the
# read happens only for an agent Chatwoot currently reports `busy` whose
# latest event is a poll (see `expire_if_due`), at most once per sweep tick.
_ACW_LOOKBACK_EVENTS = 50
# Native values the poller may observe while ACW's stored `busy` is still in
# place: `busy` (agent present) and `offline` (auto_offline: no browser
# presence for 20 s). Anything else -- `online` -- means the stored
# availability was changed in Chatwoot itself, so ACW is already over.
_CONSISTENT_WITH_ACW = frozenset({"busy", _OFFLINE})
_POLL = "poll"


class _AssigneeResolver(Protocol):
    """The one method this module needs from `RoutingAssigner` (task 5's
    addition there). Kept as a narrow structural protocol so tests can
    inject a lightweight fake instead of a real Chatwoot-backed assigner.
    """

    async def resolve_assignee(self, conversation_id: int) -> int | None: ...


class _StatusCatalogue(Protocol):
    """The one `CustomStatusStore` method this module depends on.

    Deliberately does NOT include `get`: nothing here looks a status up
    itself. Whether `acw`/`available` exist, and what happens when the
    catalogue cannot be read, are decisions that belong inside the store (see
    `CustomStatusStore.set_status`/`get`), and duplicating the lookup here
    would mean two places to keep in step about what an absent document means.
    """

    async def set_status(
        self, agent_id: int, key: str, *, source: str = "agent", now: datetime | None = None
    ) -> bool: ...


class _PresenceReader(Protocol):
    """The two `PresenceEventStore` methods the timeout check depends on."""

    async def latest(self, agent_id: int) -> PresenceEvent | None: ...

    async def recent(self, agent_id: int, limit: int) -> list[PresenceEvent]: ...


class _PresenceProbe(Protocol):
    """The two `PresenceFetcher` methods this module depends on: a
    single-agent live-status check (offline guard) and the full agent list
    (the sweep's candidate set)."""

    async def fetch_agent_availability(self, agent_id: int) -> str: ...

    async def fetch_agents(self) -> list[AgentRecord]: ...


class ACWController:
    """Enter/exit After-Call-Work, routed entirely through the existing
    custom-status catalogue and presence-event store rather than any
    status string or write path invented here.
    """

    def __init__(
        self,
        settings: Settings,
        assigner: _AssigneeResolver,
        custom_status_store: _StatusCatalogue | None = None,
        presence_store: _PresenceReader | None = None,
        presence_fetcher: _PresenceProbe | None = None,
    ) -> None:
        self._settings = settings
        self._assigner = assigner
        self._custom_status_store: _StatusCatalogue = (
            custom_status_store or build_custom_status_store(settings)
        )
        self._presence_store: _PresenceReader = presence_store or build_presence_event_store(
            settings
        )
        self._presence_fetcher: _PresenceProbe = presence_fetcher or PresenceFetcher(settings)

    async def start_after_call(
        self, conversation_id: int, *, now: datetime | None = None
    ) -> int | None:
        """Call-end entry point (task 5's "which agent" resolution).

        Resolves the agent from the conversation's CURRENT Chatwoot
        assignee; when there is none (or the lookup fails), logs and skips
        -- no ACW is entered, nothing is guessed. Gated on
        ``settings.acw_enabled`` so a tenant with the flag off never even
        resolves an assignee, matching this task's "flag off leaves call-end
        handling completely unchanged" requirement. Never raises: every
        step is best-effort, matching the call-end webhook's own
        invariant that this must not affect the caller's TwiML.

        Returns the agent id actually entered into ACW, or ``None`` when
        nothing happened (flag off, no assignee, agent already offline, or
        the write failed).
        """
        if not self._settings.acw_enabled:
            return None
        try:
            agent_id = await self._assigner.resolve_assignee(conversation_id)
        except Exception as e:
            _log.error("acw_resolve_assignee_failed", conversation_id=conversation_id, error=str(e))
            return None
        if agent_id is None:
            _log.info("acw_no_assignee_skipped", conversation_id=conversation_id)
            return None
        entered = await self.enter(agent_id, now=now)
        return agent_id if entered else None

    async def enter(self, agent_id: int, *, now: datetime | None = None) -> bool:
        """Put `agent_id` into ACW, unless they are already offline.

        An agent who hung up and went home must not be resurrected into a
        wrap-up state -- checked against Chatwoot's LIVE native
        ``availability_status`` (not any locally cached/derived value),
        matching this package's standing rule that the native status is the
        real gate (`custom_status.py`'s own docstring). A failed check
        fails open (treated as not-offline) so a Chatwoot blip does not
        block ordinary ACW entry -- worst case is one avoidable ACW entry
        for an agent who happened to already be offline, not a silently
        dropped wrap-up state for one who is still online.

        **What a `False` means, since review-final I2.** `set_status` used to
        answer `False` on a tenant that had ACW on but custom statuses off,
        because the `acw` catalogue document only existed if the startup seed
        (gated on `presence_custom_statuses_enabled`) had run -- so every
        completed call logged `custom_status_set_unknown_key` then
        `acw_enter_failed` and nothing else ever happened. `CustomStatusStore.get`
        now answers from the shipped `SEED_STATUSES` definition when a document
        is absent on a *successful* read, so `acw` resolves on an unseeded
        tenant and ACW no longer depends on that flag at all. `False` therefore
        now means what it says: the native Chatwoot write was refused, or the
        catalogue genuinely could not be read (an outage still resolves to
        `None`, which `set_status` still treats as "unknown key"). Either way
        nothing has been written -- `set_status` appends only after the native
        write lands -- so logging and returning is the correct, complete
        response here: no presence event claims wrap-up, the agent stays
        routable, and the next call ending tries again.
        """
        try:
            current = await self._presence_fetcher.fetch_agent_availability(agent_id)
        except Exception as e:
            _log.error("acw_availability_check_failed", agent_id=agent_id, error=str(e))
            current = None
        if current == _OFFLINE:
            _log.info("acw_agent_already_offline_skipped", agent_id=agent_id)
            return False
        ok = await self._custom_status_store.set_status(
            agent_id, ACW_STATUS_KEY, source="system", now=now
        )
        if not ok:
            _log.error("acw_enter_failed", agent_id=agent_id)
        return ok

    async def leave(
        self,
        agent_id: int,
        *,
        source: str = "agent",
        now: datetime | None = None,
        key: str = ACW_EXIT_STATUS_KEY,
    ) -> bool:
        """Exit ACW to `key` (default `available`). `source` distinguishes an
        agent's own action (default) from the auto-exit timeout
        (`expire_if_due` passes `source="system"` and the status the agent
        had before the call)."""
        return await self._custom_status_store.set_status(agent_id, key, source=source, now=now)

    async def expire_if_due(
        self, agent_id: int, *, now: datetime | None = None, observed: str | None = None
    ) -> bool:
        """Derived timeout check: True (and auto-exits) when `agent_id` is
        still in an ACW period that has run longer than
        `settings.acw_timeout_seconds`. Computed fresh from the stored event
        timestamp every call -- see the module docstring for why this is what
        makes ACW's timeout survive a process restart.

        **Still in ACW (FIX-77).** Usually the latest event is the `acw` one.
        But the presence poller appends what it *observes* on top of it:
        Chatwoot reports `offline` for an auto_offline agent with no browser
        presence for 20 s (closed tab, sleeping laptop, network blip), then
        `busy` again when they return -- ACW's own stored availability.
        Neither changes what Chatwoot has stored, so that ACW period is still
        in force; checking only "latest is `acw`" left those agents on
        Chatwoot `busy` -- the catalogue's "Busy (On Call)" -- for good
        (proton, agent 9, 9 Dec). So when the latest event is such a poll
        observation, this looks back past poll events to the last DELIBERATE
        write (agent/admin/system): if that is `acw`, ACW is still running.
        A deliberate write after it (the agent picked a status) or a polled
        `online` (the stored value was changed in Chatwoot itself) ends the
        search with nothing to do -- a status someone chose is never
        overwritten.

        **Never while offline.** Chatwoot's `offline` is the same for "no
        browser" and "chose Offline in Chatwoot's own menu", so a masked ACW
        is exited only once the agent is seen again as `busy` (their next
        login, at the next sweep tick). `observed` is that live status when
        the caller already has it (the sweep does); otherwise it is fetched,
        and a failed fetch waits for the next tick. The ordinary path (latest
        event is `acw`) makes no such check, exactly as before.

        **Where it lands.** The status from before the call: the `acw`
        event's `previous`, mapped to a catalogue key (`online` ->
        `available`). A system-managed value there (`offline`, a second
        `acw`) or none at all lands on `available`, as before; so does a
        restore Chatwoot refuses (e.g. a status since removed).
        """
        now = now or datetime.now(UTC)
        acw_event = await self._acw_in_force(agent_id, observed)
        if acw_event is None:
            return False
        elapsed_seconds = (now - acw_event.at).total_seconds()
        if elapsed_seconds < self._settings.acw_timeout_seconds:
            return False
        resume = _resume_key(acw_event.previous)
        if await self.leave(agent_id, source="system", now=now, key=resume):
            return True
        if resume == ACW_EXIT_STATUS_KEY:
            return False
        _log.warning("acw_restore_previous_failed", agent_id=agent_id, key=resume)
        return await self.leave(agent_id, source="system", now=now)

    async def _acw_in_force(self, agent_id: int, observed: str | None) -> PresenceEvent | None:
        """The `acw` event `agent_id` is still in, or None (`expire_if_due`)."""
        latest = await self._presence_store.latest(agent_id)
        if latest is None:
            return None
        if latest.status == ACW_STATUS_KEY:
            return latest
        if latest.source != _POLL or latest.status not in _CONSISTENT_WITH_ACW:
            return None
        if not await self._seen_busy(agent_id, observed):
            return None
        return await self._open_acw_event(agent_id)

    async def _seen_busy(self, agent_id: int, observed: str | None) -> bool:
        if observed is None:
            try:
                observed = await self._presence_fetcher.fetch_agent_availability(agent_id)
            except Exception as e:
                _log.error("acw_availability_check_failed", agent_id=agent_id, error=str(e))
                return False
        return observed == "busy"

    async def _open_acw_event(self, agent_id: int) -> PresenceEvent | None:
        """The `acw` event still in force under a run of poll observations,
        or None (see `expire_if_due`). Bounded by `_ACW_LOOKBACK_EVENTS`."""
        for event in await self._presence_store.recent(agent_id, _ACW_LOOKBACK_EVENTS):
            if event.source == _POLL:
                if event.status in _CONSISTENT_WITH_ACW:
                    continue
                return None
            return event if event.status == ACW_STATUS_KEY else None
        return None

    async def sweep(self, *, now: datetime | None = None) -> int:
        """Belt-and-braces sweep: check every known Chatwoot agent for an
        expired ACW window and auto-exit them. Returns how many agents were
        exited. Safe to call from any process on any schedule -- see the
        module docstring; this does not itself run on a timer.
        """
        now = now or datetime.now(UTC)
        try:
            agents = await self._presence_fetcher.fetch_agents()
        except Exception as e:
            _log.error("acw_sweep_fetch_agents_failed", error=str(e))
            return 0
        exited = 0
        for agent in agents:
            try:
                if await self.expire_if_due(agent.id, now=now, observed=agent.availability_status):
                    exited += 1
            except Exception as e:
                _log.error("acw_sweep_agent_failed", agent_id=agent.id, error=str(e))
        return exited


def _resume_key(previous: str | None) -> str:
    """What ACW's timeout restores: the status from before the call (see
    `expire_if_due`), never a system-managed one."""
    if not previous:
        return ACW_EXIT_STATUS_KEY
    key = catalogue_key_for(previous)
    if key in SYSTEM_MANAGED_KEYS:
        return ACW_EXIT_STATUS_KEY
    return key


def build_acw_controller(settings: Settings, assigner: _AssigneeResolver) -> ACWController:
    """Wiring-wave factory: `assigner` should be the same
    `RoutingAssigner(settings)` instance the tenant already constructs for
    `/routing/assign` (see `main.py`'s `_routing_assigner`) -- there is no
    reason to construct a second one.
    """
    return ACWController(settings, assigner)


def run_acw_sweep_job(settings: Settings, controller: ACWController) -> int:
    """Run one ACW timeout sweep from a synchronous scheduler context.

    ``BackgroundScheduler`` calls plain sync functions; ``sweep`` is async
    because the presence store is. ``asyncio.run`` bridges that, the same
    solution ``run_presence_poll_job``/``run_sweep_job`` use elsewhere in
    this package. Wrapped in its own try/except on top of ``sweep``'s own
    per-agent guards, so nothing here can crash the scheduler thread or stop
    the next tick.
    """
    if not settings.acw_enabled:
        return 0
    try:
        return asyncio.run(controller.sweep())
    except Exception as e:  # pragma: no cover - defensive; sweep() never raises
        _log.error("acw_sweep_job_failed", error=str(e))
        return 0


def start_acw_sweeper(
    settings: Settings,
    controller: ACWController,
    *,
    scheduler: Any | None = None,
    job: Callable[[], object] | None = None,
) -> Any | None:
    """Put ``ACWController.sweep`` on a timer when ACW is enabled; else
    return ``None`` without creating a scheduler at all.

    The timeout itself is derived and self-heals on the next read of that
    agent's status (see the module docstring), so correctness does not
    depend on this sweeper existing -- it exists to bound the *detection*
    window. Without it, an agent who forgot to leave ACW is only released
    when something happens to look at them, which on a quiet queue can be
    a long time; with it, the bound is one tick.

    Ticks at ``settings.presence_poll_seconds`` rather than a cadence of its
    own: the sweep is a cheap Firestore read per agent on top of one
    ``fetch_agents`` call, exactly the same shape and cost as the presence
    poller's own tick, and a second tunable for the same class of work would
    only be another number to get wrong. ``scheduler``/``job`` are
    injectable, matching ``start_presence_poller``/``start_routing_sweeper``.
    """
    if not settings.acw_enabled:
        return None
    sched = scheduler or BackgroundScheduler()
    run = job or (lambda: run_acw_sweep_job(settings, controller))
    sched.add_job(
        run,
        trigger="interval",
        seconds=settings.presence_poll_seconds,
        id="acw_timeout_sweep",
        replace_existing=True,
    )
    sched.start()
    _log.info("acw_sweeper_started", interval_seconds=settings.presence_poll_seconds)
    return sched
