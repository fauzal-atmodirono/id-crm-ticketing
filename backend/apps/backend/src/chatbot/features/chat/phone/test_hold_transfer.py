"""FIX-15 (RFP 2026_028 4.6): softphone hold, resume and transfer.

Every Twilio REST call goes to `_FakeTwilio`; nothing here reaches Twilio.
The flow under test: today's handoff bridges caller and agent with a plain
`<Dial><Client>`. The first hold/transfer redirects the AGENT leg into a
conference room, which ends the caller's `<Dial>`; the dial-status callback
then returns hold TwiML (or the conference) for the caller instead of hanging
up. See hold_transfer.py's module docstring for why.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI

from chatbot.features.chat.phone.call_control import CallControl
from chatbot.features.chat.phone.call_end_note import post_call_ended_note
from chatbot.features.chat.phone.hold_transfer import (
    CallSessionStore,
    HoldTransferController,
    build_hold_transfer_webhooks_router,
    transfer_legs,
)
from chatbot.features.chat.phone.softphone_router import build_softphone_router
from chatbot.features.chat.phone.test_handoff import _client as _handoff_client
from chatbot.features.chat.phone.test_handoff import _DialLog
from chatbot.features.routing.presence import AgentRecord
from chatbot.platform.config import Settings

HOLD_URL = "https://media.example/hold.mp3"
AGENT = "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
CALLER = "CAcccccccccccccccccccccccccccccccc"
TARGET = "CA77777777777777777777777777777777"
BASE = "https://crm.example"
_AUTH = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "agent@proton.local",
}


@pytest.fixture(autouse=True)
def _fake_gemini_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-a-real-credential")


def _sign(token: str, url: str, params: dict[str, str]) -> str:
    s = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), s.encode(), hashlib.sha1).digest()).decode()


# --- fakes ------------------------------------------------------------------


class _Leg:
    def __init__(self, twilio: _FakeTwilio, sid: str) -> None:
        self._t = twilio
        self._sid = sid

    def fetch(self) -> Any:
        if self._sid not in self._t.legs:
            raise RuntimeError("20404 not found")
        return SimpleNamespace(**self._t.legs[self._sid])

    def update(self, **kwargs: Any) -> Any:
        if self._t.fail_updates:
            raise RuntimeError("twilio down")
        self._t.updates.append((self._sid, kwargs))
        if "status" in kwargs and self._sid in self._t.legs:
            self._t.legs[self._sid]["status"] = kwargs["status"]
        return object()


class _FakeCalls:
    def __init__(self, twilio: _FakeTwilio) -> None:
        self._t = twilio

    def __call__(self, sid: str) -> _Leg:
        return _Leg(self._t, sid)

    def create(self, **kwargs: Any) -> Any:
        self._t.created.append(kwargs)
        identity = str(kwargs.get("to", ""))[len("client:") :].split("?", 1)[0]
        if identity in self._t.fail_create:
            raise RuntimeError("twilio down")
        return SimpleNamespace(sid=self._t.sids_for.get(identity, TARGET))


class _FakeTwilio:
    def __init__(self) -> None:
        self.legs: dict[str, dict[str, Any]] = {
            "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
                "to": "client:agent_17",
                "from_": "+60123456700",
                "parent_call_sid": "CAcccccccccccccccccccccccccccccccc",
                "status": "in-progress",
            },
            "CAcccccccccccccccccccccccccccccccc": {
                "to": "+60300000099",
                "from_": "+60123456700",
                "parent_call_sid": None,
                "status": "in-progress",
            },
        }
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.created: list[dict[str, Any]] = []
        self.fail_updates = False
        # L2 team ringing: one leg SID per identity, and identities whose
        # ring fails. Both empty by default (every ring returns TARGET).
        self.sids_for: dict[str, str] = {}
        self.fail_create: set[str] = set()
        self.calls = _FakeCalls(self)

    def twiml_for(self, sid: str) -> list[str]:
        return [kw["twiml"] for s, kw in self.updates if s == sid and "twiml" in kw]

    def statuses_for(self, sid: str) -> list[str]:
        return [kw["status"] for s, kw in self.updates if s == sid and "status" in kw]


class _DictColl:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}

    def get(self, doc_id: str) -> dict[str, Any] | None:
        return self.docs.get(doc_id)

    def set(self, doc_id: str, data: dict[str, Any]) -> None:
        self.docs[doc_id] = dict(data)

    def delete(self, doc_id: str) -> None:
        self.docs.pop(doc_id, None)

    def cas(self, doc_id: str, expected_version: int, data: dict[str, Any]) -> bool:
        current = (self.docs.get(doc_id) or {}).get("version", 0)
        if current != expected_version:
            return False
        self.docs[doc_id] = dict(data)
        return True


def _settings(**over: Any) -> Settings:
    base = {
        "rbac_enabled": True,
        "phone_transcript_live_enabled": True,
        "phone_handoff_enabled": True,
        "phone_agent_softphone_enabled": True,
        "phone_hold_transfer_enabled": True,
        "phone_hold_media_url": HOLD_URL,
        "phone_handoff_caller_id": "+60300000099",
        "twilio_account_sid": "AC1",
        "twilio_auth_token": "test_token",
        "twilio_webhook_base_url": BASE,
        "chatwoot_account_id": 1,
    }
    base.update(over)
    return Settings(_env_file=None, **base)


class _World:
    """One app with the agent endpoints, the Twilio webhooks, and the real
    ChatRouter dial-status handler all sharing one controller."""

    def __init__(
        self,
        settings: Settings | None = None,
        online: tuple[int, ...] = (23,),
        *,
        teams: Any = None,
        crm: Any = None,
    ) -> None:
        self.settings = settings or _settings()
        self.twilio = _FakeTwilio()
        self.store = CallSessionStore(self.settings)
        self.store._sessions = _DictColl()
        self.store._legs = _DictColl()
        self.registry = AsyncMock()
        self.registry.registered_ids.return_value = {17, 23, 31}
        self.presence = AsyncMock()
        self.presence.fetch_agents.return_value = [
            AgentRecord(id=17, name="Aina", availability_status="online"),
            AgentRecord(
                id=23, name="Badrul", availability_status="online" if 23 in online else "busy"
            ),
            AgentRecord(id=31, name="Chong", availability_status="offline"),
        ]
        self.left: list[int] = []
        self.now = 1_800_000_000.0

        async def _on_leave(agent_id: int) -> None:
            self.left.append(agent_id)

        self.log = _DialLog()
        self.log.found = "42"
        self.controller = HoldTransferController(
            self.settings,
            call_control=CallControl(self.settings, client=self.twilio),
            store=self.store,
            registry=self.registry,
            presence=self.presence,
            find_ticket=self.log.find_conversation_ticket,
            on_agent_leave=_on_leave,
            on_call_ended=lambda sid: post_call_ended_note(self.settings, self.log, sid),
            clock=lambda: self.now,
            teams=teams,
            crm=crm,
        )
        self.abandon = _AbandonSpy()
        self.acw = AsyncMock()
        self.http, _ = _handoff_client(
            self.log,
            self.settings,
            hold_transfer=self.controller,
            abandon_store=self.abandon,
            acw_controller=self.acw,
        )
        self.user_id = 17
        self.perms = {"voice.answer"}
        validator = AsyncMock()
        validator.resolve_identity.side_effect = lambda *_a, **_k: (self.user_id, False)
        repo = AsyncMock()
        repo.permissions_for_user.side_effect = lambda *_a, **_k: set(self.perms)
        app: FastAPI = self.http.app
        app.include_router(
            build_softphone_router(
                self.settings,
                self.registry,
                repo=repo,
                validator=validator,
                hold_transfer=self.controller,
            )
        )
        app.include_router(build_hold_transfer_webhooks_router(self.settings, self.controller))

    def agent(self, path: str, body: dict[str, Any], user_id: int = 17, auth: bool = True):
        self.user_id = user_id
        return self.http.post(f"/voice/agent/call/{path}", json=body, headers=_AUTH if auth else {})

    def twilio_post(self, path_and_query: str, params: dict[str, str]):
        sig = _sign(self.settings.twilio_auth_token, f"{BASE}{path_and_query}", params)
        return self.http.post(path_and_query, data=params, headers={"X-Twilio-Signature": sig})

    def dial_status(
        self, status: str = "completed", sid: str = "CAcccccccccccccccccccccccccccccccc"
    ):
        params = {
            "CallSid": sid,
            "DialCallStatus": status,
            "DialCallSid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        }
        return self.twilio_post("/webhooks/phone/dial-status", params)


class _AbandonSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def record(self, call_sid: str, dial_status: str, at: Any = None) -> None:
        self.calls.append((call_sid, dial_status))


# --- hold -------------------------------------------------------------------


def test_hold_moves_caller_to_hold_media() -> None:
    w = _World()
    res = w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "held"

    # The agent leg (not the caller's) is redirected into the conference room:
    # redirecting the caller's leg would hang the agent up.
    (agent_twiml,) = w.twilio.twiml_for("CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    assert (
        "<Conference" in agent_twiml and "proton-CAcccccccccccccccccccccccccccccccc" in agent_twiml
    )
    assert 'endConferenceOnExit="false"' in agent_twiml
    assert (
        "/webhooks/phone/conference-status?caller_sid=CAcccccccccccccccccccccccccccccccc"
        in agent_twiml
    )
    assert w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc") == []

    # That ends the caller's <Dial>; Twilio asks dial-status what next, and
    # the caller gets the hold media instead of the usual hang-up.
    res = w.dial_status("completed")
    assert res.status_code == 200
    assert f'<Play loop="1">{HOLD_URL}</Play>' in res.text
    assert f"/webhooks/phone/hold/next?caller_sid={CALLER}</Redirect>" in res.text
    assert "<Hangup" not in res.text
    # The caller leg is watched so a hang-up while held releases the agent.
    assert (
        CALLER,
        {
            "status_callback": f"{BASE}/webhooks/phone/caller-status?caller_sid={CALLER}",
            "status_callback_method": "POST",
        },
    ) in w.twilio.updates

    # Task 18: the dial outcome is still recorded exactly once, as answered.
    assert w.abandon.calls == [("CAcccccccccccccccccccccccccccccccc", "completed")]
    # ACW is deferred to the conference leave event, not entered now.
    w.acw.enter.assert_not_awaited()
    w.acw.start_after_call.assert_not_awaited()


def test_hold_media_url_is_configurable_and_has_a_placeholder_default() -> None:
    assert Settings(_env_file=None).phone_hold_media_url.startswith("https://")
    w = _World(_settings(phone_hold_media_url="https://proton.example/our-hold.wav"))
    w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    assert "https://proton.example/our-hold.wav" in w.dial_status().text


def test_dial_status_unchanged_when_call_was_never_held() -> None:
    w = _World()
    res = w.dial_status("completed")
    assert "<Hangup/>" in res.text and "<Play" not in res.text


def test_hold_twice_is_a_conflict() -> None:
    w = _World()
    w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    w.dial_status()
    assert w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 409


def test_hold_twilio_failure_leaves_call_untouched() -> None:
    w = _World()
    w.twilio.fail_updates = True
    res = w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    assert res.status_code == 502
    # No session left behind, so the eventual dial-status hangs up normally.
    assert "<Hangup/>" in w.dial_status().text


# --- resume -----------------------------------------------------------------


def test_resume_from_hold() -> None:
    w = _World()
    w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    w.dial_status()
    res = w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "connected"
    (caller_twiml,) = w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc")
    assert (
        "<Conference" in caller_twiml
        and "proton-CAcccccccccccccccccccccccccccccccc" in caller_twiml
    )
    assert "<Play" not in caller_twiml
    # Resuming twice is a conflict, not a second redirect.
    assert w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 409
    assert len(w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc")) == 1


def test_hold_again_after_resume_redirects_caller_to_hold_media() -> None:
    w = _World()
    w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    w.dial_status()
    w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    assert w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 200
    assert w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc")[-1].count(HOLD_URL) == 1
    # Our own redirect out of the room fires a leave event: not a hang-up.
    w.twilio_post(
        "/webhooks/phone/conference-status?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {
            "CallSid": "CAcccccccccccccccccccccccccccccccc",
            "StatusCallbackEvent": "participant-leave",
        },
    )
    assert w.twilio.statuses_for("CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") == []


def test_resume_without_hold_is_a_conflict() -> None:
    w = _World()
    assert w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 409


# --- transfer ---------------------------------------------------------------


def test_transfer_to_agent_rings_target_and_keeps_case() -> None:
    w = _World()
    res = w.agent(
        "transfer", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23}
    )
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "transferring"

    # Caller goes on hold while the target rings.
    assert "<Conference" in w.twilio.twiml_for("CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")[0]
    assert HOLD_URL in w.dial_status().text

    (create,) = w.twilio.created
    to = urlsplit(create["to"].replace("client:", "client://", 1))
    assert create["to"].startswith("client:agent_23?")
    q = parse_qs(to.query)
    # The case travels with the call: same conversation, transcript link, caller.
    assert q["conversation_id"] == ["42"]
    assert q["transcript_path"] == ["/app/accounts/1/conversations/42"]
    assert q["caller"] == ["+60123456700"]
    assert q["transferred_by"] == ["17"]
    assert (
        create["url"]
        == f"{BASE}/webhooks/phone/transfer/answer?caller_sid=CAcccccccccccccccccccccccccccccccc"
    )
    assert (
        create["status_callback"]
        == f"{BASE}/webhooks/phone/transfer/status?caller_sid=CAcccccccccccccccccccccccccccccccc"
    )
    assert create["from_"] == "+60300000099"
    assert create["timeout"] == w.settings.phone_agent_ring_timeout_seconds

    # Target answers: they join the room, the caller is brought back in, and
    # (cold, the default) the transferring agent's leg is hung up.
    res = w.twilio_post(
        "/webhooks/phone/transfer/answer?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {"CallSid": "CA77777777777777777777777777777777"},
    )
    assert res.status_code == 200
    assert "<Conference" in res.text and "proton-CAcccccccccccccccccccccccccccccccc" in res.text
    assert "<Conference" in w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc")[-1]
    assert w.twilio.statuses_for("CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") == ["completed"]
    assert w.left == [17]  # the transferring agent goes to ACW

    # The target now owns the call; the old owner does not.
    assert (
        w.agent("hold", {"call_sid": "CA77777777777777777777777777777777"}, user_id=23).status_code
        == 200
    )
    # Old owner's leg was hung up (cold): nothing left for them to act on.
    assert w.agent(
        "resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, user_id=17
    ).status_code in (403, 409)


def test_warm_transfer_keeps_the_first_agent_on_the_line() -> None:
    w = _World()
    w.agent(
        "transfer",
        {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23, "mode": "warm"},
    )
    w.dial_status()
    w.twilio_post(
        "/webhooks/phone/transfer/answer?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {"CallSid": "CA77777777777777777777777777777777"},
    )
    assert w.twilio.statuses_for("CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") == []
    assert w.left == []
    # Still on the line, but the call is the target's now.
    assert (
        w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, user_id=17).status_code
        == 403
    )
    assert (
        w.agent("hold", {"call_sid": "CA77777777777777777777777777777777"}, user_id=23).status_code
        == 200
    )


def test_transfer_targets_lists_online_registered_agents_except_me() -> None:
    w = _World()
    w.user_id = 17
    res = w.http.post("/voice/agent/call/transfer-targets", json={}, headers=_AUTH)
    assert res.status_code == 200
    assert res.json()["agents"] == [{"id": 23, "name": "Badrul"}]


def test_transfer_to_offline_agent_is_refused() -> None:
    w = _World(online=())
    res = w.agent(
        "transfer", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23}
    )
    assert res.status_code == 409
    assert w.twilio.created == [] and w.twilio.updates == []


def test_transfer_to_self_is_refused() -> None:
    w = _World()
    assert (
        w.agent(
            "transfer", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 17}
        ).status_code
        == 422
    )


def test_unanswered_transfer_leaves_caller_on_hold_with_owner() -> None:
    w = _World()
    w.agent("transfer", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23})
    w.dial_status()
    w.twilio_post(
        "/webhooks/phone/transfer/status?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {"CallSid": "CA77777777777777777777777777777777", "CallStatus": "no-answer"},
    )
    assert w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc") == []
    # The owner can still resume.
    assert w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 200


def test_unanswered_blind_transfer_apologises_to_caller() -> None:
    """Owner transferred then hung up; nobody answered: the caller must not be
    left on hold music forever."""
    w = _World()
    w.agent("transfer", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23})
    w.dial_status()
    w.twilio_post(
        "/webhooks/phone/conference-status?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {
            "CallSid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "StatusCallbackEvent": "participant-leave",
        },
    )
    assert (
        w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc") == []
    )  # still waiting for the target
    w.twilio_post(
        "/webhooks/phone/transfer/status?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {"CallSid": "CA77777777777777777777777777777777", "CallStatus": "busy"},
    )
    (twiml,) = w.twilio.twiml_for("CAcccccccccccccccccccccccccccccccc")
    assert "<Say" in twiml and "<Hangup/>" in twiml


def test_resume_cancels_a_ringing_transfer() -> None:
    w = _World()
    w.agent("transfer", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23})
    w.dial_status()
    assert w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 200
    assert w.twilio.statuses_for("CA77777777777777777777777777777777") == ["canceled"]
    # A late answer from the cancelled target joins nothing.
    res = w.twilio_post(
        "/webhooks/phone/transfer/answer?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {"CallSid": "CA77777777777777777777777777777777"},
    )
    assert "<Hangup/>" in res.text and "<Conference" not in res.text


# --- call end ---------------------------------------------------------------


def test_caller_hangup_in_conference_ends_agent_legs() -> None:
    w = _World()
    w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    w.dial_status()
    w.agent("resume", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    w.twilio.legs[CALLER]["status"] = "completed"  # Twilio confirms the hang-up
    w.twilio_post(
        "/webhooks/phone/conference-status?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {
            "CallSid": "CAcccccccccccccccccccccccccccccccc",
            "StatusCallbackEvent": "participant-leave",
        },
    )
    assert w.twilio.statuses_for("CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") == ["completed"]
    assert w.left == [17]  # ACW for the released agent
    assert w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code in (
        403,
        409,
    )


def test_last_agent_leaving_hangs_up_held_caller_and_enters_acw() -> None:
    w = _World()
    w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
    w.dial_status()
    w.twilio_post(
        "/webhooks/phone/conference-status?caller_sid=CAcccccccccccccccccccccccccccccccc",
        {
            "CallSid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "StatusCallbackEvent": "participant-leave",
        },
    )
    assert w.twilio.statuses_for("CAcccccccccccccccccccccccccccccccc") == ["completed"]
    assert w.left == [17]


# --- auth and ownership -----------------------------------------------------


def test_hold_requires_a_session() -> None:
    w = _World()
    assert (
        w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, auth=False).status_code
        == 401
    )


def test_hold_requires_the_permission() -> None:
    w = _World()
    w.perms = set()
    assert w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 403
    assert w.twilio.updates == []


def test_agent_cannot_hold_a_colleagues_call() -> None:
    w = _World()
    res = w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, user_id=99)
    assert res.status_code == 403
    assert w.twilio.updates == []


def test_agent_cannot_act_on_the_caller_leg_or_unknown_call() -> None:
    w = _World()
    assert w.agent("hold", {"call_sid": "CAcccccccccccccccccccccccccccccccc"}).status_code == 403
    assert w.agent("hold", {"call_sid": "CA00000000000000000000000000000000"}).status_code == 403
    assert w.twilio.updates == []


def test_agent_cannot_transfer_a_colleagues_call() -> None:
    w = _World()
    res = w.agent(
        "transfer",
        {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "target_agent_id": 23},
        user_id=99,
    )
    assert res.status_code == 403
    assert w.twilio.created == []


def test_ended_leg_cannot_be_held() -> None:
    w = _World()
    w.twilio.legs["CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]["status"] = "completed"
    assert w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 409


def test_routes_404_when_hold_transfer_is_off() -> None:
    w = _World(_settings(phone_hold_transfer_enabled=False))
    assert w.agent("hold", {"call_sid": "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}).status_code == 404
    res = w.http.post("/voice/agent/call/capabilities", json={}, headers=_AUTH)
    assert res.status_code == 200 and res.json() == {"hold_transfer": False}


def test_capabilities_reports_hold_transfer_on() -> None:
    w = _World()
    res = w.http.post("/voice/agent/call/capabilities", json={}, headers=_AUTH)
    assert res.json() == {"hold_transfer": True}


def test_twilio_webhooks_reject_bad_signature() -> None:
    w = _World()
    for path in ("conference-status", "transfer/answer", "transfer/status"):
        res = w.http.post(
            f"/webhooks/phone/{path}?caller_sid=CAcccccccccccccccccccccccccccccccc",
            data={"CallSid": "CA77777777777777777777777777777777"},
            headers={"X-Twilio-Signature": "bad"},
        )
        assert res.status_code == 401, path


# --- config -----------------------------------------------------------------


def test_flag_defaults_off() -> None:
    assert Settings(_env_file=None).phone_hold_transfer_enabled is False


def test_hold_transfer_requires_softphone() -> None:
    with pytest.raises(ValueError, match="PHONE_HOLD_TRANSFER_ENABLED"):
        Settings(_env_file=None, phone_hold_transfer_enabled=True)


# --- review fixes: stale leave events, hold cap, caller hang-up while held -


def _leave(w: _World, sid: str, timestamp: str | None = None):
    params = {"CallSid": sid, "StatusCallbackEvent": "participant-leave"}
    if timestamp is not None:
        params["Timestamp"] = timestamp
    return w.twilio_post(f"/webhooks/phone/conference-status?caller_sid={CALLER}", params)


def _rfc2822(epoch: float) -> str:
    from email.utils import formatdate  # noqa: PLC0415

    return formatdate(epoch, usegmt=True)


def _in_room_then_hold_then_resume(w: _World) -> float:
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    w.now += 30
    w.agent("resume", {"call_sid": AGENT})
    w.now += 10
    hold_move = w.now
    w.agent("hold", {"call_sid": AGENT})  # caller redirected out of the room
    w.now += 2
    w.agent("resume", {"call_sid": AGENT})  # ...and straight back in
    return hold_move


def test_late_leave_after_fast_resume_keeps_the_call() -> None:
    w = _World()
    hold_move = _in_room_then_hold_then_resume(w)
    before = list(w.twilio.updates)
    # The leave from the Hold move arrives only now, after the Resume.
    _leave(w, CALLER, _rfc2822(hold_move))
    assert w.twilio.updates == before  # agents untouched
    assert w.left == []
    assert w.agent("hold", {"call_sid": AGENT}).status_code == 200  # session intact


def test_late_leave_without_timestamp_is_checked_against_twilio() -> None:
    w = _World()
    _in_room_then_hold_then_resume(w)
    before = list(w.twilio.updates)
    _leave(w, CALLER)  # caller leg still in-progress per Twilio
    assert w.twilio.updates == before
    assert w.agent("hold", {"call_sid": AGENT}).status_code == 200


def test_real_caller_hangup_after_resume_tears_down_and_enters_acw() -> None:
    w = _World()
    _in_room_then_hold_then_resume(w)
    w.now += 5
    w.twilio.legs[CALLER]["status"] = "completed"
    _leave(w, CALLER, _rfc2822(w.now))
    assert w.twilio.statuses_for(AGENT) == ["completed"]
    assert w.left == [17]


def _hold_next(w: _World):
    return w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})


def test_hold_is_capped_then_apology_and_hangup() -> None:
    w = _World(_settings(phone_hold_max_seconds=1200))
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    w.now += 1199
    res = _hold_next(w)  # still inside the window: next segment
    assert f'<Play loop="1">{HOLD_URL}</Play>' in res.text and "<Hangup" not in res.text
    w.now += 2
    res = _hold_next(w)
    assert "<Play" not in res.text
    assert 'language="en-US"' in res.text and 'language="ms-MY"' in res.text
    assert res.text.endswith("<Hangup/></Response>")
    assert w.twilio.statuses_for(AGENT) == ["completed"]  # agent released
    assert w.left == [17]


def test_hold_cap_default_is_twenty_minutes() -> None:
    assert Settings(_env_file=None).phone_hold_max_seconds == 1200


def test_blank_hold_url_pauses_within_the_cap() -> None:
    w = _World(_settings(phone_hold_media_url="", phone_hold_max_seconds=90))
    w.agent("hold", {"call_sid": AGENT})
    first = w.dial_status().text
    assert '<Pause length="60"/>' in first and "/webhooks/phone/hold/next" in first
    w.now += 70
    assert '<Pause length="20"/>' in _hold_next(w).text
    w.now += 21
    assert _hold_next(w).text.endswith("<Hangup/></Response>")


def test_hold_next_without_session_ends_the_call() -> None:
    w = _World()
    assert _hold_next(w).text.endswith("<Hangup/></Response>")


def test_caller_hangup_while_held_releases_agents() -> None:
    w = _World()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    res = w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "completed"},
    )
    assert res.status_code == 200
    assert w.twilio.statuses_for(AGENT) == ["completed"]
    assert w.left == [17]
    # A redelivery finds nothing to do.
    w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "completed"},
    )
    assert w.twilio.statuses_for(AGENT) == ["completed"]


def test_call_sid_must_look_like_a_twilio_call_sid() -> None:
    w = _World()
    for bad in ("CA_AGENT", "client:agent_17", "CA" + "z" * 32, ""):
        assert w.agent("hold", {"call_sid": bad}).status_code == 422, bad
    assert w.twilio.updates == []


def _call_ended_notes(w: _World) -> list[tuple[str, str, str | None]]:
    return [c for c in w.log.comments if c[1] == "[Call ended]"]


def test_call_ended_is_written_when_the_caller_really_hangs_up_not_at_hold() -> None:
    """FIX-78: Hold completes the caller's `<Dial>` while the caller is still
    on the line -- not the end of the call. The caller leg's own status
    callback is."""
    w = _World()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    assert _call_ended_notes(w) == []
    w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "in-progress"},
    )
    assert _call_ended_notes(w) == []
    w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "completed"},
    )
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]


def test_a_transferred_call_is_marked_ended_only_after_the_second_agent_hangs_up() -> None:
    """The proton call of 9 Dec: L1 holds, resumes, cold-transfers; L2
    answers, talks, hangs up. Nothing says "[Call ended]" until the caller's
    leg ends -- which our own teardown triggers once the last agent left."""
    w = _World()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    w.now += 5
    assert w.agent("resume", {"call_sid": AGENT}).status_code == 200
    w.now += 5
    w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 23})
    w.twilio_post(f"/webhooks/phone/transfer/answer?caller_sid={CALLER}", {"CallSid": TARGET})
    _leave(w, AGENT)  # L1's leg, ended by the cold hand-over
    assert _call_ended_notes(w) == []
    _leave(w, TARGET)  # L2 hangs up: last agent out ends the caller's call
    assert w.twilio.statuses_for(CALLER) == ["completed"]
    # Our own teardown ended it, so the note is written now -- it does not
    # wait for a caller-status callback Twilio may never send (proton 10 Dec).
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]
    w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "completed"},
    )
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]  # once


def test_caller_hangup_in_the_room_writes_call_ended_without_caller_status() -> None:
    """Proton, 10 Dec (conversation 359): hold, cold transfer, L2 answers, the
    CALLER hangs up. Twilio posted the conference leave but never the caller
    leg's status callback, so "[Call ended]" was never written. The leave,
    confirmed against Twilio, is enough."""
    w = _World()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    w.now += 5
    w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 23})
    w.twilio_post(f"/webhooks/phone/transfer/answer?caller_sid={CALLER}", {"CallSid": TARGET})
    _leave(w, AGENT)
    assert _call_ended_notes(w) == []
    w.now += 5
    w.twilio.legs[CALLER]["status"] = "completed"
    _leave(w, CALLER, _rfc2822(w.now))
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]
    _leave(w, TARGET)  # L2's leg ended by our teardown: nothing more
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]


def test_caller_leave_still_live_writes_nothing() -> None:
    w = _World()
    _in_room_then_hold_then_resume(w)
    _leave(w, CALLER)  # Twilio says the caller leg is still in-progress
    assert _call_ended_notes(w) == []


def test_hold_cap_writes_call_ended_once() -> None:
    w = _World()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    w.now += 10_000
    assert _hold_next(w).text.endswith("<Hangup/></Response>")
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]
    w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "completed"},
    )
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]


def test_caller_status_redelivery_writes_call_ended_once() -> None:
    w = _World()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    for _ in range(2):
        w.twilio_post(
            f"/webhooks/phone/caller-status?caller_sid={CALLER}",
            {"CallSid": CALLER, "CallStatus": "completed"},
        )
    assert _call_ended_notes(w) == [("42", "[Call ended]", None)]


def test_resume_and_transfer_answer_race_has_one_winner() -> None:
    """CAS: the target's answer writes first, so a Resume carrying the older
    version is refused instead of also redirecting the caller."""
    w = _World()
    w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 23, "mode": "warm"})
    w.dial_status()
    stale = w.store._sessions.docs[CALLER]["version"]
    w.twilio_post(f"/webhooks/phone/transfer/answer?caller_sid={CALLER}", {"CallSid": TARGET})
    assert w.store._sessions.docs[CALLER]["version"] == stale + 1
    import asyncio  # noqa: PLC0415

    from chatbot.features.chat.phone.hold_transfer import CallSession  # noqa: PLC0415

    old = CallSession.from_dict({**w.store._sessions.docs[CALLER], "version": stale})
    assert old is not None
    assert asyncio.run(w.store.save(old)) is False


def test_dial_status_hook_times_out_and_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio  # noqa: PLC0415

    from chatbot.features.chat import router as router_mod  # noqa: PLC0415

    monkeypatch.setattr(router_mod, "_HOLD_HOOK_TIMEOUT_SECONDS", 0.05)
    w = _World()

    async def _slow(_sid: str) -> str:
        await asyncio.sleep(1)
        return "<never/>"

    monkeypatch.setattr(w.controller, "caller_twiml_after_dial", _slow)
    res = w.dial_status()
    assert "<Hangup/>" in res.text and "<never/>" not in res.text


def test_l2_callback_label_rejects_escalate() -> None:
    assert Settings(_env_file=None).phone_l2_callback_label == "l2_callback"
    with pytest.raises(ValueError, match="PHONE_L2_CALLBACK_LABEL"):
        Settings(_env_file=None, phone_l2_callback_label=" Escalate ")


def test_team_transfer_requires_hold_transfer() -> None:
    assert Settings(_env_file=None).phone_team_transfer_enabled is False
    with pytest.raises(ValueError, match="PHONE_TEAM_TRANSFER_ENABLED"):
        Settings(_env_file=None, phone_team_transfer_enabled=True)


# --- L2 team transfer: team-aware targets, team ringing, first answer wins --

LEG_A = "CA21212121212121212121212121212121"  # rings agent 21
LEG_B = "CA22222222222222222222222222222222"  # rings agent 22
LEG_C = "CA23232323232323232323232323232323"  # rings agent 23


class _FakeTeams:
    def __init__(self) -> None:
        from chatbot.features.chat.phone.team_directory import Team  # noqa: PLC0415

        self.result = [Team(4, "L2 Support", (21, 22, 23))]

    async def teams(self) -> list[Any]:
        return list(self.result)


class _FakeCrm:
    def __init__(self) -> None:
        self.assigned: list[tuple[str, int | None, int | None]] = []
        self.labels: list[tuple[str, list[str]]] = []
        self.notes: list[tuple[str, str]] = []

    async def assign_conversation(
        self, conversation_id: str, *, assignee_id: int | None, team_id: int | None
    ) -> bool:
        self.assigned.append((conversation_id, assignee_id, team_id))
        return True

    async def add_labels(self, conversation_id: str, labels: list[str]) -> None:
        self.labels.append((conversation_id, labels))

    async def add_private_note(self, ticket_id: str, text: str) -> None:
        self.notes.append((ticket_id, text))


class _LockedDictColl(_DictColl):
    """Firestore's transaction makes `cas` atomic; model that, since the store
    runs it on worker threads (asyncio.to_thread)."""

    def __init__(self) -> None:
        import threading  # noqa: PLC0415

        super().__init__()
        self._lock = threading.Lock()

    def cas(self, doc_id: str, expected_version: int, data: dict[str, Any]) -> bool:
        with self._lock:
            return super().cas(doc_id, expected_version, data)


def _team_world(**kw: Any) -> _World:
    """Asker 17 (Aina). Team 4 = 21 Dina, 22 Eli (online, registered) and
    23 Badrul (offline). 31 Chong is online and in no team."""
    w = _World(teams=_FakeTeams(), crm=_FakeCrm(), **kw)
    w.store._sessions = _LockedDictColl()
    w.registry.registered_ids.return_value = {17, 21, 22, 23, 31}
    w.presence.fetch_agents.return_value = [
        AgentRecord(id=17, name="Aina", availability_status="online"),
        AgentRecord(id=21, name="Dina", availability_status="online"),
        AgentRecord(id=22, name="Eli", availability_status="online"),
        AgentRecord(id=23, name="Badrul", availability_status="offline"),
        AgentRecord(id=31, name="Chong", availability_status="online"),
    ]
    w.twilio.sids_for = {"agent_21": LEG_A, "agent_22": LEG_B, "agent_23": LEG_C}
    return w


def _run(coro: Any) -> Any:
    import asyncio  # noqa: PLC0415

    return asyncio.run(coro)


def _ring_team(w: _World, mode: str = "cold") -> dict[str, Any]:
    return _run(w.controller.transfer(17, AGENT, mode=mode, target_team_id=4))


def _identity_and_query(create: dict[str, Any]) -> tuple[str, dict[str, list[str]]]:
    to = create["to"][len("client:") :]
    identity, _, query = to.partition("?")
    return identity, parse_qs(query)


def test_targets_grouped_by_team_with_callback_only_offline() -> None:
    w = _team_world()
    assert _run(w.controller.transfer_targets(17)) == {
        "teams": [
            {
                "id": 4,
                "name": "L2 Support",
                "ringable_count": 2,
                "members": [
                    {"id": 21, "name": "Dina", "status": "ringable"},
                    {"id": 22, "name": "Eli", "status": "ringable"},
                    {"id": 23, "name": "Badrul", "status": "callback_only"},
                ],
            }
        ],
        "agents": [{"id": 31, "name": "Chong"}],
    }
    # The asker is excluded everywhere, including from their own team.
    got = _run(w.controller.transfer_targets(21))
    assert [m["id"] for m in got["teams"][0]["members"]] == [22, 23]
    assert got["teams"][0]["ringable_count"] == 1
    assert got["agents"] == [{"id": 17, "name": "Aina"}, {"id": 31, "name": "Chong"}]


def test_targets_unchanged_without_team_directory() -> None:
    w = _World()
    got = _run(w.controller.transfer_targets(17))
    assert isinstance(got, list)
    assert got == [{"id": 23, "name": "Badrul"}]


def test_team_transfer_rings_every_ringable_member() -> None:
    w = _team_world()
    res = _ring_team(w)
    assert res == {
        "state": "transferring",
        "mode": "cold",
        "target_agent_ids": [21, 22],
        "team_id": 4,
    }
    rung = dict(_identity_and_query(c) for c in w.twilio.created)
    assert set(rung) == {"agent_21", "agent_22"}  # offline 23 is not rung
    for q in rung.values():
        assert q["team_id"] == ["4"]
        assert q["conversation_id"] == ["42"]
        assert q["transferred_by"] == ["17"]
    for c in w.twilio.created:
        assert c["url"] == f"{BASE}/webhooks/phone/transfer/answer?caller_sid={CALLER}"
        assert c["status_callback"] == f"{BASE}/webhooks/phone/transfer/status?caller_sid={CALLER}"
        assert c["timeout"] == w.settings.phone_agent_ring_timeout_seconds
    t = w.store._sessions.docs[CALLER]["transfer"]
    assert t["kind"] == "team" and t["team_id"] == 4
    assert t["targets"] == {LEG_A: 21, LEG_B: 22}
    assert t["mode"] == "cold" and t["from_agent_id"] == 17
    # A team ring has no single target: the legacy keys are left out.
    assert "target_leg_sid" not in t and "target_agent_id" not in t


def test_team_transfer_skips_members_that_fail_to_ring() -> None:
    w = _team_world()
    w.twilio.fail_create = {"agent_22"}
    res = _ring_team(w)
    assert res["target_agent_ids"] == [21]
    assert w.store._sessions.docs[CALLER]["transfer"]["targets"] == {LEG_A: 21}


def test_team_transfer_502_when_none_ring() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    w.twilio.fail_create = {"agent_21", "agent_22"}
    with pytest.raises(HoldTransferError) as e:
        _ring_team(w)
    assert (e.value.status_code, e.value.detail) == (502, "Could not ring that team")
    # I5: the refusal came after the transfer put the caller on hold, so the
    # caller is put back in the room with L1 (as Resume would), not left on
    # hold behind a panel with no Resume.
    doc = w.store._sessions.docs[CALLER]
    assert doc["transfer"] is None and doc["caller_state"] == "conference"
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]
    assert "<Conference" in w.dial_status().text


def test_transfer_requires_exactly_one_target() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    for kwargs in ({}, {"target_agent_id": 31, "target_team_id": 4}):
        with pytest.raises(HoldTransferError) as e:
            _run(w.controller.transfer(17, AGENT, **kwargs))
        assert (e.value.status_code, e.value.detail) == (422, "Choose one agent or one team")
    assert w.twilio.created == [] and w.twilio.updates == []


def test_team_transfer_disabled_without_team_directory() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _World()
    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.transfer(17, AGENT, target_team_id=4))
    assert (e.value.status_code, e.value.detail) == (404, "Team transfer is disabled")
    assert w.twilio.created == [] and w.twilio.updates == []


def test_first_answer_wins_and_cancels_the_rest() -> None:
    from chatbot.features.chat.phone.hold_transfer import (  # noqa: PLC0415
        _HANGUP,
        CallbackJob,
    )

    w = _team_world()
    _ring_team(w)
    w.dial_status()
    twiml, left, job = _run(w.controller.on_transfer_answer(CALLER, LEG_A))
    assert "<Conference" in twiml and f"proton-{CALLER}" in twiml
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]  # the other ring stops
    assert w.twilio.statuses_for(LEG_A) == []  # the winner is not touched
    assert w.twilio.statuses_for(AGENT) == ["completed"]  # cold: L1 hung up
    assert left == [17]
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]  # caller into the room
    assert job == CallbackJob(
        "42", assignee_id=21, team_id=4, label=None, note=None, transferred_by=17
    )
    _run(w.controller.run_job(job))
    assert w.controller._crm.notes == [
        ("42", "[Call transferred] from Aina to Dina (team L2 Support)")
    ]
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None
    assert s.owner_agent_id == 21 and s.legs == {LEG_A: 21}
    assert s.last_transfer is not None
    assert s.last_transfer["outcome"] == "answered" and s.last_transfer["agent_id"] == 21
    assert s.last_transfer["at"] == w.now
    # A late answer from the cancelled leg joins nothing.
    assert _run(w.controller.on_transfer_answer(CALLER, LEG_B)) == (_HANGUP, [], None)


def test_two_answers_same_moment_one_wins() -> None:
    """Review Focus 1: both answers read the same session version before
    either writes, so the CAS (not luck) decides. Exactly one joins the room,
    the other is hung up, and only one assignment is made."""
    import asyncio  # noqa: PLC0415

    from chatbot.features.chat.phone.hold_transfer import _HANGUP  # noqa: PLC0415

    w = _team_world(settings=_settings())
    _ring_team(w, mode="warm")
    w.dial_status()

    real_get = w.store.get
    state: dict[str, Any] = {"reads": 0, "gate": None}

    async def gated_get(caller_sid: str) -> Any:
        s = await real_get(caller_sid)
        state["reads"] += 1
        if state["reads"] <= 2:  # hold both first reads until both have read
            if state["reads"] == 2:
                state["gate"].set()
            await state["gate"].wait()
        return s

    w.store.get = gated_get  # type: ignore[method-assign]

    async def both() -> list[Any]:
        state["gate"] = asyncio.Event()
        return list(
            await asyncio.gather(
                w.controller.on_transfer_answer(CALLER, LEG_A),
                w.controller.on_transfer_answer(CALLER, LEG_B),
            )
        )

    results = asyncio.run(both())
    assert state["reads"] >= 3  # the loser's CAS failed and it re-read
    rooms = [r for r in results if "<Conference" in r[0]]
    hangups = [r for r in results if r[0] == _HANGUP]
    assert len(rooms) == 1 and len(hangups) == 1
    jobs = [r[2] for r in results if r[2] is not None]
    assert len(jobs) == 1
    winner = jobs[0].assignee_id
    loser_leg = LEG_B if winner == 21 else LEG_A
    s = _run(real_get(CALLER))
    assert s is not None and s.owner_agent_id == winner and s.transfer is None
    assert loser_leg not in s.legs
    assert len(w.twilio.twiml_for(CALLER)) == 1  # caller moved exactly once
    assert w.twilio.statuses_for(loser_leg) == ["canceled"]
    winner_leg = LEG_A if winner == 21 else LEG_B
    assert w.twilio.statuses_for(winner_leg) == []  # the winner is never cancelled


def test_legacy_transfer_shape_still_answers() -> None:
    """Review Focus 4: a session written by the pre-team code mid-deploy."""
    w = _World()
    legacy_owner_leg = "CA33333333333333333333333333333333"
    w.store._sessions.docs[CALLER] = {
        "caller_sid": CALLER,
        "room": f"proton-{CALLER}",
        "owner_agent_id": 3,
        "legs": {legacy_owner_leg: 3},
        "caller_state": "held",
        "conversation_id": "42",
        "caller_from": "+60123456700",
        "transfer": {
            "target_agent_id": 7,
            "target_leg_sid": TARGET,
            "mode": "cold",
            "from_agent_id": 3,
        },
        "held_since": w.now,
        "caller_moved_at": w.now,
        "version": 1,
    }
    w.store._legs.docs[legacy_owner_leg] = {"caller_sid": CALLER}
    res = w.twilio_post(f"/webhooks/phone/transfer/answer?caller_sid={CALLER}", {"CallSid": TARGET})
    assert "<Conference" in res.text and f"proton-{CALLER}" in res.text
    assert w.twilio.statuses_for(legacy_owner_leg) == ["completed"]
    assert w.left == [3]
    s = _run(w.store.get(CALLER))
    assert s is not None and s.owner_agent_id == 7 and s.legs == {TARGET: 7}


def test_agent_transfer_answer_assigns_conversation() -> None:
    w = _team_world()
    w.registry.registered_ids.return_value = {17, 7}
    w.presence.fetch_agents.return_value = [
        AgentRecord(id=17, name="Aina", availability_status="online"),
        AgentRecord(id=7, name="Gita", availability_status="online"),
    ]
    res = w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 7})
    assert res.status_code == 200, res.text
    assert res.json() == {
        "state": "transferring",
        "mode": "cold",
        "target_agent_ids": [7],
        "team_id": None,
        "target_agent_id": 7,
    }
    t = w.store._sessions.docs[CALLER]["transfer"]
    assert t["kind"] == "agent" and t["targets"] == {TARGET: 7} and t["team_id"] is None
    # Rollback safety: the pre-team code can still finish this transfer.
    assert t["target_agent_id"] == 7 and t["target_leg_sid"] == TARGET
    w.dial_status()
    res = w.twilio_post(f"/webhooks/phone/transfer/answer?caller_sid={CALLER}", {"CallSid": TARGET})
    assert "<Conference" in res.text
    # The job runs as a background task after the TwiML response.
    assert w.controller._crm.assigned == [("42", 7, None)]
    assert w.controller._crm.labels == []
    # FIX-78: the case says who took the call.
    assert w.controller._crm.notes == [("42", "[Call transferred] from Aina to Gita")]


def test_transfer_response_and_side_effects_unchanged_without_team_directory() -> None:
    """Flag off: the agent response is today's dict, byte for byte, and the
    answer schedules no Chatwoot write."""
    w = _World()
    res = w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 23})
    assert res.content == b'{"state":"transferring","target_agent_id":23,"mode":"cold"}'
    w.dial_status()
    twiml, left, job = _run(w.controller.on_transfer_answer(CALLER, TARGET))
    assert "<Conference" in twiml and left == [17] and job is None


def test_run_job_without_job_or_crm_is_a_no_op() -> None:
    from chatbot.features.chat.phone.hold_transfer import CallbackJob  # noqa: PLC0415

    w = _team_world()
    _run(w.controller.run_job(None))
    assert w.controller._crm.assigned == []
    job = CallbackJob("42", assignee_id=21, team_id=4, label="l2_callback", note="hi")
    _run(w.controller.run_job(job))
    assert w.controller._crm.assigned == [("42", 21, 4)]
    assert w.controller._crm.labels == [("42", ["l2_callback"])]
    assert w.controller._crm.notes == [("42", "hi")]


# --- fix round 1: concurrent leg ends, team-ring Resume / hang-up ----------


def _slow_end_calls(w: _World, delay: float) -> list[tuple[str, bool]]:
    """Make every end_call take `delay` seconds; returns the call log."""
    import asyncio  # noqa: PLC0415

    ended: list[tuple[str, bool]] = []

    async def slow_end(call_sid: str, *, ringing: bool = False) -> bool:
        ended.append((call_sid, ringing))
        await asyncio.sleep(delay)
        return True

    w.controller._cc.end_call = slow_end  # type: ignore[method-assign]
    return ended


def test_teardown_and_resume_end_legs_concurrently() -> None:
    """A webhook's wait must not grow with the team's size: every leg is ended
    in one concurrent round, not one Twilio round trip per leg."""
    import time  # noqa: PLC0415

    delay = 0.2
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    ended = _slow_end_calls(w, delay)
    t0 = time.monotonic()
    released = _run(w.controller.on_caller_status(CALLER, "completed"))
    elapsed = time.monotonic() - t0
    assert sorted(ended) == sorted([(AGENT, False), (LEG_A, True), (LEG_B, True)])
    assert released == [17]
    assert elapsed < 2 * delay, elapsed  # sequential would be 3 x delay

    w = _team_world()
    _ring_team(w)
    w.dial_status()
    ended = _slow_end_calls(w, delay)
    t0 = time.monotonic()
    assert _run(w.controller.resume(17, AGENT)) == {"state": "connected"}
    elapsed = time.monotonic() - t0
    assert sorted(ended) == [(LEG_A, True), (LEG_B, True)]
    assert elapsed < 1.75 * delay, elapsed  # sequential would be 2 x delay


def test_resume_cancels_every_team_leg() -> None:
    from chatbot.features.chat.phone.hold_transfer import _HANGUP  # noqa: PLC0415

    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert w.agent("resume", {"call_sid": AGENT}).status_code == 200
    assert w.twilio.statuses_for(LEG_A) == ["canceled"]
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    # A late answer from either cancelled leg joins nothing.
    assert _run(w.controller.on_transfer_answer(CALLER, LEG_A)) == (_HANGUP, [], None)
    assert w.controller._crm.assigned == []


def test_caller_hangup_while_team_rings_cancels_every_leg() -> None:
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    res = w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={CALLER}",
        {"CallSid": CALLER, "CallStatus": "completed"},
    )
    assert res.status_code == 200
    assert w.twilio.statuses_for(LEG_A) == ["canceled"]
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    assert w.twilio.statuses_for(AGENT) == ["completed"]
    assert w.left == [17]
    assert CALLER not in w.store._sessions.docs


def test_team_transfer_skips_members_already_on_the_call() -> None:
    """17 rings 21 warm; 21 answers and now owns the call with 17 still on it.
    21 then rings a team that contains 17: 17 must not be rung again."""
    from chatbot.features.chat.phone.team_directory import Team  # noqa: PLC0415

    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21, "warm"))
    w.dial_status()
    _run(w.controller.on_transfer_answer(CALLER, LEG_A))
    w.controller._teams.result = [Team(5, "L2 Brakes", (17, 22))]  # type: ignore[union-attr]
    w.twilio.created.clear()
    res = _run(w.controller.transfer(21, LEG_A, target_team_id=5))
    assert res["target_agent_ids"] == [22]
    assert [_identity_and_query(c)[0] for c in w.twilio.created] == ["agent_22"]


def test_team_ring_exception_is_logged_without_pii() -> None:
    from structlog.testing import capture_logs  # noqa: PLC0415

    w = _team_world()
    real_create = w.controller._cc.create_client_call

    async def flaky_create(**kwargs: Any) -> str | None:
        if kwargs["to"].startswith("client:agent_22?"):
            raise RuntimeError(f"boom for {kwargs['to']}")
        return await real_create(**kwargs)

    w.controller._cc.create_client_call = flaky_create  # type: ignore[method-assign]
    with capture_logs() as logs:
        res = _ring_team(w)
    assert res["target_agent_ids"] == [21]
    (failed,) = [e for e in logs if e["event"] == "phone_transfer_ring_failed"]
    assert failed["agent_id"] == 22 and failed["error_type"] == "RuntimeError"
    assert "+60123456700" not in repr(failed)  # the caller number never reaches the log


# --- Task 4: no answer -> back to L1 + callback; Resume; escalate; state ---


def _status(w: _World, leg: str, status: str) -> Any:
    return _run(w.controller.on_transfer_status(CALLER, leg, status))


def _ran(w: _World, job: Any) -> tuple[list[Any], list[Any], list[Any]]:
    """Run `job` as the background task would; what Chatwoot received."""
    _run(w.controller.run_job(job))
    crm = w.controller._crm
    return crm.assigned, crm.labels, crm.notes


def _aisyah(w: _World) -> None:
    """Asker 17 is called Aisyah in these tests (the note names L1)."""
    w.presence.fetch_agents.return_value = [
        AgentRecord(id=17, name="Aisyah", availability_status="online"),
        *[a for a in w.presence.fetch_agents.return_value if a.id != 17],
    ]


def test_one_leg_unanswered_while_others_ring_does_nothing() -> None:
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert _status(w, LEG_A, "no-answer") is None
    s = _run(w.store.get(CALLER))
    assert s is not None and s.caller_state == "held" and s.last_transfer is None
    assert s.transfer is not None and transfer_legs(s.transfer) == {LEG_B: 22}
    assert w.twilio.twiml_for(CALLER) == []  # caller still on hold
    # The other member can still answer.
    twiml, _left, job = _run(w.controller.on_transfer_answer(CALLER, LEG_B))
    assert "<Conference" in twiml and job is not None and job.assignee_id == 22


def test_all_unanswered_returns_caller_to_l1_and_queues_callback() -> None:
    w = _team_world()
    _aisyah(w)
    _ring_team(w)
    w.dial_status()
    assert _status(w, LEG_A, "no-answer") is None
    job = _status(w, LEG_B, "busy")
    assert job is not None
    assert (job.conversation_id, job.assignee_id, job.team_id, job.label) == (
        "42",
        None,
        4,
        "l2_callback",
    )
    # Names are resolved by the background job, off the webhook's path.
    assert _ran(w, job) == (
        [("42", None, 4)],
        [("42", ["l2_callback"])],
        [("42", "L2 callback requested by Aisyah for L2 Support (transfer not answered).")],
    )
    (twiml,) = w.twilio.twiml_for(CALLER)
    assert "<Conference" in twiml and f"proton-{CALLER}" in twiml  # back with L1
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "conference"
    assert s.legs == {AGENT: 17}
    assert s.last_transfer is not None and s.last_transfer["outcome"] == "unanswered"
    assert w.twilio.statuses_for(AGENT) == []  # L1 is never hung up
    # A late status for a leg that already ended changes nothing.
    assert _status(w, LEG_A, "no-answer") is None
    assert len(w.twilio.twiml_for(CALLER)) == 1


def test_unanswered_after_l1_left_apology_and_callback() -> None:
    """Review Focus 2: L1 hung up while the team rang; nobody answered. The
    caller hears the apology (never stranded) and the callback is queued."""
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    w.twilio_post(
        f"/webhooks/phone/conference-status?caller_sid={CALLER}",
        {"CallSid": AGENT, "StatusCallbackEvent": "participant-leave"},
    )
    assert w.twilio.twiml_for(CALLER) == []  # still waiting for the team
    assert _status(w, LEG_A, "failed") is None
    job = _status(w, LEG_B, "no-answer")
    (twiml,) = w.twilio.twiml_for(CALLER)
    assert "<Say" in twiml and "<Hangup/>" in twiml
    assert CALLER not in w.store._sessions.docs
    assert job is not None and (job.assignee_id, job.team_id) == (None, 4)
    assert _ran(w, job)[2] == [
        ("42", "L2 callback requested by Aina for L2 Support (transfer not answered).")
    ]


def test_agent_ring_unanswered_assigns_that_agent() -> None:
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    w.dial_status()
    job = _status(w, LEG_A, "no-answer")
    assert job is not None and job.assignee_id == 21
    # The agent's team is looked up by the background job, with the names.
    assert _ran(w, job) == (
        [("42", 21, 4)],
        [("42", ["l2_callback"])],
        [("42", "L2 callback requested by Aina for Dina (transfer not answered).")],
    )
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "conference"


def test_agent_ring_unanswered_outside_any_team_makes_no_callback() -> None:
    """I2: a colleague in no team is not L2. Nobody answered: the caller is
    back with L1, the case stays where it is (no reassignment, no label)."""
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 31))
    assert w.store._sessions.docs[CALLER]["transfer"]["callback_team_id"] is None
    w.dial_status()
    assert _status(w, TARGET, "busy") is None
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]  # back with L1
    s = _run(w.store.get(CALLER))
    assert s is not None and s.last_transfer is not None
    assert s.last_transfer["outcome"] == "unanswered" and s.last_transfer["callback"] is False
    crm = w.controller._crm
    assert crm.assigned == [] and crm.labels == [] and crm.notes == []


def test_canceled_last_leg_returns_caller_without_callback() -> None:
    """Ruling 1: only no-answer/busy/failed mean "nobody answered". A
    `canceled` we did not cause still frees the caller, but makes no job."""
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert _status(w, LEG_A, "canceled") is None
    assert _status(w, LEG_B, "canceled") is None
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "conference"
    assert s.last_transfer is not None and s.last_transfer["outcome"] == "canceled"
    # One real no-answer among the ended legs is enough for the callback.
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert _status(w, LEG_A, "no-answer") is None
    job = _status(w, LEG_B, "canceled")
    assert job is not None and job.team_id == 4
    s = _run(w.store.get(CALLER))
    assert s is not None and s.last_transfer is not None
    assert s.last_transfer["outcome"] == "unanswered"


def test_canceled_last_leg_after_l1_left_still_apologises() -> None:
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    w.dial_status()
    w.twilio_post(
        f"/webhooks/phone/conference-status?caller_sid={CALLER}",
        {"CallSid": AGENT, "StatusCallbackEvent": "participant-leave"},
    )
    assert _status(w, LEG_A, "canceled") is None
    (twiml,) = w.twilio.twiml_for(CALLER)
    assert "<Say" in twiml and "<Hangup/>" in twiml
    assert CALLER not in w.store._sessions.docs


def test_all_legs_unanswered_at_once_returns_caller_exactly_once() -> None:
    """Every leg shares one ring timeout, so their statuses arrive together.
    The CAS serialises them: exactly one acts, once."""
    import asyncio  # noqa: PLC0415

    from chatbot.features.chat.phone.team_directory import Team  # noqa: PLC0415

    w = _team_world()
    members = tuple(range(40, 48))
    w.controller._teams.result = [Team(4, "L2 Support", members)]  # type: ignore[union-attr]
    w.registry.registered_ids.return_value = {17, *members}
    w.presence.fetch_agents.return_value = [
        AgentRecord(id=17, name="Aina", availability_status="online"),
        *[AgentRecord(id=m, name=f"M{m}", availability_status="online") for m in members],
    ]
    w.twilio.sids_for = {f"agent_{m}": f"CA{m:032d}" for m in members}
    _ring_team(w)
    w.dial_status()

    async def all_at_once() -> list[Any]:
        return list(
            await asyncio.gather(
                *(
                    w.controller.on_transfer_status(CALLER, f"CA{m:032d}", "no-answer")
                    for m in members
                )
            )
        )

    jobs = [j for j in asyncio.run(all_at_once()) if j is not None]
    assert len(jobs) == 1 and jobs[0].team_id == 4
    assert len(w.twilio.twiml_for(CALLER)) == 1
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "conference"


def test_status_webhook_schedules_the_callback_job() -> None:
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    w.dial_status()
    res = w.twilio_post(
        f"/webhooks/phone/transfer/status?caller_sid={CALLER}",
        {"CallSid": LEG_A, "CallStatus": "no-answer"},
    )
    assert res.status_code == 200
    crm = w.controller._crm
    assert crm.assigned == [("42", 21, 4)]
    assert crm.labels == [("42", ["l2_callback"])]
    assert crm.notes == [("42", "L2 callback requested by Aina for Dina (transfer not answered).")]


def test_unanswered_without_conversation_makes_no_job() -> None:
    w = _team_world()
    w.log.found = None
    _ring_team(w)
    w.dial_status()
    _status(w, LEG_A, "no-answer")
    assert _status(w, LEG_B, "no-answer") is None
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]  # never depends on it


def test_unanswered_flag_off_keeps_caller_on_hold() -> None:
    """Ruling 2: with no team directory the caller stays on hold with L1, as
    today, and no job is made."""
    w = _World()
    _run(w.controller.transfer(17, AGENT, 23))
    w.dial_status()
    assert _status(w, TARGET, "no-answer") is None
    assert w.twilio.twiml_for(CALLER) == []
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "held"


def test_resume_cancels_all_legs_without_callback() -> None:
    """Review Focus 3: Resume is L1 cancelling the transfer."""
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert _run(w.controller.resume(17, AGENT)) == {"state": "connected"}
    assert w.twilio.statuses_for(LEG_A) == ["canceled"]
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    moved = len(w.twilio.twiml_for(CALLER))
    assert _status(w, LEG_A, "canceled") is None
    assert _status(w, LEG_B, "canceled") is None
    assert len(w.twilio.twiml_for(CALLER)) == moved  # no further redirect
    assert w.controller._crm.assigned == []


def test_escalate_callback_to_offline_member() -> None:
    from chatbot.features.chat.phone.hold_transfer import CallbackJob  # noqa: PLC0415

    w = _team_world()
    out, job = _run(
        w.controller.escalate_callback(17, AGENT, target_agent_id=23, reason="  brake noise  ")
    )
    assert out == {"state": "escalated", "assignee_id": 23, "team_id": 4}
    assert job == CallbackJob(
        "42", 23, 4, "l2_callback", "L2 callback requested by Aina for Badrul. Reason: brake noise"
    )
    # The call is untouched: nothing rung, nothing redirected, nothing saved.
    assert w.twilio.created == [] and w.twilio.updates == []
    assert w.store._sessions.docs == {} and w.store._legs.docs == {}


def test_escalate_callback_to_team_while_held() -> None:
    w = _team_world()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    before = dict(w.store._sessions.docs[CALLER])
    n_updates = len(w.twilio.updates)
    out, job = _run(w.controller.escalate_callback(17, AGENT, target_team_id=4, reason="x" * 300))
    assert out == {"state": "escalated", "assignee_id": None, "team_id": 4}
    assert job.note == "L2 callback requested by Aina for L2 Support. Reason: " + "x" * 200
    assert w.store._sessions.docs[CALLER] == before
    assert len(w.twilio.updates) == n_updates and w.twilio.created == []


def test_escalate_callback_names_fall_back_to_ids() -> None:
    """Presence down: a target still known from the team directory is
    accepted, and the names fall back to ids."""
    w = _team_world()
    w.presence.fetch_agents.side_effect = RuntimeError("chatwoot down")
    _out, job = _run(w.controller.escalate_callback(17, AGENT, target_team_id=4))
    assert job.note == "L2 callback requested by Agent #17 for L2 Support."
    _out, job = _run(w.controller.escalate_callback(17, AGENT, target_agent_id=21))
    assert (job.assignee_id, job.team_id) == (21, 4)
    assert job.note == "L2 callback requested by Agent #17 for Agent #21."


def test_escalate_callback_requires_conversation() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    w.log.found = None
    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.escalate_callback(17, AGENT, target_agent_id=23))
    assert (e.value.status_code, e.value.detail) == (409, "No conversation is linked to this call")
    assert w.twilio.updates == [] and w.store._sessions.docs == {}


def test_escalate_callback_requires_one_target() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    for kwargs in ({}, {"target_agent_id": 23, "target_team_id": 4}):
        with pytest.raises(HoldTransferError) as e:
            _run(w.controller.escalate_callback(17, AGENT, **kwargs))
        assert (e.value.status_code, e.value.detail) == (422, "Choose one agent or one team")
    assert w.twilio.updates == []


def test_escalate_callback_disabled_without_crm() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _World()
    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.escalate_callback(17, AGENT, target_agent_id=23))
    assert (e.value.status_code, e.value.detail) == (404, "Team transfer is disabled")


def test_escalate_callback_on_a_colleagues_call_is_refused() -> None:
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.escalate_callback(22, AGENT, target_agent_id=23))
    assert e.value.status_code == 403


def test_callback_job_swallows_chatwoot_failure() -> None:
    """Review Focus 5: a Chatwoot failure is logged, the other writes still run,
    and the background task returns normally."""
    from structlog.testing import capture_logs  # noqa: PLC0415

    from chatbot.features.chat.phone.hold_transfer import CallbackJob  # noqa: PLC0415

    w = _team_world()
    crm = w.controller._crm

    async def boom(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("chatwoot 500")

    crm.assign_conversation = boom
    job = CallbackJob("42", None, 4, "l2_callback", "note")
    with capture_logs() as logs:
        assert _run(w.controller.run_job(job)) is None
    assert any(e["event"] == "phone_transfer_assign_failed" for e in logs)
    assert crm.labels == [("42", ["l2_callback"])] and crm.notes == [("42", "note")]


def test_call_state_reports_transferring_then_unanswered() -> None:
    w = _team_world()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    assert _run(w.controller.call_state(17, AGENT))[0] == {
        "state": "held",
        "ringing_agent_ids": [],
        "team_id": None,
        "last_transfer": None,
    }
    _ring_team(w)
    assert _run(w.controller.call_state(17, AGENT))[0] == {
        "state": "transferring",
        "ringing_agent_ids": [21, 22],
        "team_id": 4,
        "last_transfer": None,
    }
    _status(w, LEG_A, "no-answer")
    assert _run(w.controller.call_state(17, AGENT))[0]["ringing_agent_ids"] == [22]
    _status(w, LEG_B, "no-answer")
    got, watchdog_job = _run(w.controller.call_state(17, AGENT))
    assert watchdog_job is None
    assert got["state"] == "in_room" and got["ringing_agent_ids"] == []
    assert got["team_id"] is None
    assert got["last_transfer"] == {
        "outcome": "unanswered",
        "agent_id": None,
        "at": w.now,
        "callback": True,
    }
    # Someone else's leg on this call.
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.call_state(22, AGENT))
    assert (e.value.status_code, e.value.detail) == (403, "Not your call")


def test_call_state_none_for_unknown_leg() -> None:
    w = _team_world()
    assert _run(w.controller.call_state(17, AGENT)) == ({"state": "none"}, None)
    assert _run(w.controller.call_state(17, "CA00000000000000000000000000000000")) == (
        {"state": "none"},
        None,
    )
    assert w.twilio.updates == []


# --- Task 4 fix round 1: answer vs timeouts, watchdog, time-bounded CAS ----


class _ConflictingColl(_LockedDictColl):
    """Every compare-and-set loses while `conflict` is on; counts attempts."""

    def __init__(self) -> None:
        super().__init__()
        self.conflict = False
        self.cas_calls = 0

    def cas(self, doc_id: str, expected_version: int, data: dict[str, Any]) -> bool:
        self.cas_calls += 1
        if self.conflict:
            return False
        return super().cas(doc_id, expected_version, data)


def _big_team_world(n: int) -> tuple[_World, list[str]]:
    from chatbot.features.chat.phone.team_directory import Team  # noqa: PLC0415

    w = _team_world()
    members = tuple(range(40, 40 + n))
    w.controller._teams.result = [Team(4, "L2 Support", members)]  # type: ignore[union-attr]
    w.registry.registered_ids.return_value = {17, *members}
    w.presence.fetch_agents.return_value = [
        AgentRecord(id=17, name="Aina", availability_status="online"),
        *[AgentRecord(id=m, name=f"M{m}", availability_status="online") for m in members],
    ]
    w.twilio.sids_for = {f"agent_{m}": f"CA{m:032d}" for m in members}
    _ring_team(w)
    w.dial_status()
    return w, [f"CA{m:032d}" for m in members]


@pytest.mark.parametrize("n", [4, 8])
def test_answer_wins_against_simultaneous_timeouts(n: int) -> None:
    """I1: the answer must not lose N-1 CAS rounds to the other legs' timeout
    statuses and be hung up, leaving its leg listed forever."""
    import asyncio  # noqa: PLC0415

    w, legs = _big_team_world(n)
    winner, others = legs[0], legs[1:]

    async def race() -> list[Any]:
        return list(
            await asyncio.gather(
                *(w.controller.on_transfer_status(CALLER, leg, "no-answer") for leg in others),
                w.controller.on_transfer_answer(CALLER, winner),
            )
        )

    *statuses, (twiml, _left, job) = asyncio.run(race())
    assert "<Conference" in twiml and f"proton-{CALLER}" in twiml
    assert statuses == [None] * (n - 1)  # no callback: someone answered
    assert job is not None and job.assignee_id == 40 and job.note is None
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.owner_agent_id == 40
    assert s.last_transfer is not None and s.last_transfer["outcome"] == "answered"
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]  # caller joined L2
    assert w.twilio.statuses_for(winner) == []
    # No leg is left ringing: each other leg either ended on its own (its
    # status landed first) or was cancelled by the winning answer.
    for leg in others:
        assert w.twilio.statuses_for(leg) in ([], ["canceled"])


def test_completed_status_for_a_listed_leg_ends_it() -> None:
    """An answer that gave up (<Hangup/>) leaves its leg listed; the leg's
    `completed` must end it, without counting as a no-answer."""
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert _status(w, LEG_A, "completed") is None
    s = _run(w.store.get(CALLER))
    assert s is not None and transfer_legs(s.transfer) == {LEG_B: 22}
    assert "no_answer" not in s.transfer
    job = _status(w, LEG_B, "no-answer")
    assert job is not None and job.team_id == 4
    assert "<Conference" in w.twilio.twiml_for(CALLER)[-1]
    # Only completed/canceled: the caller returns, no callback.
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    assert _status(w, LEG_A, "completed") is None
    assert _status(w, LEG_B, "canceled") is None
    s = _run(w.store.get(CALLER))
    assert s is not None and s.last_transfer is not None
    assert s.last_transfer["outcome"] == "canceled" and s.caller_state == "conference"


def test_resume_racing_a_status_still_resumes() -> None:
    """Resume reads, a status writes first; Resume re-reads (flag on) instead
    of answering 409, and cancels the leg still ringing."""
    import asyncio  # noqa: PLC0415

    w = _team_world()
    _ring_team(w)
    w.dial_status()
    real_auth = w.controller._authorise
    status_done = asyncio.Event()
    seen = {"n": 0}

    async def auth(agent_id: int, call_sid: str) -> Any:
        out = await real_auth(agent_id, call_sid)
        seen["n"] += 1
        if seen["n"] == 1:
            await status_done.wait()  # resume holds a stale version
        return out

    w.controller._authorise = auth  # type: ignore[method-assign]

    async def status() -> Any:
        r = await w.controller.on_transfer_status(CALLER, LEG_A, "no-answer")
        status_done.set()
        return r

    async def both() -> list[Any]:
        return list(await asyncio.gather(w.controller.resume(17, AGENT), status()))

    resumed, job = asyncio.run(both())
    assert resumed == {"state": "connected"} and job is None
    assert seen["n"] >= 2  # resume re-read after its CAS lost
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    assert w.twilio.statuses_for(LEG_A) == []  # it ended on its own
    (twiml,) = w.twilio.twiml_for(CALLER)
    assert "<Conference" in twiml
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "conference"


def _lose_status_then_recover(
    w: _World, monkeypatch: pytest.MonkeyPatch
) -> tuple[_ConflictingColl, list[Any]]:
    """A status that exhausts its deadline: its leg stays listed."""
    from structlog.testing import capture_logs  # noqa: PLC0415

    from chatbot.features.chat.phone import hold_transfer as ht  # noqa: PLC0415

    coll = _ConflictingColl()
    coll.docs = w.store._sessions.docs
    w.store._sessions = coll
    _ring_team(w)
    w.dial_status()
    monkeypatch.setattr(ht, "_CAS_DEADLINE_SECONDS", 0.05)
    coll.conflict = True
    with capture_logs() as logs:
        assert _status(w, LEG_A, "no-answer") is None
        assert _status(w, LEG_B, "no-answer") is None
    coll.conflict = False
    s = _run(w.store.get(CALLER))
    assert s is not None and transfer_legs(s.transfer) == {LEG_A: 21, LEG_B: 22}
    return coll, logs


def test_status_gives_up_with_context_then_hold_loop_watchdog_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _team_world()
    _coll, logs = _lose_status_then_recover(w, monkeypatch)
    gave_up = [e for e in logs if e["event"] == "hold_transfer_webhook_gave_up_after_conflicts"]
    assert {(e["caller_sid"], e["leg_sid"]) for e in gave_up} == {(CALLER, LEG_A), (CALLER, LEG_B)}
    # Not yet overdue: the hold loop carries on, nothing fires.
    w.now += w.settings.phone_agent_ring_timeout_seconds + 14
    res = w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})
    assert HOLD_URL in res.text and w.twilio.statuses_for(LEG_A) == []
    # Overdue: the next hold segment returns the caller to L1, once.
    w.now += 2
    res = w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})
    assert "<Conference" in res.text and f"proton-{CALLER}" in res.text
    assert w.twilio.statuses_for(LEG_A) == ["canceled"]
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    assert w.twilio.twiml_for(CALLER) == []  # moved by this response, not REST
    crm = w.controller._crm
    assert crm.assigned == [("42", None, 4)]  # the job ran in the background
    assert crm.notes == [
        ("42", "L2 callback requested by Aina for L2 Support (transfer not answered).")
    ]
    s = _run(w.store.get(CALLER))
    assert s is not None and s.transfer is None and s.caller_state == "conference"
    assert s.last_transfer is not None and s.last_transfer["outcome"] == "unanswered"
    # Exactly once: a later segment / late statuses change nothing.
    w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})
    assert _status(w, LEG_A, "canceled") is None
    assert len(crm.assigned) == 1 and w.twilio.statuses_for(LEG_A) == ["canceled"]


def test_hold_loop_watchdog_apologises_when_l1_left(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _team_world()
    _lose_status_then_recover(w, monkeypatch)
    w.twilio_post(
        f"/webhooks/phone/conference-status?caller_sid={CALLER}",
        {"CallSid": AGENT, "StatusCallbackEvent": "participant-leave"},
    )
    w.now += w.settings.phone_agent_ring_timeout_seconds + 16
    res = w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})
    assert "<Say" in res.text and "<Hangup/>" in res.text
    assert CALLER not in w.store._sessions.docs
    assert w.controller._crm.assigned == [("42", None, 4)]


def test_call_state_watchdog_recovers_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _team_world()
    _lose_status_then_recover(w, monkeypatch)
    state, job = _run(w.controller.call_state(17, AGENT))
    assert state["state"] == "transferring" and job is None  # not overdue yet
    w.now += w.settings.phone_agent_ring_timeout_seconds + 16
    state, job = _run(w.controller.call_state(17, AGENT))
    assert state["state"] == "in_room" and state["ringing_agent_ids"] == []
    assert state["last_transfer"]["outcome"] == "unanswered"
    assert job is not None and (job.assignee_id, job.team_id) == (None, 4)
    (twiml,) = w.twilio.twiml_for(CALLER)  # one REST move back to L1
    assert "<Conference" in twiml
    assert w.twilio.statuses_for(LEG_A) == ["canceled"]
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    state, again = _run(w.controller.call_state(17, AGENT))
    assert state["state"] == "in_room" and again is None
    assert len(w.twilio.twiml_for(CALLER)) == 1


def test_watchdog_ignores_flag_off_and_legacy_shapes() -> None:
    w = _World()
    _run(w.controller.transfer(17, AGENT, 23))
    w.dial_status()
    assert "rung_at" not in w.store._sessions.docs[CALLER]["transfer"]
    w.now += 600  # well past any ring timeout, inside the hold cap
    res = w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})
    assert HOLD_URL in res.text and w.twilio.statuses_for(TARGET) == []
    assert w.store._sessions.docs[CALLER]["transfer"] is not None
    # Flag on, but a session written before the deploy (no `rung_at`).
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    w.dial_status()
    doc = w.store._sessions.docs[CALLER]
    assert doc["transfer"]["rung_at"] == w.now  # flag on: stamped at ring time
    doc["transfer"] = {
        "target_agent_id": 21,
        "target_leg_sid": LEG_A,
        "mode": "cold",
        "from_agent_id": 17,
    }
    w.now += 600
    res = w.twilio_post(f"/webhooks/phone/hold/next?caller_sid={CALLER}", {"CallSid": CALLER})
    assert HOLD_URL in res.text and w.twilio.statuses_for(LEG_A) == []
    state, job = _run(w.controller.call_state(17, AGENT))
    assert state["state"] == "transferring" and job is None


def test_apology_branch_runs_once_for_a_duplicate_final_status() -> None:
    """Minor 1: two deliveries of the last leg's status, both read before
    either acts. The CAS lets one apologise and queue the job."""
    import asyncio  # noqa: PLC0415

    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    w.dial_status()
    w.twilio_post(
        f"/webhooks/phone/conference-status?caller_sid={CALLER}",
        {"CallSid": AGENT, "StatusCallbackEvent": "participant-leave"},
    )
    real_get = w.store.get
    state: dict[str, Any] = {"reads": 0, "gate": None}

    async def gated_get(caller_sid: str) -> Any:
        s = await real_get(caller_sid)
        state["reads"] += 1
        if state["reads"] <= 2:
            if state["reads"] == 2:
                state["gate"].set()
            await state["gate"].wait()
        return s

    w.store.get = gated_get  # type: ignore[method-assign]

    async def both() -> list[Any]:
        state["gate"] = asyncio.Event()
        return list(
            await asyncio.gather(
                w.controller.on_transfer_status(CALLER, LEG_A, "no-answer"),
                w.controller.on_transfer_status(CALLER, LEG_A, "no-answer"),
            )
        )

    jobs = [j for j in asyncio.run(both()) if j is not None]
    assert len(jobs) == 1
    (twiml,) = w.twilio.twiml_for(CALLER)
    assert "<Say" in twiml and "<Hangup/>" in twiml
    assert CALLER not in w.store._sessions.docs


def test_flag_off_keeps_three_cas_attempts() -> None:
    """Minor 2: without a team directory every webhook keeps today's budget."""
    from chatbot.features.chat.phone.hold_transfer import _HANGUP  # noqa: PLC0415

    w = _World()
    coll = _ConflictingColl()
    coll.docs = w.store._sessions.docs
    w.store._sessions = coll
    _run(w.controller.transfer(17, AGENT, 23))
    w.dial_status()
    coll.conflict = True
    coll.cas_calls = 0
    assert _status(w, TARGET, "no-answer") is None
    assert coll.cas_calls == 3
    coll.cas_calls = 0
    assert _run(w.controller.on_transfer_answer(CALLER, TARGET)) == (_HANGUP, [], None)
    assert coll.cas_calls == 3
    coll.cas_calls = 0
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.resume(17, AGENT))
    assert e.value.status_code == 409 and coll.cas_calls == 1  # Resume: one try, as today


