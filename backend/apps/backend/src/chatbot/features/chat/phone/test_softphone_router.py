"""The token endpoint is the one place a billable, call-receiving credential
is issued, so these tests are mostly about who can get one and whose name is
on it."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.chat.phone.softphone_router import build_softphone_router


@pytest.fixture
def settings():
    from chatbot.platform.config import get_settings  # noqa: PLC0415

    return get_settings().model_copy(
        update={
            "rbac_enabled": True,
            "phone_agent_softphone_enabled": True,
            "twilio_account_sid": "AC" + "0" * 32,
            "twilio_api_key_sid": "SK" + "0" * 32,
            "twilio_api_key_secret": "secret-value",
            "twilio_twiml_app_sid": "AP" + "0" * 32,
        }
    )


@pytest.fixture
def registry():
    reg = AsyncMock()
    reg.registered_ids.return_value = set()
    return reg


def _client(settings, registry, user_id=17, perms=frozenset({"voice.answer"}), hold_transfer=None):
    validator = AsyncMock()
    validator.resolve_identity.return_value = (user_id, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = set(perms)
    app = FastAPI()
    app.include_router(
        build_softphone_router(
            settings, registry, repo=repo, validator=validator, hold_transfer=hold_transfer
        )
    )
    return TestClient(app)


_AUTH = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "agent@proton.local",
}


def test_token_identity_comes_from_the_session_not_the_body(settings, registry):
    """The attack this blocks: an authenticated agent asking for a token in a
    COLLEAGUE's name, which would let them receive that colleague's
    transferred customer calls."""
    res = _client(settings, registry).post(
        "/voice/agent/token", json={"identity": "agent_999"}, headers=_AUTH
    )
    assert res.status_code == 200
    assert res.json()["identity"] == "agent_17"


def test_token_requires_the_permission(settings, registry):
    res = _client(settings, registry, perms=frozenset()).post(
        "/voice/agent/token", json={}, headers=_AUTH
    )
    assert res.status_code == 403


def test_token_requires_a_session(settings, registry):
    res = _client(settings, registry).post("/voice/agent/token", json={})
    assert res.status_code == 401


def test_heartbeat_registers_the_session_user(settings, registry):
    res = _client(settings, registry).post("/voice/agent/heartbeat", json={}, headers=_AUTH)
    assert res.status_code == 200
    registry.heartbeat.assert_awaited_once_with(17)


def test_unregister_removes_the_session_user(settings, registry):
    res = _client(settings, registry).post("/voice/agent/unregister", json={}, headers=_AUTH)
    assert res.status_code == 200
    registry.unregister.assert_awaited_once_with(17)


def test_routes_404_when_the_feature_is_off(registry):
    from chatbot.platform.config import get_settings  # noqa: PLC0415

    off = get_settings().model_copy(
        update={"rbac_enabled": True, "phone_agent_softphone_enabled": False}
    )
    res = _client(off, registry).post("/voice/agent/token", json={}, headers=_AUTH)
    assert res.status_code == 404


_SID = "CA" + "a" * 32


def _controller(teams=True):
    from unittest.mock import MagicMock  # noqa: PLC0415

    c = MagicMock()
    c._teams = object() if teams else None
    c.transfer = AsyncMock(return_value={"state": "transferring"})
    c.transfer_targets = AsyncMock(return_value=[{"id": 2}])
    c.escalate_callback = AsyncMock()
    c.call_state = AsyncMock(return_value=({"state": "none"}, None))
    c.run_job = AsyncMock()
    return c


def _ht_settings(settings, team=True):
    return settings.model_copy(
        update={"phone_hold_transfer_enabled": True, "phone_team_transfer_enabled": team}
    )


def test_transfer_accepts_team_target(settings, registry):
    c = _controller()
    res = _client(_ht_settings(settings), registry, hold_transfer=c).post(
        "/voice/agent/call/transfer",
        json={"call_sid": _SID, "target_team_id": 5},
        headers=_AUTH,
    )
    assert res.status_code == 200
    c.transfer.assert_awaited_once_with(17, _SID, None, "cold", target_team_id=5)


@pytest.mark.parametrize("body", [{}, {"target_team_id": 5}])
def test_transfer_flag_off_still_422_without_agent(settings, registry, body):
    c = _controller(teams=False)
    res = _client(_ht_settings(settings, team=False), registry, hold_transfer=c).post(
        "/voice/agent/call/transfer", json={"call_sid": _SID, **body}, headers=_AUTH
    )
    assert res.status_code == 422
    c.transfer.assert_not_awaited()


def test_escalate_callback_route_schedules_job(settings, registry):
    c = _controller()
    c.escalate_callback.return_value = ({"state": "escalated"}, "JOB")
    res = _client(_ht_settings(settings), registry, hold_transfer=c).post(
        "/voice/agent/call/escalate-callback",
        json={"call_sid": _SID, "target_team_id": 5, "reason": "needs L2"},
        headers=_AUTH,
    )
    assert res.status_code == 200
    assert res.json() == {"state": "escalated"}
    c.escalate_callback.assert_awaited_once_with(
        17, _SID, target_agent_id=None, target_team_id=5, reason="needs L2"
    )
    c.run_job.assert_awaited_once_with("JOB")


def test_escalate_callback_flag_off_404(settings, registry):
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    c = _controller(teams=False)
    c.escalate_callback.side_effect = HoldTransferError(404, "Team transfer is disabled")
    res = _client(_ht_settings(settings, team=False), registry, hold_transfer=c).post(
        "/voice/agent/call/escalate-callback",
        json={"call_sid": _SID, "target_team_id": 5},
        headers=_AUTH,
    )
    assert res.status_code == 404
    assert res.json()["detail"] == "Team transfer is disabled"


def test_call_state_route(settings, registry):
    c = _controller()
    c.call_state.return_value = ({"state": "held"}, None)
    res = _client(_ht_settings(settings), registry, hold_transfer=c).post(
        "/voice/agent/call/state", json={"call_sid": _SID}, headers=_AUTH
    )
    assert res.status_code == 200
    assert res.json() == {"state": "held"}
    c.run_job.assert_not_awaited()


def test_call_state_schedules_watchdog_job(settings, registry):
    """A watchdog firing during L1's poll yields a callback job; dropping it
    would silently lose the callback."""
    c = _controller()
    c.call_state.return_value = ({"state": "none"}, "JOB")
    res = _client(_ht_settings(settings), registry, hold_transfer=c).post(
        "/voice/agent/call/state", json={"call_sid": _SID}, headers=_AUTH
    )
    assert res.status_code == 200
    assert res.json() == {"state": "none"}
    c.run_job.assert_awaited_once_with("JOB")


@pytest.mark.parametrize(
    ("team", "has_teams", "expected"),
    [(True, True, True), (True, False, False), (False, True, None)],
)
def test_capabilities_reports_team_transfer(settings, registry, team, has_teams, expected):
    c = _controller(teams=has_teams)
    res = _client(_ht_settings(settings, team=team), registry, hold_transfer=c).post(
        "/voice/agent/call/capabilities", json={}, headers=_AUTH
    )
    want = {"hold_transfer": True}
    if team:
        want["team_transfer"] = expected
    assert res.json() == want


def test_transfer_targets_flag_off_shape_unchanged(settings, registry):
    c = _controller(teams=False)
    res = _client(_ht_settings(settings, team=False), registry, hold_transfer=c).post(
        "/voice/agent/call/transfer-targets", json={}, headers=_AUTH
    )
    assert res.json() == {"agents": [{"id": 2}]}


def test_transfer_targets_flag_on_returns_dict_as_is(settings, registry):
    c = _controller()
    c.transfer_targets.return_value = {"teams": [{"id": 1}], "agents": []}
    res = _client(_ht_settings(settings), registry, hold_transfer=c).post(
        "/voice/agent/call/transfer-targets", json={}, headers=_AUTH
    )
    assert res.json() == {"teams": [{"id": 1}], "agents": []}
