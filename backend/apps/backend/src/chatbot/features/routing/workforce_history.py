"""Task 34 (RFP 4.73, 4.69-2) -- agent attendance and After-Call Work over a period.

The workforce dashboard (`workforce_router.py`) answers "now" and "today".
Supervisors also need any period: per agent, the days they worked, the first
sign-in and last sign-out of each day, minutes in each status, and minutes in
After-Call Work. Two endpoints, both behind ``WORKFORCE_HISTORY_ENABLED``
(off: neither is mounted, and each also answers 404 to a direct in-process
caller):

``POST /routing/presence/session`` -- the SPA posts ``{"event": "login"}``
once per fresh session and ``{"event": "logout"}`` just before the sign-out
request. Recorded in `AgentSessionStore` (collection ``agent_sessions``),
never in ``presence_events``: see `session_store.py` for why a login written
to the presence log would change routing. Gated by
``presence.set_own_status`` -- the permission the default Agent role
already carries to set its own status, since recording your own sign-in is
the same kind of act.

**The agent is the caller, never the body.** The id comes from the Chatwoot
session triplet, resolved by the same `TokenValidator` RBAC uses (or, with
RBAC off, the app's single fallback validator -- the shared secret proves a
service, not a person). A body naming any ``agent_id`` is refused (422)
rather than ignored, so a client that tries is told so. No session, or one
Chatwoot does not recognise: 401, nothing written. The timestamp is the
backend's clock at receipt, never one the browser supplies.

``GET /admin/workforce/history?from=YYYY-MM-DD&to=YYYY-MM-DD`` -- gated by
``workforce.view`` like the live dashboard. Days are Kuala Lumpur days,
both ends inclusive, at most `MAX_PERIOD_DAYS`; ``from`` after ``to``, a
missing or malformed date, or a longer period is a 400.

How each number is derived, and when it is null rather than zero:

* **Minutes per status** come from the presence log alone: each event opens
  a segment that runs to the next event (or to now / the period's end), and
  the status already in force when the period opens is carried in. Segments
  are clipped to each KL day, so a status held over local midnight is split
  between the two days. A day's minutes are **null** where the log says
  nothing about that day (before the agent's first-ever event, or after
  now) -- not ``{}`` and not zero.
* **ACW minutes** are the minutes in the ``acw`` status (`ACW_STATUS_KEY`);
  null exactly when the day's minutes are null, otherwise a measured number,
  ``0.0`` included.
* **First login / last logout** come from the session log alone: the
  earliest sign-in and the latest sign-out recorded that KL day, as KL ISO
  timestamps. **No logout is ever inferred** from an ``offline`` status or
  from the last status of the day: an agent who closes the laptop has no
  sign-out, and the column says so with null.
* **Worked** -- a KL day with a sign-in or any presence event. A day covered
  only by a status carried in from earlier has minutes but is not a worked
  day. **Working days** counts worked days, and is null (never 0) when
  nothing at all was recorded for the agent in the period.

**Which agents are listed.** Every agent on the Chatwoot account now
(`PresenceFetcher.fetch_agents`), each with its row whether or not anything
was recorded -- a known agent with nothing recorded is listed with nulls,
never zeros. An agent no longer on the account is omitted: the reads are
bounded by agent (see below), so finding them would need a scan of every
agent's history. An empty roster is a 503, not an empty report:
`fetch_agents()` returns ``[]`` when Chatwoot fails, and an account always
has at least its owner.

**Bounded reads.** Per listed agent, three Firestore queries, each bounded by
agent AND time: `PresenceEventStore.window` (the carried event -- a
fixed-size lookup -- and the period's events, both ends in the query) and
`AgentSessionStore.between`. Indexes: ``presence_events (agent_id ASC, at
DESC)`` already exists; ``agent_sessions (agent_id ASC, at DESC)`` is new and
must be provisioned per tenant (the gcloud command is in
``deploy/tenants/example.env``). A failed read -- a missing index included --
is a 503 for the whole report, never a period of blanks that reads as
"nobody worked".
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol
from zoneinfo import ZoneInfo

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from chatbot.features.authz.deps import require_permission
from chatbot.features.authz.identity import TokenValidator
from chatbot.features.routing.acw import ACW_STATUS_KEY
from chatbot.features.routing.custom_status import build_custom_status_store
from chatbot.features.routing.presence import AgentRecord, PresenceFetcher
from chatbot.features.routing.presence_store import PresenceEvent, build_presence_event_store
from chatbot.features.routing.session_store import SessionEvent, build_agent_session_store
from chatbot.features.routing.status_router import SET_OWN_STATUS_PERMISSION
from chatbot.features.routing.workforce_router import _resolve_status_label

if TYPE_CHECKING:
    from collections.abc import Callable

    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.features.routing.custom_status import CustomStatus
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

KL_TIMEZONE = "Asia/Kuala_Lumpur"
_KL = ZoneInfo(KL_TIMEZONE)

MAX_PERIOD_DAYS = 92
"""A quarter. Each listed agent costs three bounded Firestore reads whatever
the length, but the payload is one row per agent per day."""

_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_NOTES = {
    "days": "Kuala Lumpur days, both ends of the period included.",
    "worked": "A day with a sign-in or any status change.",
    "minutes": (
        "From the status log, clipped to each day. Null where no status was "
        "known for the day (before the agent's first status, or after now)."
    ),
    "last_logout": (
        "The last sign-out recorded that day; null when none was recorded. "
        "Never taken from a status: closing the browser records no sign-out."
    ),
    "agents": ("Agents on the account now. An agent removed from the account is not listed."),
}


class PeriodError(ValueError):
    """A `from`/`to` pair the history refuses -- always a 400."""


def parse_period(start: str | None, end: str | None) -> tuple[date, date]:
    """`(first, last)` KL days, both inclusive, or `PeriodError`.

    Strict ``YYYY-MM-DD`` only: `date.fromisoformat` alone would also take
    ``20261208`` and ISO week dates, which no caller of this endpoint means.
    """
    if not start or not end:
        raise PeriodError("from and to are required, as YYYY-MM-DD")
    if not _ISO_DAY.match(start) or not _ISO_DAY.match(end):
        raise PeriodError("from and to must be dates as YYYY-MM-DD")
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError as e:
        raise PeriodError("from and to must be real dates as YYYY-MM-DD") from e
    if first > last:
        raise PeriodError("from must not be after to")
    if (last - first).days + 1 > MAX_PERIOD_DAYS:
        raise PeriodError(f"the period may cover at most {MAX_PERIOD_DAYS} days")
    return first, last


def kl_midnight(day: date) -> datetime:
    """00:00 Kuala Lumpur time on `day`, as a UTC instant."""
    return datetime.combine(day, time.min, tzinfo=_KL).astimezone(UTC)


def _kl_iso(at: datetime) -> str:
    return at.astimezone(_KL).isoformat()


def _to_minutes(seconds: float) -> float:
    return round(seconds / 60, 1)


@dataclass(frozen=True)
class _Segment:
    status: str
    start: datetime
    end: datetime


def _segments(
    carried: PresenceEvent | None,
    events: list[PresenceEvent],
    *,
    start: datetime,
    end: datetime,
) -> list[_Segment]:
    """One segment per event, running to the next event's `at` (the last to
    `end`), clamped to `[start, end)`. `carried` opens the first segment at
    `start` -- without it the period's first morning would be lost."""
    timeline = ([carried] if carried is not None else []) + list(events)
    segments: list[_Segment] = []
    for i, event in enumerate(timeline):
        seg_start = max(event.at, start)
        seg_end = min(timeline[i + 1].at if i + 1 < len(timeline) else end, end)
        if seg_end > seg_start:
            segments.append(_Segment(event.status, seg_start, seg_end))
    return segments


