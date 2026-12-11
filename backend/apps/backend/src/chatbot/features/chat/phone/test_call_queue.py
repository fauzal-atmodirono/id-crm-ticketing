"""RFP 4.63/4.66 + B-IVR-09: call queue visits, hang-up tracking, KPIs."""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

import chatbot.features.chat.router as router_module
from chatbot.features.chat.phone.call_queue import (
    CallQueueReadError,
    CallQueueStore,
    build_call_queue_store,
)
from chatbot.features.chat.phone.test_handoff import _client as _handoff_client
from chatbot.features.chat.phone.test_handoff import _DialLog
from chatbot.platform.config import Settings

T0 = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)


def _sign(token: str, url: str, params: dict[str, str]) -> str:
    s = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), s.encode(), hashlib.sha1).digest()).decode()


@pytest.fixture(autouse=True)
def _fake_gemini_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-a-real-credential")


@pytest.fixture(autouse=True)
def _no_abandon_defer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Final review I1 defers the status callback's abandoned close ~5 s;
    the TestClient runs that background task inline, so skip the wait."""
    monkeypatch.setattr(router_module, "_QUEUE_ABANDON_DEFER_SECONDS", 0.0)


@pytest.fixture
async def store(tmp_path) -> CallQueueStore:
    s = build_call_queue_store(f"sqlite:///{tmp_path}/q.db", "UTC")
    await s.init()
    return s


async def test_enter_is_idempotent(store: CallQueueStore) -> None:
    a = await store.enter("CA1", urgent=False, now=T0)
    b = await store.enter("CA1", urgent=True, now=T0 + timedelta(seconds=9))
    assert a.attempts == 0 and b.attempts == 0
    assert b.entered_at == T0 and b.urgent is False


async def test_bump_attempt_debounces_redelivery(store: CallQueueStore) -> None:
    await store.enter("CA1", urgent=False, now=T0)
    assert await store.bump_attempt("CA1", T0 + timedelta(seconds=20)) == 1
    assert await store.bump_attempt("CA1", T0 + timedelta(seconds=22)) == 1
    assert await store.bump_attempt("CA1", T0 + timedelta(seconds=40)) == 2
    assert await store.bump_attempt("unknown", T0) == 0


async def test_close_is_idempotent(store: CallQueueStore) -> None:
    await store.enter("CA1", urgent=False, now=T0)
    assert await store.close("CA1", "answered", T0 + timedelta(seconds=10)) is True
    assert await store.close("CA1", "abandoned", T0 + timedelta(seconds=30)) is False
    v = await store.get("CA1")
    assert v is not None and v.outcome == "answered"
    assert v.answered_after_seconds == 10


async def test_daily_stats_counts_answered_within_target(store: CallQueueStore) -> None:
    await store.enter("A", urgent=False, now=T0)
    await store.enter("B", urgent=False, now=T0)
    await store.enter("C", urgent=False, now=T0)
    await store.close("A", "answered", T0 + timedelta(seconds=15))
    await store.close("B", "answered", T0 + timedelta(seconds=40))
    await store.close("C", "voicemail", T0 + timedelta(seconds=50))
    rows = await store.daily_stats(date(2026, 11, 10), date(2026, 11, 10), now=T0)
    # Task 30 only ADDS keys: every key that existed before keeps its meaning.
    assert len(rows) == 1
    assert {
        k: rows[0][k]
        for k in ("day", "offered", "answered", "answered_within_target", "abandoned",
                  "voicemail", "avg_queue_seconds", "max_queue_seconds")
    } == {"day": "2026-11-10", "offered": 3, "answered": 2, "answered_within_target": 1,
          "abandoned": 0, "voicemail": 1, "avg_queue_seconds": 27.5,
          "max_queue_seconds": 40.0}


async def test_stale_open_visit_counts_abandoned(store: CallQueueStore) -> None:
    await store.enter("A", urgent=False, now=T0)
    fresh = await store.daily_stats(
        date(2026, 11, 10), date(2026, 11, 10), now=T0 + timedelta(seconds=200)
    )
    assert fresh[0]["abandoned"] == 0
    stale = await store.daily_stats(
        date(2026, 11, 10), date(2026, 11, 10), now=T0 + timedelta(seconds=301)
    )
    assert stale[0]["abandoned"] == 1
    v = await store.get("A")
    assert v is not None and v.outcome is None  # no write


async def test_store_fails_open() -> None:
    s = build_call_queue_store("sqlite:////nonexistent_dir_xyz/a.db", "UTC")
    assert (await s.enter("A", urgent=False)).call_sid == "A"
    assert await s.bump_attempt("A") == 0
    assert await s.close("A", "answered") is False
    assert await s.get("A") is None


async def test_a_failed_daily_stats_read_raises_rather_than_reporting_no_calls() -> None:
    """The live-call paths above fail open; the REPORT read does not. An empty
    list here is indistinguishable from "no calls this period", which is what
    `/metrics/callcenter` used to print over a dead store (Task 35 D)."""
    s = build_call_queue_store("sqlite:////nonexistent_dir_xyz/a.db", "UTC")
    with pytest.raises(CallQueueReadError):
        await s.daily_stats(date(2026, 11, 10), date(2026, 11, 10))


async def test_an_empty_but_successful_daily_stats_read_is_still_an_empty_list(
    store: CallQueueStore,
) -> None:
    assert await store.daily_stats(date(2026, 11, 10), date(2026, 11, 10), now=T0) == []


def test_flags_default_off() -> None:
    s = Settings(_env_file=None)
    assert s.phone_queue_enabled is False
    assert s.phone_queue_database_url == ""
    assert s.phone_queue_hold_seconds == 20
    assert s.phone_queue_max_wait_seconds == 180
    assert s.phone_queue_answer_target_seconds == 20


# --- webhook wiring ---------------------------------------------------------


def _settings(**kw) -> Settings:
    return Settings(
        _env_file=None,
        phone_transcript_live_enabled=True,
        phone_handoff_enabled=True,
        phone_queue_enabled=True,
        twilio_auth_token="test_token",
        twilio_account_sid="AC1",
        twilio_webhook_base_url="http://testserver",
        **kw,
    )


def _post_status(client: TestClient, settings: Settings, status: str, sid: str = "CA9",
                 sign: bool = True):
    params = {"CallSid": sid, "CallStatus": status}
    path = "/webhooks/phone/queue/status"
    sig = _sign(settings.twilio_auth_token, f"http://testserver{path}", params)
    return client.post(
        path, data=params, headers={"X-Twilio-Signature": sig if sign else "bad"}
    )


async def test_status_callback_closes_open_visit_as_abandoned(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False)
    res = _post_status(client, settings, "completed")
    assert res.status_code == 200 and "<Response" in res.text
    v = await store.get("CA9")
    assert v is not None and v.outcome == "abandoned"


async def test_status_callback_leaves_answered_visit_alone(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False)
    await store.close("CA9", "answered")
    assert _post_status(client, settings, "completed").status_code == 200
    v = await store.get("CA9")
    assert v is not None and v.outcome == "answered"


async def test_status_callback_ignores_non_terminal_status(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False)
    assert _post_status(client, settings, "in-progress").status_code == 200
    v = await store.get("CA9")
    assert v is not None and v.outcome is None


async def test_status_callback_rejects_bad_signature(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False)
    assert _post_status(client, settings, "completed", sign=False).status_code == 401
    v = await store.get("CA9")
    assert v is not None and v.outcome is None


def test_status_route_absent_when_flag_off(tmp_path) -> None:
    settings = Settings(
        _env_file=None, phone_transcript_live_enabled=True, phone_handoff_enabled=True,
        twilio_auth_token="test_token", twilio_account_sid="AC1",
    )
    client, _ = _handoff_client(_DialLog(), settings)
    res = client.post("/webhooks/phone/queue/status", data={"CallSid": "CA1"})
    assert res.status_code == 404


async def test_completed_dial_closes_visit_answered(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False)
    params = {"CallSid": "CA9", "DialCallStatus": "completed"}
    sig = _sign(settings.twilio_auth_token, "http://testserver/webhooks/phone/dial-status", params)
    res = client.post(
        "/webhooks/phone/dial-status", data=params, headers={"X-Twilio-Signature": sig}
    )
    assert res.status_code == 200
    v = await store.get("CA9")
    assert v is not None and v.outcome == "answered"


# --- answer time excludes the agent's talk time ------------------------------


def _post_dial_completed(client: TestClient, settings: Settings, **extra: str) -> None:
    params = {"CallSid": "CA9", "DialCallStatus": "completed", **extra}
    sig = _sign(settings.twilio_auth_token, "http://testserver/webhooks/phone/dial-status", params)
    res = client.post(
        "/webhooks/phone/dial-status", data=params, headers={"X-Twilio-Signature": sig}
    )
    assert res.status_code == 200


async def test_completed_dial_answer_time_excludes_talk_time(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=100))
    _post_dial_completed(client, settings, DialCallDuration="85")
    v = await store.get("CA9")
    assert v is not None and v.outcome == "answered"
    assert v.answered_after_seconds == pytest.approx(15, abs=2)


@pytest.mark.parametrize("dur", [None, "", "abc", "-5"])
async def test_missing_dial_duration_falls_back_to_now(store: CallQueueStore, dur) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=100))
    _post_dial_completed(client, settings, **({} if dur is None else {"DialCallDuration": dur}))
    v = await store.get("CA9")
    assert v is not None and v.answered_after_seconds == pytest.approx(100, abs=2)


async def test_answer_time_never_negative(store: CallQueueStore) -> None:
    await store.enter("CA1", urgent=False, now=T0)
    assert await store.close("CA1", "answered", T0 - timedelta(seconds=5)) is True
    v = await store.get("CA1")
    assert v is not None and v.answered_after_seconds == 0
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=10))
    _post_dial_completed(client, settings, DialCallDuration="500")
    v = await store.get("CA9")
    assert v is not None and v.answered_after_seconds == 0


# --- Task 30: call data for the call-centre reports ----------------------------


def _answered_via_dial_status(client: TestClient, settings: Settings, sid: str, **extra: str) -> None:
    params = {"CallSid": sid, "DialCallStatus": "completed", **extra}
    sig = _sign(settings.twilio_auth_token, "http://testserver/webhooks/phone/dial-status", params)
    res = client.post(
        "/webhooks/phone/dial-status", data=params, headers={"X-Twilio-Signature": sig}
    )
    assert res.status_code == 200


async def test_talk_seconds_stored_from_dial_call_duration(store: CallQueueStore) -> None:
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=100))
    _answered_via_dial_status(client, settings, "CA9", DialCallDuration="85")
    v = await store.get("CA9")
    assert v is not None and v.outcome == "answered"
    assert v.talk_seconds == 85
    assert v.answered_at is not None and v.hangup_at is not None
    assert (v.hangup_at - v.answered_at).total_seconds() == pytest.approx(85, abs=1)


async def test_talk_seconds_does_not_reclose(store: CallQueueStore) -> None:
    """Talk time is its own conditional update: a visit already closed
    `abandoned` is not turned into an answered call by a late duration."""
    await store.enter("CA1", urgent=False, now=T0)
    await store.close("CA1", "abandoned", T0 + timedelta(seconds=30))
    assert await store.record_talk("CA1", talk_seconds=60, answered_at=T0, hangup_at=T0) is False
    v = await store.get("CA1")
    assert v is not None and v.outcome == "abandoned" and v.talk_seconds is None


async def test_call_outside_working_hours_flagged(store: CallQueueStore) -> None:
    await store.enter("IN", urgent=False, now=T0, in_working_hours=True)
    await store.enter("OUT", urgent=True, now=T0, in_working_hours=False)
    a, b = await store.get("IN"), await store.get("OUT")
    assert a is not None and a.in_working_hours is True
    assert b is not None and b.in_working_hours is False


async def test_router_flags_out_of_hours_visit(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed(*_a, **_k) -> bool:
        return False

    monkeypatch.setattr(router_module, "within_business_hours", closed)
    client, settings = _handoff_client(_DialLog(), _settings(), call_queue=store)

    async def urgent(self, call_sid, params) -> bool:  # noqa: ANN001
        return True

    monkeypatch.setattr(router_module.ChatRouter, "_conversation_is_urgent", urgent)
    params = {"CallSid": "CA7", "DialCallStatus": "no-answer"}
    sig = _sign(settings.twilio_auth_token, "http://testserver/webhooks/phone/dial-status", params)
    client.post("/webhooks/phone/dial-status", data=params, headers={"X-Twilio-Signature": sig})
    v = await store.get("CA7")
    assert v is not None and v.urgent is True and v.in_working_hours is False


async def test_rsa_number_flags_is_rsa(store: CallQueueStore) -> None:
    from chatbot.features.chat.phone.call_queue import called_is_rsa  # noqa: PLC0415

    assert called_is_rsa("+60312345678, +60387654321", "+60387654321") is True
    assert called_is_rsa("+60312345678", "whatsapp:+60312345678") is True
    assert called_is_rsa("", "+60312345678") is False
    assert called_is_rsa("+60312345678", "") is False
    assert called_is_rsa("+60312345678", "+60399999999") is False
    # Router path: a dial-status for a call to the RSA number stamps the visit.
    settings = _settings(phone_rsa_numbers="+60312345678")
    client, settings = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA5", urgent=False)
    await store.enter("CA6", urgent=False)
    _answered_via_dial_status(client, settings, "CA5", To="+60312345678", DialCallDuration="30")
    _answered_via_dial_status(client, settings, "CA6", To="+60399999999", DialCallDuration="30")
    a, b = await store.get("CA5"), await store.get("CA6")
    assert a is not None and a.is_rsa is True
    assert b is not None and b.is_rsa is False


async def test_misdial_excluded_from_aqt(store: CallQueueStore) -> None:
    await store.enter("A", urgent=False, now=T0, in_working_hours=True)
    await store.enter("M", urgent=False, now=T0, in_working_hours=True)
    await store.close("A", "answered", T0 + timedelta(seconds=10))
    await store.close("M", "answered", T0 + timedelta(seconds=50))
    await store.record_talk("A", talk_seconds=120, answered_at=T0, hangup_at=T0)
    await store.record_talk("M", talk_seconds=4, answered_at=T0, hangup_at=T0)
    assert await store.mark_misdial("M") is True
    [row] = await store.daily_stats(date(2026, 11, 10), date(2026, 11, 10), now=T0)
    assert row["misdial"] == 1
    assert row["wh_avg_queue_seconds"] == 10.0
    assert row["aht_seconds"] == 120.0
    assert row["aht_calls"] == 1  # the misdial is not averaged over
    # Existing keys keep their meaning (misdials were always in them).
    assert row["answered"] == 2 and row["avg_queue_seconds"] == 30.0


async def test_working_hours_and_rsa_kpis(store: CallQueueStore) -> None:
    await store.enter("W1", urgent=False, now=T0, in_working_hours=True)
    await store.enter("W2", urgent=False, now=T0, in_working_hours=True)
    await store.enter("W3", urgent=False, now=T0, in_working_hours=True)
    await store.enter("N1", urgent=True, now=T0, in_working_hours=False)
    await store.enter("R1", urgent=True, now=T0, in_working_hours=True, is_rsa=True)
    await store.close("W1", "answered", T0 + timedelta(seconds=15))
    await store.close("W2", "answered", T0 + timedelta(seconds=40))
    await store.close("W3", "abandoned", T0 + timedelta(seconds=60))
    await store.close("N1", "abandoned", T0 + timedelta(seconds=60))
    await store.close("R1", "answered", T0 + timedelta(seconds=5))
    await store.record_talk("R1", talk_seconds=200, answered_at=T0, hangup_at=T0)
    [row] = await store.daily_stats(date(2026, 11, 10), date(2026, 11, 10), now=T0)
    assert row["wh_offered"] == 4 and row["wh_abandoned"] == 1  # N1 is out of hours
    assert row["wh_answered_within_target"] == 2
    assert row["wh_answered_within_target_pct"] == 50.0
    assert row["abandoned"] == 2  # existing key: all hours
    rsa = row["rsa"]
    assert rsa["offered"] == 1 and rsa["answered"] == 1 and rsa["aht_seconds"] == 200.0
    assert rsa["aht_calls"] == 1 and row["aht_calls"] == 1
    assert rsa["avg_queue_seconds"] == 5.0 and rsa["answered_within_target_pct"] == 100.0


async def test_old_rows_without_the_new_columns_still_aggregate(tmp_path) -> None:
    """A row written before Task 30 (all new columns NULL) is a working-hours
    call with no talk time, never a crash."""
    import sqlite3  # noqa: PLC0415

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE call_queue_visits (call_sid TEXT PRIMARY KEY, entered_at DATETIME NOT NULL,"
        " attempts INTEGER NOT NULL, last_attempt_at DATETIME, urgent BOOLEAN NOT NULL,"
        " outcome TEXT, ended_at DATETIME, answered_after_seconds FLOAT)"
    )
    con.execute(
        "INSERT INTO call_queue_visits VALUES ('OLD','2026-11-10 03:00:00',0,NULL,0,"
        "'answered','2026-11-10 03:00:12',12.0)"
    )
    con.commit()
    con.close()
    s = build_call_queue_store(f"sqlite:///{db}", "UTC")
    await s.init()  # must add the columns to the existing table
    [row] = await s.daily_stats(date(2026, 11, 10), date(2026, 11, 10), now=T0)
    assert row["answered"] == 1 and row["wh_offered"] == 1
    assert row["wh_avg_queue_seconds"] == 12.0 and row["aht_seconds"] == 0.0
    assert row["aht_calls"] == 0 and row["rsa"]["aht_calls"] == 0
    assert row["misdial"] == 0
    # And the write path works on the migrated table.
    assert await s.mark_misdial("OLD") is True


def test_phone_rsa_numbers_defaults_empty() -> None:
    assert Settings(_env_file=None).phone_rsa_numbers == ""


# --- Task 30: the softphone's "Misdial" end-of-call choice ---------------------

_AGENT_LEG = "CA" + "b" * 32
_CALLER_LEG = "CA" + "c" * 32
_AUTH = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "agent@proton.local",
}


def _misdial_client(store: CallQueueStore, *, leg_to: str = "client:agent_17"):
    from unittest.mock import AsyncMock  # noqa: PLC0415

    from fastapi import FastAPI  # noqa: PLC0415

    from chatbot.features.chat.phone.softphone_router import build_softphone_router  # noqa: PLC0415

    from chatbot.platform.config import get_settings  # noqa: PLC0415

    settings = get_settings().model_copy(
        update={"rbac_enabled": True, "phone_agent_softphone_enabled": True}
    )
    validator = AsyncMock()
    validator.resolve_identity.return_value = (17, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = {"voice.answer"}
    control = AsyncMock()
    control.fetch_call.return_value = {
        "to": leg_to,
        "from": "",
        "parent_call_sid": _CALLER_LEG,
        "status": "in-progress",
    }
    app = FastAPI()
    app.include_router(
        build_softphone_router(
            settings,
            AsyncMock(),
            repo=repo,
            validator=validator,
            call_queue=store,
            call_control=control,
        )
    )
    return TestClient(app), control


async def test_misdial_endpoint_marks_the_call(store: CallQueueStore) -> None:
    await store.enter(_CALLER_LEG, urgent=False)
    client, control = _misdial_client(store)
    res = client.post("/voice/agent/call/misdial", json={"call_sid": _AGENT_LEG}, headers=_AUTH)
    assert res.status_code == 200 and res.json() == {"status": "ok", "marked": True}
    v = await store.get(_CALLER_LEG)
    assert v is not None and v.misdial is True and v.outcome is None
    control.end_call.assert_not_called()  # never touches the caller
    control.redirect.assert_not_called()


async def test_misdial_endpoint_refuses_someone_elses_leg(store: CallQueueStore) -> None:
    await store.enter(_CALLER_LEG, urgent=False)
    client, _ = _misdial_client(store, leg_to="client:agent_99")
    res = client.post("/voice/agent/call/misdial", json={"call_sid": _AGENT_LEG}, headers=_AUTH)
    assert res.status_code == 403
    v = await store.get(_CALLER_LEG)
    assert v is not None and v.misdial is False


async def test_misdial_endpoint_needs_a_session(store: CallQueueStore) -> None:
    client, _ = _misdial_client(store)
    res = client.post("/voice/agent/call/misdial", json={"call_sid": _AGENT_LEG})
    assert res.status_code == 401


# --- Task 30 fix: talk time of held and transferred calls ----------------------

_HELD_CALLER = "CAcccccccccccccccccccccccccccccccc"
_AGENT_A = "CAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_AGENT_B = "CA77777777777777777777777777777777"
_EPOCH0 = 1_800_000_000.0


def _ts(offset: float) -> str:
    from email.utils import format_datetime  # noqa: PLC0415

    return format_datetime(datetime.fromtimestamp(_EPOCH0 + offset, UTC), usegmt=True)


def _conf(w, event: str, leg: str, offset: float) -> None:
    res = w.twilio_post(
        f"/webhooks/phone/conference-status?caller_sid={_HELD_CALLER}",
        {"CallSid": leg, "StatusCallbackEvent": event, "Timestamp": _ts(offset)},
    )
    assert res.status_code == 200


async def test_held_call_talk_time_covers_the_agent_conference(store: CallQueueStore) -> None:
    from chatbot.features.chat.phone.test_hold_transfer import _World  # noqa: PLC0415

    w = _World()
    w.controller._call_queue = store
    await store.enter(_HELD_CALLER, urgent=False, now=datetime.fromtimestamp(_EPOCH0 - 50, UTC))
    # The agent talked 30 s before hold: dial-status wrote that at hold time.
    await store.close(_HELD_CALLER, "answered", datetime.fromtimestamp(_EPOCH0 - 20, UTC))
    await store.record_talk(_HELD_CALLER, talk_seconds=30, answered_at=None, hangup_at=None)
    assert w.agent("hold", {"call_sid": _AGENT_A}).status_code == 200
    w.dial_status("completed")
    _conf(w, "participant-join", _AGENT_A, 0)
    _conf(w, "participant-leave", _AGENT_A, 90)  # last agent out ends the call
    v = await store.get(_HELD_CALLER)
    assert v is not None and v.talk_seconds == 30 + 90  # pre-hold kept, conference added
    assert v.hangup_at == datetime.fromtimestamp(_EPOCH0 + 90, UTC)
    # A redelivered leave never counts the leg twice.
    _conf(w, "participant-leave", _AGENT_A, 200)
    v = await store.get(_HELD_CALLER)
    assert v is not None and v.talk_seconds == 120


async def test_transferred_call_talk_time_sums_both_agents(store: CallQueueStore) -> None:
    from chatbot.features.chat.phone.test_hold_transfer import _World  # noqa: PLC0415

    w = _World()
    w.controller._call_queue = store
    await store.enter(_HELD_CALLER, urgent=False, now=datetime.fromtimestamp(_EPOCH0 - 50, UTC))
    await store.close(_HELD_CALLER, "answered", datetime.fromtimestamp(_EPOCH0 - 20, UTC))
    w.agent("transfer", {"call_sid": _AGENT_A, "target_agent_id": 23, "mode": "warm"})
    w.dial_status()
    _conf(w, "participant-join", _AGENT_A, 0)
    w.twilio_post(
        f"/webhooks/phone/transfer/answer?caller_sid={_HELD_CALLER}", {"CallSid": _AGENT_B}
    )
    _conf(w, "participant-join", _AGENT_B, 60)
    _conf(w, "participant-leave", _AGENT_A, 100)  # first agent: 100 s
    mid = await store.get(_HELD_CALLER)
    assert mid is not None and mid.talk_seconds == 100
    _conf(w, "participant-leave", _AGENT_B, 160)  # second agent: 100 s
    v = await store.get(_HELD_CALLER)
    assert v is not None and v.talk_seconds == 200


async def test_caller_hangup_while_held_counts_the_agent_still_in_the_room(
    store: CallQueueStore,
) -> None:
    from chatbot.features.chat.phone.test_hold_transfer import _World  # noqa: PLC0415

    w = _World()
    w.controller._call_queue = store
    w.controller._clock = lambda: _EPOCH0 + 45
    await store.enter(_HELD_CALLER, urgent=False, now=datetime.fromtimestamp(_EPOCH0 - 50, UTC))
    await store.close(_HELD_CALLER, "answered", datetime.fromtimestamp(_EPOCH0 - 20, UTC))
    w.agent("hold", {"call_sid": _AGENT_A})
    w.dial_status("completed")
    _conf(w, "participant-join", _AGENT_A, 0)
    w.twilio_post(
        f"/webhooks/phone/caller-status?caller_sid={_HELD_CALLER}",
        {"CallSid": _HELD_CALLER, "CallStatus": "completed"},
    )
    v = await store.get(_HELD_CALLER)
    assert v is not None and v.talk_seconds == 45


# --- Task 30 fix round 1: nothing slow in front of a live caller's TwiML --------


def _post_dial_completed_with_leg(client: TestClient, settings: Settings) -> Any:
    params = {
        "CallSid": "CA9",
        "DialCallStatus": "completed",
        "DialCallDuration": "85",
        "DialCallSid": "CA" + "d" * 32,
    }
    sig = _sign(settings.twilio_auth_token, "http://testserver/webhooks/phone/dial-status", params)
    return client.post(
        "/webhooks/phone/dial-status", data=params, headers={"X-Twilio-Signature": sig}
    )


async def test_dial_status_returns_twiml_without_waiting_for_the_agent_lookup(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio  # noqa: PLC0415
    import time  # noqa: PLC0415

    events: list[str] = []

    async def slow_lookup(self, dial_call_sid):  # noqa: ANN001, ARG001
        events.append("lookup_started")
        await asyncio.sleep(1.0)
        events.append("lookup_done")
        return 42

    monkeypatch.setattr(router_module.ChatRouter, "_answering_agent_id", slow_lookup)
    settings = _settings(phone_agent_softphone_enabled=True)
    client, settings = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=100))

    # Snapshot the lookup state at the moment the TwiML response is built.
    seen: dict[str, Any] = {}
    real_resp = router_module.ChatRouter._dial_status_response

    async def snapshot(self, *a, **k):  # noqa: ANN001
        out = await real_resp(self, *a, **k)
        seen["events_at_twiml"] = list(events)
        return out

    monkeypatch.setattr(router_module.ChatRouter, "_dial_status_response", snapshot)
    started = time.monotonic()
    res = _post_dial_completed_with_leg(client, settings)
    assert res.status_code == 200 and "<Response" in res.text
    assert seen["events_at_twiml"] == []  # the lookup never ran in front of the TwiML
    # TestClient runs background tasks before returning, so the talk is there.
    assert time.monotonic() - started >= 1.0
    v = await store.get("CA9")
    assert v is not None and v.outcome == "answered"
    assert v.talk_seconds == 85 and v.agent_id == 42
    assert events == ["lookup_started", "lookup_done"]


async def test_dial_status_agent_lookup_is_not_inline(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TwiML path never calls the lookup: it is only dispatched as a
    background task (checked by what `_dial_status_response` queues)."""
    from fastapi import BackgroundTasks  # noqa: PLC0415

    client, settings = _handoff_client(
        _DialLog(), _settings(phone_agent_softphone_enabled=True), call_queue=store
    )
    queued: list[Any] = []
    real_add = BackgroundTasks.add_task

    def spy(self, func, *a, **k):  # noqa: ANN001
        queued.append(getattr(func, "__name__", str(func)))
        return real_add(self, func, *a, **k)

    monkeypatch.setattr(BackgroundTasks, "add_task", spy)
    await store.enter("CA9", urgent=False)

    async def none_lookup(self, dial_call_sid):  # noqa: ANN001, ARG001
        return None

    monkeypatch.setattr(router_module.ChatRouter, "_answering_agent_id", none_lookup)
    assert _post_dial_completed_with_leg(client, settings).status_code == 200
    assert "_record_queue_talk" in queued