# --- final review fix wave -------------------------------------------------


def test_transfer_sends_a_sip_from_to_l2_as_a_number() -> None:
    """I1: over SIP the agent leg's From is a SIP URI. L2's pop-up card only
    takes a number, so the transfer carries the normalised caller id."""
    w = _team_world()
    w.twilio.legs[AGENT]["from_"] = "sip:+60123456701@trunk.example;transport=tls"
    _ring_team(w)
    for create in w.twilio.created:
        assert _identity_and_query(create)[1]["caller"] == ["+60123456701"]
    assert w.store._sessions.docs[CALLER]["caller_from"] == "+60123456701"


def test_transfer_with_an_unusable_from_sends_no_caller() -> None:
    """I1: a From that is not a number (anonymous SIP user) is today's unknown
    caller: no `caller` parameter at all."""
    w = _team_world()
    w.twilio.legs[AGENT]["from_"] = "sip:anonymous@trunk.example"
    _ring_team(w)
    for create in w.twilio.created:
        assert "caller" not in _identity_and_query(create)[1]


def test_flag_off_transfer_keeps_a_plain_number_unchanged() -> None:
    """I1 regression guard: flag off, an E.164 From reaches L2 as before."""
    w = _World()
    w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 23})
    (create,) = w.twilio.created
    assert _identity_and_query(create)[1]["caller"] == ["+60123456700"]