def summarise_agent(
    agent: AgentRecord,
    *,
    days: list[date],
    carried: PresenceEvent | None,
    events: list[PresenceEvent],
    sessions: list[SessionEvent],
    now: datetime,
) -> dict[str, Any]:
    """One agent's history row. Pure: every read happened before this call.

    See the module docstring for each field's derivation and null rule.
    Totals are summed from raw seconds and rounded once, so they never drift
    from the days by accumulated rounding.
    """
    period_start = kl_midnight(days[0])
    measured_end = min(now, kl_midnight(days[-1] + timedelta(days=1)))
    segments = _segments(carried, events, start=period_start, end=measured_end)
    first_known = carried if carried is not None else (events[0] if events else None)
    covered_from = max(first_known.at, period_start) if first_known is not None else None

    rows: list[dict[str, Any]] = []
    totals: dict[str, float] = {}
    measured_any = False
    for day in days:
        day_start, day_end = kl_midnight(day), kl_midnight(day + timedelta(days=1))

        seconds: dict[str, float] | None = None
        if covered_from is not None and max(day_start, covered_from) < min(day_end, measured_end):
            seconds = {}
            for seg in segments:
                overlap = (min(seg.end, day_end) - max(seg.start, day_start)).total_seconds()
                if overlap > 0:
                    seconds[seg.status] = seconds.get(seg.status, 0.0) + overlap
            measured_any = True
            for key, value in seconds.items():
                totals[key] = totals.get(key, 0.0) + value

        def _in_day(at: datetime, start: datetime = day_start, stop: datetime = day_end) -> bool:
            return start <= at < stop

        logins = [s.at for s in sessions if s.event == "login" and _in_day(s.at)]
        logouts = [s.at for s in sessions if s.event == "logout" and _in_day(s.at)]
        rows.append(
            {
                "date": day.isoformat(),
                "worked": bool(logins) or any(_in_day(e.at) for e in events),
                "first_login": _kl_iso(min(logins)) if logins else None,
                "last_logout": _kl_iso(max(logouts)) if logouts else None,
                "minutes_by_status": (
                    None
                    if seconds is None
                    else {key: _to_minutes(value) for key, value in seconds.items()}
                ),
                "acw_minutes": (
                    None if seconds is None else _to_minutes(seconds.get(ACW_STATUS_KEY, 0.0))
                ),
            }
        )

    recorded = bool(events) or bool(sessions)
    return {
        "agent_id": agent.id,
        "name": agent.name,
        "email": agent.email,
        "working_days": sum(1 for row in rows if row["worked"]) if recorded else None,
        "minutes_by_status": (
            {key: _to_minutes(value) for key, value in totals.items()} if measured_any else None
        ),
        "acw_minutes": _to_minutes(totals.get(ACW_STATUS_KEY, 0.0)) if measured_any else None,
        "days": rows,
    }


