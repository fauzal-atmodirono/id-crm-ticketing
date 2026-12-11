"""Task 34 (RFP 4.73, 4.69-2) -- agent attendance and After-Call Work over a period.

Two endpoints, both behind WORKFORCE_HISTORY_ENABLED:

* ``POST /routing/presence/session`` records a sign-in or sign-out for the
  CALLER (the agent id comes from the Chatwoot session, never the body).
* ``GET /admin/workforce/history?from&to`` answers, per agent and per Kuala
  Lumpur day: worked or not, first login, last logout, minutes per status,
  ACW minutes; and per agent the working-day count and period totals.

No Firestore and no real Chatwoot: every collaborator is a small in-memory
fake, the same style as ``test_workforce_router.py``. The RBAC tests drive the
real ``TokenValidator`` against a respx-mocked ``/api/v1/profile``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.db import build_engine as build_authz_engine
from chatbot.features.authz.db import build_session_maker as build_authz_session_maker
from chatbot.features.authz.db import init_authz_db
from chatbot.features.authz.identity import TokenValidator
from chatbot.features.authz.repository import AuthzRepository
from chatbot.features.authz.seed import seed_defaults
from chatbot.features.routing.custom_status import CustomStatus
from chatbot.features.routing.presence import AgentRecord
from chatbot.features.routing.presence_store import PresenceEvent
from chatbot.features.routing.session_store import SessionEvent
from chatbot.features.routing.workforce_history import build_workforce_history_router
from chatbot.platform.config import get_settings

KL = ZoneInfo("Asia/Kuala_Lumpur")
API_KEY = "history-test-secret"
API_KEY_HEADERS = {"x-api-key": API_KEY}
SESSION_HEADERS = {
    "x-chatwoot-access-token": "tok-abc",
    "x-chatwoot-client": "client-1",
    "x-chatwoot-uid": "uid-1",
}

AHMAD = AgentRecord(id=1, name="Ahmad", availability_status="online", email="ahmad@example.com")
BEA = AgentRecord(id=2, name="Bea", availability_status="offline", email="bea@example.com")
CALLER = AgentRecord(id=9, name="Nurul", availability_status="online", email="nurul@example.com")


def _kl(day: int, hour: int, minute: int = 0) -> datetime:
    """A Kuala Lumpur wall-clock instant in December 2026, as UTC."""
    return datetime(2026, 12, day, hour, minute, tzinfo=KL).astimezone(UTC)


def _ev(agent_id: int, status: str, at: datetime, previous: str | None = None) -> PresenceEvent:
    return PresenceEvent(agent_id=agent_id, status=status, at=at, source="agent", previous=previous)


# --- fakes -------------------------------------------------------------


class _FakeAgents:
    def __init__(self, agents: list[AgentRecord]) -> None:
        self._agents = agents

    async def fetch_agents(self) -> list[AgentRecord]:
        return list(self._agents)


class _FakePresence:
    """`window()` over a scripted per-agent event list, honouring the range
    the same way the Firestore query does, and recording every call."""

    def __init__(self, events: list[PresenceEvent] | None = None, *, fail: bool = False) -> None:
        self._events = sorted(events or [], key=lambda e: e.at)
        self._fail = fail
        self.calls: list[tuple[int, datetime, datetime]] = []

    async def window(
        self, agent_id: int, start: datetime, end: datetime
    ) -> tuple[PresenceEvent | None, list[PresenceEvent]]:
        self.calls.append((agent_id, start, end))
        if self._fail:
            raise RuntimeError("firestore down")
        mine = [e for e in self._events if e.agent_id == agent_id]
        before = [e for e in mine if e.at < start]
        inside = [e for e in mine if start <= e.at < end]
        return (before[-1] if before else None), inside


class _FakeSessions:
    def __init__(
        self,
        events: list[SessionEvent] | None = None,
        *,
        fail_read: bool = False,
        fail_write: bool = False,
    ) -> None:
        self.events = list(events or [])
        self._fail_read = fail_read
        self._fail_write = fail_write
        self.calls: list[tuple[int, datetime, datetime]] = []

    async def append(self, event: SessionEvent) -> None:
        if self._fail_write:
            raise RuntimeError("firestore down")
        self.events.append(event)

    async def between(self, agent_id: int, start: datetime, end: datetime) -> list[SessionEvent]:
        self.calls.append((agent_id, start, end))
        if self._fail_read:
            raise RuntimeError("firestore down")
        return sorted(
            (e for e in self.events if e.agent_id == agent_id and start <= e.at < end),
            key=lambda e: e.at,
        )


class _FakeCatalogue:
    def __init__(self, statuses: dict[str, CustomStatus] | None = None) -> None:
        self._statuses = statuses or {}

    async def get(self, key: str) -> CustomStatus | None:
        return self._statuses.get(key)


class _FakeValidator:
    """Resolves the one known session triplet to the caller's id."""

    def __init__(self, user_id: int | None = CALLER.id) -> None:
        self._user_id = user_id

    async def resolve_identity(self, access_token: str, client: str, uid: str):
        if self._user_id is None or access_token != SESSION_HEADERS["x-chatwoot-access-token"]:
            return None
        return (self._user_id, False)

    async def resolve_user_id(self, access_token: str, client: str, uid: str) -> int | None:
        identity = await self.resolve_identity(access_token, client, uid)
        return None if identity is None else identity[0]