def test_agent_ring_team_is_resolved_at_transfer_time() -> None:
    """I2: the agent target's first team is looked up by the transfer request
    (an agent request), so the no-answer webhook never calls Chatwoot."""
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    assert w.store._sessions.docs[CALLER]["transfer"]["callback_team_id"] == 4
    w.dial_status()
    w.controller._teams.result = []  # type: ignore[union-attr]  # would find no team now
    job = _status(w, LEG_A, "no-answer")
    assert job is not None and (job.assignee_id, job.team_id) == (21, 4)
    s = _run(w.store.get(CALLER))
    assert s is not None and s.last_transfer is not None
    assert s.last_transfer["callback"] is True


def test_agent_ring_team_lookup_failure_rings_without_callback() -> None:
    """I2: a failed team lookup never blocks the transfer; with no team known
    a no-answer makes no callback."""
    w = _team_world()

    async def boom() -> list[Any]:
        raise RuntimeError("chatwoot down")

    w.controller._teams.teams = boom  # type: ignore[union-attr, method-assign]
    res = _run(w.controller.transfer(17, AGENT, 21))
    assert res["state"] == "transferring"
    assert w.store._sessions.docs[CALLER]["transfer"]["callback_team_id"] is None
    w.dial_status()
    assert _status(w, LEG_A, "no-answer") is None