class _AgentDirectory(Protocol):
    async def fetch_agents(self) -> list[AgentRecord]: ...


class _PresenceWindow(Protocol):
    async def window(
        self, agent_id: int, start: datetime, end: datetime
    ) -> tuple[PresenceEvent | None, list[PresenceEvent]]: ...


class _SessionLog(Protocol):
    async def append(self, event: SessionEvent) -> None: ...

    async def between(
        self, agent_id: int, start: datetime, end: datetime
    ) -> list[SessionEvent]: ...


class _StatusCatalogue(Protocol):
    async def get(self, key: str) -> CustomStatus | None: ...


class _IdentityResolver(Protocol):
    async def resolve_user_id(self, access_token: str, client: str, uid: str) -> int | None: ...


async def _history_report(
    first: date,
    last: date,
    *,
    now: datetime,
    fetcher: _AgentDirectory,
    presence: _PresenceWindow,
    sessions: _SessionLog,
    statuses: _StatusCatalogue,
) -> dict[str, Any]:
    """Read every listed agent's period (concurrently, each read bounded by
    agent and time) and build the response. Any failed read is a 503."""
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    period_start, period_end = kl_midnight(first), kl_midnight(last + timedelta(days=1))

    try:
        agents = await fetcher.fetch_agents()
    except Exception as e:
        _log.error("workforce_history_fetch_agents_failed", error=str(e))
        agents = []
    if not agents:
        raise HTTPException(status_code=503, detail="The agent list could not be read from the CRM")

    async def _read(agent: AgentRecord) -> tuple[Any, list[SessionEvent]]:
        return await asyncio.gather(
            presence.window(agent.id, period_start, period_end),
            sessions.between(agent.id, period_start, period_end),
        )

    try:
        reads = await asyncio.gather(*(_read(agent) for agent in agents))
    except Exception as e:
        _log.error("workforce_history_read_failed", error=str(e))
        raise HTTPException(
            status_code=503, detail="The attendance history could not be read"
        ) from e

    rows = [
        summarise_agent(
            agent,
            days=days,
            carried=window[0],
            events=window[1],
            sessions=agent_sessions,
            now=now,
        )
        for agent, (window, agent_sessions) in zip(agents, reads, strict=True)
    ]

    keys = sorted({key for row in rows for key in (row["minutes_by_status"] or {})})
    status_rows = []
    for key in keys:
        label, color = await _resolve_status_label(statuses, key)
        status_rows.append({"key": key, "label": label, "color": color})

    return {
        "from": first.isoformat(),
        "to": last.isoformat(),
        "timezone": KL_TIMEZONE,
        "generated_at": now.isoformat(),
        "statuses": status_rows,
        "notes": _NOTES,
        "agents": rows,
    }