async def test_failed_agent_lookup_still_records_talk_time(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_lookup(self, dial_call_sid):  # noqa: ANN001, ARG001
        raise TimeoutError

    monkeypatch.setattr(router_module.ChatRouter, "_answering_agent_id", broken_lookup)
    client, settings = _handoff_client(
        _DialLog(), _settings(phone_agent_softphone_enabled=True), call_queue=store
    )
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=100))
    assert _post_dial_completed_with_leg(client, settings).status_code == 200
    v = await store.get("CA9")
    assert v is not None and v.talk_seconds == 85 and v.agent_id is None


async def test_hung_store_does_not_delay_hold_expired_twiml(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio  # noqa: PLC0415
    import time  # noqa: PLC0415

    import chatbot.features.chat.phone.hold_transfer as ht  # noqa: PLC0415
    from chatbot.features.chat.phone.test_hold_transfer import _World  # noqa: PLC0415

    async def hang(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(store, "add_conference_talk", hang)
    monkeypatch.setattr(store, "note_conference_join", hang)
    monkeypatch.setattr(ht, "_TALK_TIMEOUT_SECONDS", 0.2)
    w = _World()
    w.controller._call_queue = store
    await store.enter(_HELD_CALLER, urgent=False, now=datetime.fromtimestamp(_EPOCH0 - 50, UTC))
    w.agent("hold", {"call_sid": _AGENT_A})
    w.dial_status("completed")
    w.controller._clock = lambda: _EPOCH0 + w.settings.phone_hold_max_seconds + 5
    started = time.monotonic()
    twiml, _released, _job = await w.controller.on_hold_next(_HELD_CALLER)
    assert time.monotonic() - started < 0.15  # the talk write is not in front of it
    assert "<Say" in twiml or "<Hangup" in twiml or "Response" in twiml
    # The write is handed to a background job, itself bounded by the cap.
    talk_job = w.controller.take_talk_job(_HELD_CALLER)
    assert talk_job is not None
    started = time.monotonic()
    await talk_job()
    assert time.monotonic() - started < 1.0
    # A hung join is bounded the same way.
    started = time.monotonic()
    await w.controller.on_conference_join(_HELD_CALLER, _AGENT_A, _ts(0))
    assert time.monotonic() - started < 1.0


def test_conference_twiml_has_no_join_event_when_the_queue_store_is_off() -> None:
    from chatbot.features.chat.phone.test_hold_transfer import _World  # noqa: PLC0415

    from chatbot.features.chat.phone.hold_transfer import CallSession  # noqa: PLC0415

    w = _World()
    s = CallSession(caller_sid=_HELD_CALLER, room="proton-x", owner_agent_id=17)
    twiml = w.controller._room_twiml(s)
    assert 'statusCallbackEvent="leave"' in twiml and "join" not in twiml
    w.controller._call_queue = object()
    assert 'statusCallbackEvent="join leave"' in w.controller._room_twiml(s)


async def test_init_skips_alter_when_the_columns_exist(store: CallQueueStore) -> None:
    """M3: a normal boot (columns present) issues no ALTER at all."""
    statements: list[str] = []
    from sqlalchemy import event  # noqa: PLC0415

    @event.listens_for(store.engine.sync_engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, params, context, executemany):  # noqa: ANN001, ARG001
        statements.append(statement)

    await store.init()
    assert not [s for s in statements if "ALTER TABLE" in s]


async def test_careline_keys_are_working_hours_excluding_rsa_and_misdials(
    store: CallQueueStore,
) -> None:
    """C1 slides 5/6/48: careline = working hours, no RSA, no misdial."""
    await store.enter("C1", urgent=False, now=T0, in_working_hours=True)  # answered 10 s
    await store.enter("C2", urgent=False, now=T0, in_working_hours=True)  # answered 30 s
    await store.enter("C3", urgent=False, now=T0, in_working_hours=True)  # abandoned
    await store.enter("M1", urgent=False, now=T0, in_working_hours=True)  # misdial
    await store.enter("N1", urgent=False, now=T0, in_working_hours=False)  # out of hours
    await store.enter("R1", urgent=True, now=T0, in_working_hours=True, is_rsa=True)
    await store.enter("R2", urgent=True, now=T0, in_working_hours=True, is_rsa=True)
    await store.close("C1", "answered", T0 + timedelta(seconds=10))
    await store.close("C2", "answered", T0 + timedelta(seconds=30))
    await store.close("C3", "abandoned", T0 + timedelta(seconds=40))
    await store.close("M1", "answered", T0 + timedelta(seconds=2))
    await store.close("N1", "answered", T0 + timedelta(seconds=50))
    await store.close("R1", "answered", T0 + timedelta(seconds=99))
    await store.close("R2", "answered", T0 + timedelta(seconds=99))
    await store.record_talk("C1", talk_seconds=100, answered_at=T0, hangup_at=T0)
    await store.record_talk("C2", talk_seconds=200, answered_at=T0, hangup_at=T0)
    await store.record_talk("M1", talk_seconds=3, answered_at=T0, hangup_at=T0)
    await store.record_talk("N1", talk_seconds=900, answered_at=T0, hangup_at=T0)
    await store.record_talk("R1", talk_seconds=500, answered_at=T0, hangup_at=T0)
    await store.record_talk("R2", talk_seconds=700, answered_at=T0, hangup_at=T0)
    assert await store.mark_misdial("M1") is True
    [row] = await store.daily_stats(date(2026, 11, 10), date(2026, 11, 10), now=T0)
    assert row["careline_offered"] == 3
    assert row["careline_answered"] == 2
    assert row["careline_answered_within_target"] == 1
    assert row["careline_abandoned"] == 1
    assert row["careline_avg_queue_seconds"] == 20.0
    assert row["careline_aht_seconds"] == 150.0
    assert row["careline_aht_calls"] == 2
    assert row["rsa"]["within_10min"] == 1  # 500 s yes, 700 s no
    assert row["rsa"]["aht_calls"] == 2