CATALOGUE = _FakeCatalogue(
    {
        "available": CustomStatus(
            key="available",
            label="Available",
            color="#22c55e",
            routable=True,
            native="online",
            counts_as_unavailable=False,
        ),
        "acw": CustomStatus(
            key="acw",
            label="After-Call Work",
            color="#f59e0b",
            routable=False,
            native="busy",
            counts_as_unavailable=True,
        ),
    }
)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _client(
    *,
    agents: list[AgentRecord] | None = None,
    presence: _FakePresence | None = None,
    sessions: _FakeSessions | None = None,
    clock: _Clock | None = None,
    validator: Any = None,
    session_validator: Any = None,
    authz_repo: AuthzRepository | None = None,
    settings_overrides: dict[str, Any] | None = None,
) -> TestClient:
    settings = get_settings().model_copy(
        update={
            "faq_admin_api_key": API_KEY,
            "workforce_history_enabled": True,
            **(settings_overrides or {}),
        }
    )
    router = build_workforce_history_router(
        settings,
        authz_repo,
        validator,
        session_validator=session_validator if session_validator is not None else _FakeValidator(),
        presence_fetcher=_FakeAgents(agents if agents is not None else [AHMAD]),
        presence_store=presence or _FakePresence(),
        session_store=sessions or _FakeSessions(),
        status_store=CATALOGUE,
        now_fn=clock or _Clock(_kl(31, 12)),
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _history(client: TestClient, start: str, end: str, headers: dict[str, str] | None = None):
    return client.get(
        "/admin/workforce/history",
        params={"from": start, "to": end},
        headers=headers or API_KEY_HEADERS,
    )


def _agent(body: dict[str, Any], agent_id: int) -> dict[str, Any]:
    return next(a for a in body["agents"] if a["agent_id"] == agent_id)


def _day(agent: dict[str, Any], iso: str) -> dict[str, Any]:
    return next(d for d in agent["days"] if d["date"] == iso)


# --- the two brief tests ---------------------------------------------------


def test_login_and_logout_recorded():
    """A sign-in and a sign-out posted by the browser land in the session log
    under the CALLER's id (resolved from the Chatwoot session, never the
    body), stamped with the server's clock, and come back as that KL day's
    first login and last logout."""
    sessions = _FakeSessions()
    clock = _Clock(_kl(8, 9, 2))
    client = _client(agents=[CALLER], sessions=sessions, clock=clock)

    res = client.post(
        "/routing/presence/session",
        json={"event": "login"},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS},
    )
    assert res.status_code == 200
    assert res.json()["agent_id"] == CALLER.id
    assert res.json()["event"] == "login"

    clock.now = _kl(8, 18, 30)
    res = client.post(
        "/routing/presence/session",
        json={"event": "logout"},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS},
    )
    assert res.status_code == 200

    assert [(e.agent_id, e.event, e.at) for e in sessions.events] == [
        (CALLER.id, "login", _kl(8, 9, 2)),
        (CALLER.id, "logout", _kl(8, 18, 30)),
    ]

    clock.now = _kl(9, 12)
    res = _history(client, "2026-12-08", "2026-12-08")
    assert res.status_code == 200
    agent = _agent(res.json(), CALLER.id)
    day = _day(agent, "2026-12-08")
    assert day["first_login"] == "2026-12-08T09:02:00+08:00"
    assert day["last_logout"] == "2026-12-08T18:30:00+08:00"
    assert day["worked"] is True
    assert agent["working_days"] == 1