def test_last_transfer_callback_flag() -> None:
    """I2: `callback` is true only when a job was really made."""
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    _status(w, LEG_A, "no-answer")
    assert _status(w, LEG_B, "no-answer") is not None
    assert _run(w.store.get(CALLER)).last_transfer["callback"] is True
    # No linked conversation: no job, so no callback.
    w = _team_world()
    w.log.found = None
    _ring_team(w)
    w.dial_status()
    _status(w, LEG_A, "no-answer")
    assert _status(w, LEG_B, "no-answer") is None
    assert _run(w.store.get(CALLER)).last_transfer["callback"] is False
    # Canceled, and answered: no callback either.
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    _status(w, LEG_A, "canceled")
    _status(w, LEG_B, "canceled")
    assert _run(w.store.get(CALLER)).last_transfer["callback"] is False
    w = _team_world()
    _ring_team(w)
    w.dial_status()
    _run(w.controller.on_transfer_answer(CALLER, LEG_A))
    assert _run(w.store.get(CALLER)).last_transfer["callback"] is False


def test_flag_off_last_transfer_and_transfer_record_unchanged() -> None:
    """I2 regression guard: flag off, no new keys are stored."""
    w = _World()
    _run(w.controller.transfer(17, AGENT, 23))
    assert "callback_team_id" not in w.store._sessions.docs[CALLER]["transfer"]
    w.dial_status()
    _status(w, TARGET, "no-answer")
    assert set(w.store._sessions.docs[CALLER]["last_transfer"]) == {"outcome", "agent_id", "at"}