class SessionBody(BaseModel):
    """`extra="forbid"`: a body naming an `agent_id` (or anything else) is a
    422, so a client that tries to record for someone else is told so."""

    model_config = ConfigDict(extra="forbid")

    event: Literal["login", "logout"]


def build_workforce_history_router(
    settings: Settings,
    authz_repo: AuthzRepository | None = None,
    validator: TokenValidator | None = None,
    *,
    session_validator: _IdentityResolver | None = None,
    presence_fetcher: _AgentDirectory | None = None,
    presence_store: _PresenceWindow | None = None,
    session_store: _SessionLog | None = None,
    status_store: _StatusCatalogue | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> APIRouter:
    """Both Task 34 endpoints. Collaborators default to the real stores, the
    same factory shape as `build_workforce_router`.

    `validator` is RBAC's (None with RBAC off, when `require_permission`
    falls back to the shared secret). `session_validator` is the app's one
    fallback validator, used to identify the caller of the session endpoint
    when RBAC is off.
    """
    router = APIRouter(tags=["workforce-history"])
    view_workforce = require_permission(
        "workforce.view", repo=authz_repo, validator=validator, settings=settings
    )
    set_own = require_permission(
        SET_OWN_STATUS_PERMISSION, repo=authz_repo, validator=validator, settings=settings
    )
    identity: _IdentityResolver = validator or session_validator or TokenValidator(settings)
    fetcher: _AgentDirectory = presence_fetcher or PresenceFetcher(settings)
    presence: _PresenceWindow = presence_store or build_presence_event_store(settings)
    sessions: _SessionLog = session_store or build_agent_session_store(settings)
    statuses: _StatusCatalogue = status_store or build_custom_status_store(settings)
    clock: Callable[[], datetime] = now_fn or (lambda: datetime.now(UTC))

    def _require_enabled() -> None:
        if not settings.workforce_history_enabled:
            raise HTTPException(status_code=404, detail="Not Found")

    @router.post("/routing/presence/session", dependencies=[Depends(set_own)])
    async def record_session(
        body: SessionBody,
        x_chatwoot_access_token: str | None = Header(default=None),
        x_chatwoot_client: str | None = Header(default=None),
        x_chatwoot_uid: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Record the caller's sign-in or sign-out. The browser fires this and
        never waits on the answer, so every failure is a plain status code."""
        _require_enabled()
        if not x_chatwoot_access_token or not x_chatwoot_client or not x_chatwoot_uid:
            raise HTTPException(status_code=401, detail="Chatwoot session required")
        agent_id = await identity.resolve_user_id(
            x_chatwoot_access_token, x_chatwoot_client, x_chatwoot_uid
        )
        if agent_id is None:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        event = SessionEvent(agent_id=agent_id, event=body.event, at=clock())
        try:
            await sessions.append(event)
        except Exception as e:
            _log.error("agent_session_append_failed", agent_id=agent_id, error=str(e))
            raise HTTPException(
                status_code=503, detail="The sign-in log is unavailable; nothing was recorded"
            ) from e
        _log.info("agent_session_recorded", agent_id=agent_id, session_event=body.event)
        return {
            "status": "ok",
            "agent_id": agent_id,
            "event": body.event,
            "at": event.at.isoformat(),
        }

    @router.get("/admin/workforce/history", dependencies=[Depends(view_workforce)])
    async def workforce_history(
        start: str | None = Query(default=None, alias="from"),
        end: str | None = Query(default=None, alias="to"),
    ) -> dict[str, Any]:
        _require_enabled()
        try:
            first, last = parse_period(start, end)
        except PeriodError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return await _history_report(
            first,
            last,
            now=clock(),
            fetcher=fetcher,
            presence=presence,
            sessions=sessions,
            statuses=statuses,
        )

    return router