def test_acw_minutes_summed_over_a_range():
    """ACW minutes are counted per KL day -- a wrap-up that runs over local
    midnight is split between the two days -- and summed over the period."""
    events = [
        _ev(AHMAD.id, "available", _kl(6, 9)),  # carried into the range
        _ev(AHMAD.id, "acw", _kl(7, 10), "available"),
        _ev(AHMAD.id, "available", _kl(7, 10, 15), "acw"),
        _ev(AHMAD.id, "acw", _kl(8, 23, 50), "available"),
        _ev(AHMAD.id, "available", _kl(9, 0, 10), "acw"),
        _ev(AHMAD.id, "acw", _kl(9, 14), "available"),
        _ev(AHMAD.id, "available", _kl(9, 14, 5), "acw"),
    ]
    client = _client(presence=_FakePresence(events), clock=_Clock(_kl(10, 8)))

    res = _history(client, "2026-12-07", "2026-12-09")
    assert res.status_code == 200
    agent = _agent(res.json(), AHMAD.id)

    assert [_day(agent, d)["acw_minutes"] for d in ("2026-12-07", "2026-12-08", "2026-12-09")] == [
        15.0,
        10.0,
        15.0,
    ]
    assert agent["acw_minutes"] == 40.0
    assert agent["minutes_by_status"]["acw"] == 40.0


# --- the period's days and its minutes -------------------------------------


def test_minutes_are_clipped_to_each_kuala_lumpur_day():
    """A status held across local midnight is split at KL midnight, not UTC
    midnight, and a fully covered day adds up to 24 hours."""
    events = [
        _ev(AHMAD.id, "available", _kl(7, 7)),
        _ev(AHMAD.id, "lunch", _kl(7, 23), "available"),
        _ev(AHMAD.id, "available", _kl(8, 1), "lunch"),
    ]
    client = _client(presence=_FakePresence(events), clock=_Clock(_kl(10, 0)))

    agent = _agent(_history(client, "2026-12-07", "2026-12-09").json(), AHMAD.id)

    assert _day(agent, "2026-12-07")["minutes_by_status"] == {"available": 960.0, "lunch": 60.0}
    assert _day(agent, "2026-12-08")["minutes_by_status"] == {"lunch": 60.0, "available": 1380.0}
    assert sum(_day(agent, "2026-12-09")["minutes_by_status"].values()) == 1440.0


def test_every_day_of_the_period_is_listed_in_order():
    client = _client(clock=_Clock(_kl(31, 12)))
    body = _history(client, "2026-12-07", "2026-12-13").json()

    assert body["from"] == "2026-12-07"
    assert body["to"] == "2026-12-13"
    assert body["timezone"] == "Asia/Kuala_Lumpur"
    assert [d["date"] for d in _agent(body, AHMAD.id)["days"]] == [
        f"2026-12-{n:02d}" for n in range(7, 14)
    ]


def test_a_known_agent_with_nothing_recorded_is_listed_with_nulls_not_zeros():
    client = _client(agents=[AHMAD, BEA], clock=_Clock(_kl(31, 12)))
    agent = _agent(_history(client, "2026-12-07", "2026-12-08").json(), BEA.id)

    assert agent["name"] == "Bea"
    assert agent["working_days"] is None
    assert agent["minutes_by_status"] is None
    assert agent["acw_minutes"] is None
    for day in agent["days"]:
        assert day == {
            "date": day["date"],
            "worked": False,
            "first_login": None,
            "last_logout": None,
            "minutes_by_status": None,
            "acw_minutes": None,
        }


def test_days_before_the_first_event_and_after_now_are_unmeasured_not_zero():
    events = [_ev(AHMAD.id, "available", _kl(8, 10))]
    client = _client(presence=_FakePresence(events), clock=_Clock(_kl(9, 6)))
    agent = _agent(_history(client, "2026-12-07", "2026-12-10").json(), AHMAD.id)

    assert _day(agent, "2026-12-07")["minutes_by_status"] is None
    assert _day(agent, "2026-12-07")["acw_minutes"] is None
    assert _day(agent, "2026-12-08")["minutes_by_status"] == {"available": 840.0}
    assert _day(agent, "2026-12-08")["acw_minutes"] == 0.0
    # Today runs to now and no further.
    assert _day(agent, "2026-12-09")["minutes_by_status"] == {"available": 360.0}
    assert _day(agent, "2026-12-10")["minutes_by_status"] is None
    assert agent["working_days"] == 1
    assert agent["minutes_by_status"] == {"available": 1200.0}