def test_flag_on_cas_loop_gives_up_after_three_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    """I4: the answer webhook's worst case is the CAS deadline plus Twilio and
    Firestore time, well under Twilio's 15 s: the deadline is 3 s."""
    from types import SimpleNamespace as NS  # noqa: PLC0415

    from chatbot.features.chat.phone import hold_transfer as ht  # noqa: PLC0415

    w = _team_world()
    coll = _ConflictingColl()
    coll.docs = w.store._sessions.docs
    w.store._sessions = coll
    _ring_team(w)
    w.dial_status()
    ticks = iter(range(1000))  # each read of the clock = one more second
    monkeypatch.setattr(ht, "time", NS(monotonic=lambda: float(next(ticks)), time=ht.time.time))
    coll.conflict = True
    coll.cas_calls = 0
    assert _run(w.controller.on_transfer_answer(CALLER, LEG_A)) == (ht._HANGUP, [], None)
    assert ht._CAS_DEADLINE_SECONDS == 3.0
    assert coll.cas_calls == 3  # tries at t=1, 2, 3 s, then gives up


def test_transfer_conflict_after_hold_puts_the_caller_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """I5: the session changed while the legs rang (409). The legs are
    cancelled and the caller, put on hold by this transfer, is back in the
    room with L1."""
    w = _team_world()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    assert w.agent("resume", {"call_sid": AGENT}).status_code == 200
    real_ring = w.controller._ring

    async def ring_then_someone_writes(*a: Any, **k: Any) -> dict[str, int]:
        out = await real_ring(*a, **k)
        w.store._sessions.docs[CALLER]["version"] += 1  # a concurrent writer
        return out

    monkeypatch.setattr(w.controller, "_ring", ring_then_someone_writes)
    moved = len(w.twilio.twiml_for(CALLER))
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    with pytest.raises(HoldTransferError) as e:
        _ring_team(w)
    assert e.value.status_code == 409
    assert w.twilio.statuses_for(LEG_A) == ["canceled"]
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    twiml = w.twilio.twiml_for(CALLER)
    assert len(twiml) == moved + 2  # to hold by the transfer, then back
    assert "<Conference" in twiml[-1]
    doc = w.store._sessions.docs[CALLER]
    assert doc["transfer"] is None and doc["caller_state"] == "conference"


