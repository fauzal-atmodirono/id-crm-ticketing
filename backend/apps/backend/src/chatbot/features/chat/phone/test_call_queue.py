"""RFP 4.63/4.66 + B-IVR-09: call queue visits, hang-up tracking, KPIs."""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import chatbot.features.chat.router as router_module
from chatbot.features.chat.phone.call_queue import CallQueueStore, build_call_queue_store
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
    assert rows == [
        {"day": "2026-11-10", "offered": 3, "answered": 2, "answered_within_target": 1,
         "abandoned": 0, "voicemail": 1, "avg_queue_seconds": 27.5,
         "max_queue_seconds": 40.0}
    ]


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
    assert await s.daily_stats(date(2026, 11, 10), date(2026, 11, 10)) == []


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