def test_no_logout_is_inferred_from_an_offline_status():
    """A day with a login and a later `offline` presence event but no
    recorded sign-out has a null last logout -- the logout column is the
    session log's, and an agent's status is not a sign-out."""
    events = [
        _ev(AHMAD.id, "available", _kl(8, 9)),
        _ev(AHMAD.id, "offline", _kl(8, 18), "available"),
    ]
    sessions = _FakeSessions([SessionEvent(agent_id=AHMAD.id, event="login", at=_kl(8, 8, 55))])
    client = _client(presence=_FakePresence(events), sessions=sessions, clock=_Clock(_kl(9, 6)))
    day = _day(_agent(_history(client, "2026-12-08", "2026-12-08").json(), AHMAD.id), "2026-12-08")

    assert day["first_login"] == "2026-12-08T08:55:00+08:00"
    assert day["last_logout"] is None


def test_first_login_and_last_logout_pick_the_days_extremes():
    sessions = _FakeSessions(
        [
            SessionEvent(agent_id=AHMAD.id, event="login", at=_kl(8, 13)),
            SessionEvent(agent_id=AHMAD.id, event="logout", at=_kl(8, 12)),
            SessionEvent(agent_id=AHMAD.id, event="login", at=_kl(8, 8, 30)),
            SessionEvent(agent_id=AHMAD.id, event="logout", at=_kl(8, 17, 45)),
            SessionEvent(agent_id=AHMAD.id, event="login", at=_kl(9, 0, 30)),  # next KL day
        ]
    )
    client = _client(sessions=sessions, clock=_Clock(_kl(10, 6)))
    agent = _agent(_history(client, "2026-12-08", "2026-12-09").json(), AHMAD.id)

    assert _day(agent, "2026-12-08")["first_login"] == "2026-12-08T08:30:00+08:00"
    assert _day(agent, "2026-12-08")["last_logout"] == "2026-12-08T17:45:00+08:00"
    assert _day(agent, "2026-12-09")["first_login"] == "2026-12-09T00:30:00+08:00"
    assert agent["working_days"] == 2
    # Sessions alone say nothing about time in a status.
    assert agent["minutes_by_status"] is None


def test_a_working_day_is_a_day_with_a_login_or_a_presence_event():
    """A day covered only by a status carried in from earlier is measured
    (it has minutes) but is not a working day."""
    events = [
        _ev(AHMAD.id, "available", _kl(6, 9)),
        _ev(AHMAD.id, "lunch", _kl(8, 12), "available"),
    ]
    sessions = _FakeSessions([SessionEvent(agent_id=AHMAD.id, event="login", at=_kl(9, 9))])
    client = _client(presence=_FakePresence(events), sessions=sessions, clock=_Clock(_kl(10, 6)))
    agent = _agent(_history(client, "2026-12-07", "2026-12-09").json(), AHMAD.id)

    assert [d["worked"] for d in agent["days"]] == [False, True, True]
    assert _day(agent, "2026-12-07")["minutes_by_status"] == {"available": 1440.0}
    assert agent["working_days"] == 2


def test_status_labels_come_from_the_catalogue():
    events = [_ev(AHMAD.id, "acw", _kl(8, 9)), _ev(AHMAD.id, "on_break", _kl(8, 10), "acw")]
    client = _client(presence=_FakePresence(events), clock=_Clock(_kl(9, 0)))
    statuses = {
        s["key"]: s for s in _history(client, "2026-12-08", "2026-12-08").json()["statuses"]
    }

    assert statuses["acw"]["label"] == "After-Call Work"
    assert statuses["on_break"]["label"] == "On Break"


# --- validation, bounds and failure ----------------------------------------


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-09", "2026-12-08"),  # from after to
        ("2026-09-01", "2026-12-02"),  # 93 days
        ("2026-13-01", "2026-12-01"),  # not a date
        ("08/12/2026", "2026-12-09"),  # wrong format
        ("", "2026-12-09"),
    ],
)
def test_a_bad_period_is_a_400(start: str, end: str):
    res = _history(_client(), start, end)
    assert res.status_code == 400


def test_a_missing_period_is_a_400():
    res = _client().get("/admin/workforce/history", headers=API_KEY_HEADERS)
    assert res.status_code == 400


def test_ninety_two_days_is_allowed():
    res = _history(_client(), "2026-09-02", "2026-12-02")
    assert res.status_code == 200
    assert len(res.json()["agents"][0]["days"]) == 92