def test_refused_transfer_leaves_a_caller_l1_had_held_on_hold() -> None:
    """I5: L1 had already put the caller on hold; the refused transfer did
    not, so the caller stays on hold (Resume is still offered)."""
    w = _team_world()
    w.agent("hold", {"call_sid": AGENT})
    w.dial_status()
    w.twilio.fail_create = {"agent_21", "agent_22"}
    moved = len(w.twilio.twiml_for(CALLER))
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    with pytest.raises(HoldTransferError) as e:
        _ring_team(w)
    assert e.value.status_code == 502
    assert len(w.twilio.twiml_for(CALLER)) == moved
    assert w.store._sessions.docs[CALLER]["caller_state"] == "held"


def test_flag_off_refused_transfer_keeps_the_caller_on_hold() -> None:
    """I5 regression guard: flag off, today's behaviour exactly -- the caller
    stays on hold with L1, who can Resume."""
    w = _World()
    w.twilio.fail_create = {"agent_23"}
    res = w.agent("transfer", {"call_sid": AGENT, "target_agent_id": 23})
    assert res.status_code == 502
    assert w.twilio.twiml_for(CALLER) == []
    assert w.store._sessions.docs[CALLER]["caller_state"] == "held"
    assert HOLD_URL in w.dial_status().text
    assert w.agent("resume", {"call_sid": AGENT}).status_code == 200