def test_reads_are_bounded_by_agent_and_the_kl_period():
    presence = _FakePresence()
    sessions = _FakeSessions()
    client = _client(agents=[AHMAD, BEA], presence=presence, sessions=sessions)

    _history(client, "2026-12-07", "2026-12-13")

    start = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)  # 7 Dec 00:00 KL
    end = datetime(2026, 12, 13, 16, 0, tzinfo=UTC)  # 14 Dec 00:00 KL
    assert sorted(presence.calls) == [(AHMAD.id, start, end), (BEA.id, start, end)]
    assert sorted(sessions.calls) == [(AHMAD.id, start, end), (BEA.id, start, end)]


@pytest.mark.parametrize("which", ["presence", "sessions"])
def test_a_store_outage_is_a_503_not_a_period_of_blanks(which: str):
    client = _client(
        presence=_FakePresence(fail=which == "presence"),
        sessions=_FakeSessions(fail_read=which == "sessions"),
    )
    res = _history(client, "2026-12-07", "2026-12-08")
    assert res.status_code == 503


def test_an_empty_roster_is_a_503_not_an_empty_report():
    """`PresenceFetcher.fetch_agents()` answers [] on a Chatwoot failure, and
    an account always has at least its owner, so [] is an outage."""
    res = _history(_client(agents=[]), "2026-12-07", "2026-12-08")
    assert res.status_code == 503


# --- the session endpoint ----------------------------------------------------


def test_a_session_post_never_takes_the_agent_from_the_body():
    sessions = _FakeSessions()
    client = _client(sessions=sessions)
    res = client.post(
        "/routing/presence/session",
        json={"event": "login", "agent_id": 99},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS},
    )
    assert res.status_code == 422
    assert sessions.events == []


def test_a_session_post_without_a_valid_session_is_a_401_and_writes_nothing():
    sessions = _FakeSessions()
    client = _client(sessions=sessions)

    res = client.post("/routing/presence/session", json={"event": "login"}, headers=API_KEY_HEADERS)
    assert res.status_code == 401
    res = client.post(
        "/routing/presence/session",
        json={"event": "login"},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS, "x-chatwoot-access-token": "stale"},
    )
    assert res.status_code == 401
    assert sessions.events == []


def test_an_unknown_session_event_is_a_422():
    res = _client().post(
        "/routing/presence/session",
        json={"event": "heartbeat"},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS},
    )
    assert res.status_code == 422


def test_a_failed_session_write_is_a_503():
    client = _client(sessions=_FakeSessions(fail_write=True))
    res = client.post(
        "/routing/presence/session",
        json={"event": "logout"},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS},
    )
    assert res.status_code == 503


def test_both_endpoints_404_when_the_flag_is_off():
    sessions = _FakeSessions()
    client = _client(sessions=sessions, settings_overrides={"workforce_history_enabled": False})

    assert _history(client, "2026-12-07", "2026-12-08").status_code == 404
    res = client.post(
        "/routing/presence/session",
        json={"event": "login"},
        headers={**API_KEY_HEADERS, **SESSION_HEADERS},
    )
    assert res.status_code == 404
    assert sessions.events == []


# --- RBAC ----------------------------------------------------------------------


async def _authz_repo(tmp_path, name: str) -> AuthzRepository:
    engine = build_authz_engine(f"sqlite+aiosqlite:///{tmp_path}/{name}_authz.db")
    await init_authz_db(engine)
    repo = AuthzRepository(build_authz_session_maker(engine))
    await seed_defaults(repo)
    await repo.assign_role(chatwoot_user_id=CALLER.id, role_id="agent")
    return repo


def _rbac_client(repo: AuthzRepository, sessions: _FakeSessions) -> TestClient:
    settings = get_settings().model_copy(update={"rbac_enabled": True})
    return _client(
        agents=[CALLER],
        sessions=sessions,
        validator=TokenValidator(settings),
        authz_repo=repo,
        settings_overrides={"rbac_enabled": True},
    )


@pytest.mark.asyncio
async def test_with_rbac_an_agent_records_their_own_session_but_cannot_read_history(
    tmp_path, respx_mock
):
    settings = get_settings()
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": CALLER.id})
    )
    sessions = _FakeSessions()
    client = _rbac_client(await _authz_repo(tmp_path, "agent"), sessions)

    res = client.post("/routing/presence/session", json={"event": "login"}, headers=SESSION_HEADERS)
    assert res.status_code == 200
    assert [(e.agent_id, e.event) for e in sessions.events] == [(CALLER.id, "login")]

    res = _history(client, "2026-12-07", "2026-12-08", headers=SESSION_HEADERS)
    assert res.status_code == 403