def test_transfer_conflict_cancels_legs_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minor 4: the 409 path cancels every rung leg in one concurrent round."""
    import time  # noqa: PLC0415

    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    delay = 0.2
    w = _team_world()
    real_ring = w.controller._ring

    async def ring_then_someone_writes(*a: Any, **k: Any) -> dict[str, int]:
        out = await real_ring(*a, **k)
        w.store._sessions.docs[CALLER]["version"] += 1
        return out

    monkeypatch.setattr(w.controller, "_ring", ring_then_someone_writes)
    ended = _slow_end_calls(w, delay)
    t0 = time.monotonic()
    with pytest.raises(HoldTransferError):
        _ring_team(w)
    elapsed = time.monotonic() - t0
    assert sorted(ended) == [(LEG_A, True), (LEG_B, True)]
    assert elapsed < 1.75 * delay, elapsed  # sequential would be 2 x delay


def test_escalate_callback_rejects_an_unknown_target() -> None:
    """Minor 3: an id that is neither a team, a team member nor a known agent
    is refused before any Chatwoot write is queued."""
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    for kwargs in ({"target_team_id": 9}, {"target_agent_id": 99}):
        with pytest.raises(HoldTransferError) as e:
            _run(w.controller.escalate_callback(17, AGENT, **kwargs))
        assert (e.value.status_code, e.value.detail) == (422, "Unknown agent or team")
    # A known agent in no team (presence list) is accepted.
    out, _job = _run(w.controller.escalate_callback(17, AGENT, target_agent_id=31))
    assert out == {"state": "escalated", "assignee_id": 31, "team_id": None}
    assert w.twilio.updates == [] and w.store._sessions.docs == {}


def test_escalate_callback_when_nothing_can_be_checked_is_503() -> None:
    """Minor 3: with both lookups failed the target cannot be checked: a
    retryable 503, not a claim that the id is unknown."""
    from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

    w = _team_world()
    w.presence.fetch_agents.side_effect = RuntimeError("chatwoot down")
    w.controller._teams.result = []  # type: ignore[union-attr]
    with pytest.raises(HoldTransferError) as e:
        _run(w.controller.escalate_callback(17, AGENT, target_agent_id=21))
    assert (e.value.status_code, e.value.detail) == (
        503,
        "Could not check the agent or team; try again",
    )


@pytest.mark.parametrize("first", ["answer", "watchdog"])
@pytest.mark.parametrize("mode", ["cold", "warm"])
def test_call_state_watchdog_racing_a_late_answer_has_one_winner(mode: str, first: str) -> None:
    """Minor 7 (permanent race guard): L1's poll runs the watchdog just as a
    late answer arrives. Both read the same session before either writes;
    `first` decides whose compare-and-set lands first. Exactly one acts, the
    answering leg is never cancelled if it won, and the caller is moved
    exactly once."""
    import asyncio  # noqa: PLC0415

    from chatbot.features.chat.phone.hold_transfer import _HANGUP  # noqa: PLC0415

    w = _team_world()
    _ring_team(w, mode=mode)
    w.dial_status()
    w.now += w.settings.phone_agent_ring_timeout_seconds + 16  # overdue
    real_get, real_save = w.store.get, w.store.save
    gate: dict[str, Any] = {"reads": 0}

    async def gated_get(caller_sid: str) -> Any:
        s = await real_get(caller_sid)
        gate["reads"] += 1
        if gate["reads"] <= 2:  # both first reads happen before any write
            if gate["reads"] == 2:
                gate["read"].set()
            await gate["read"].wait()
        return s

    async def ordered_save(s: Any, dropped_legs: tuple[str, ...] = ()) -> bool:
        lt = s.last_transfer or {}
        who = {"answered": "answer", "unanswered": "watchdog"}.get(lt.get("outcome"))
        if who is not None and who != first and not gate["saved"].is_set():
            await gate["saved"].wait()  # the designated winner writes first
        ok = await real_save(s, dropped_legs)
        if who == first:
            gate["saved"].set()
        return ok

    w.store.get = gated_get  # type: ignore[method-assign]
    w.store.save = ordered_save  # type: ignore[method-assign]

    async def race() -> list[Any]:
        gate["read"], gate["saved"] = asyncio.Event(), asyncio.Event()
        return list(
            await asyncio.gather(
                w.controller.call_state(17, AGENT),
                w.controller.on_transfer_answer(CALLER, LEG_A),
            )
        )

    (state, watchdog_job), (twiml, _left, answer_job) = asyncio.run(race())
    assert len(w.twilio.twiml_for(CALLER)) == 1  # the caller is moved once
    assert w.twilio.statuses_for(LEG_B) == ["canceled"]
    s = _run(real_get(CALLER))
    assert s is not None and s.transfer is None
    if first == "answer":
        assert "<Conference" in twiml and answer_job is not None and watchdog_job is None
        assert w.twilio.statuses_for(LEG_A) == []  # the winner is never cancelled
        assert s.owner_agent_id == 21 and s.last_transfer["outcome"] == "answered"
        assert state["state"] == ("none" if mode == "cold" else "in_room")
    else:
        assert twiml == _HANGUP and answer_job is None
        assert watchdog_job is not None and watchdog_job.team_id == 4
        assert w.twilio.statuses_for(LEG_A) == ["canceled"]
        assert s.owner_agent_id == 17 and s.last_transfer["outcome"] == "unanswered"
        assert state["state"] == "in_room"


def test_without_leg_keeps_the_rest_of_a_team_ring() -> None:
    """Minor 8 regression guard: only a team ring (no legacy keys) can have
    legs left after one ends; an agent ring has exactly one leg."""
    from chatbot.features.chat.phone.hold_transfer import _without_leg  # noqa: PLC0415

    t = {"kind": "team", "targets": {LEG_A: 21, LEG_B: 22, LEG_C: 23}, "team_id": 4}
    assert _without_leg(t, {LEG_B: 22, LEG_C: 23}, no_answer=True) == {
        "kind": "team",
        "targets": {LEG_B: 22, LEG_C: 23},
        "team_id": 4,
        "no_answer": True,
    }
    w = _team_world()
    _run(w.controller.transfer(17, AGENT, 21))
    agent_ring = w.store._sessions.docs[CALLER]["transfer"]
    assert len(agent_ring["targets"]) == 1 and "target_leg_sid" in agent_ring
