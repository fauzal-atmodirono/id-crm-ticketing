"""Task 4 (RFP 3.1.4, B-IVR-03): after-hours message and voicemail-to-case on
the AI phone path, i.e. with the DTMF menu OFF.

The after-hours check sits at the call queue's entry decision (the unanswered
dial-status branch and the bridge's "no target" branch): a non-urgent caller
outside business hours hears the bilingual after-hours message and leaves a
voicemail instead of entering the queue. The voicemail `<Record action>` route
is registered on its own (voicemail-only) when the menu is off.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

import chatbot.features.chat.phone.bridge as bridge_module
import chatbot.features.chat.router as router_module
from chatbot.features.chat.phone import ivr_router
from chatbot.features.chat.phone.after_hours import ai_path_after_hours_twiml
from chatbot.features.chat.phone.bridge import PhoneBridge
from chatbot.features.chat.phone.call_queue import CallQueueStore, build_call_queue_store
from chatbot.features.chat.phone.caller_context import SOURCE_CALLER_ID, CallerContext
from chatbot.features.chat.phone.handoff_target import queue_hold_twiml
from chatbot.features.chat.phone.ivr_prompts import (
    AFTER_HOURS_EN,
    AFTER_HOURS_MS,
    QUEUE_BUSY_EN,
)
from chatbot.features.chat.phone.test_handoff import _client as _handoff_client
from chatbot.features.chat.phone.test_handoff import _DialLog, _FakeKnowledge, _FakeLive, _FakeLog
from chatbot.features.chat.phone.test_queue_final_review import (
    AGENT,
    _router,
    _signed_request,
    _target_bridge,
)
from chatbot.features.chat.phone.twiml import (
    GOOGLE_VOICE_EN_US,
    GOOGLE_VOICE_MS_MY,
    fallback_twiml,
)
from chatbot.features.chat.phone.voicemail_ingest import reset_processed_voicemails
from chatbot.features.chat.router import (
    _UNANSWERED_HANDOFF_APOLOGY_EN,
    _UNANSWERED_HANDOFF_APOLOGY_MS,
)
from chatbot.platform.config import Settings

BASE = "http://testserver"
DIAL_PATH = "/webhooks/phone/dial-status"
RETRY_PATH = "/webhooks/phone/queue/retry"
VOICEMAIL_PATH = "/voice/phone/ivr/voicemail"
AFTER_HOURS_ACTION = f"{BASE}{VOICEMAIL_PATH}?lang=en&cat=unselected&reason=after_hours"
APOLOGY = fallback_twiml(
    [
        (_UNANSWERED_HANDOFF_APOLOGY_EN, "en-US", GOOGLE_VOICE_EN_US),
        (_UNANSWERED_HANDOFF_APOLOGY_MS, "ms-MY", GOOGLE_VOICE_MS_MY),
    ]
)


def _sign(token: str, url: str, params: dict[str, str]) -> str:
    s = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), s.encode(), hashlib.sha1).digest()).decode()


@pytest.fixture(autouse=True)
def _fake_gemini_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-a-real-credential")


@pytest.fixture
async def store(tmp_path) -> CallQueueStore:
    s = build_call_queue_store(f"sqlite:///{tmp_path}/q.db", "UTC")
    await s.init()
    return s


@pytest.fixture
def after_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both live-call paths read the business hours as closed."""
    monkeypatch.setattr(router_module, "within_business_hours", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge_module, "within_business_hours", AsyncMock(return_value=False))


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "phone_transcript_live_enabled": True,
        "phone_handoff_enabled": True,
        "phone_queue_enabled": True,
        "twilio_auth_token": "test_token",
        "twilio_account_sid": "AC1",
        "twilio_webhook_base_url": BASE,
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def _on(**kw: Any) -> Settings:
    """Task 4 on: after-hours + voicemail ingest, menu OFF."""
    return _settings(phone_after_hours_enabled=True, phone_voicemail_ingest_enabled=True, **kw)


def _call_control() -> MagicMock:
    cc = MagicMock()
    cc.set_status_callback = AsyncMock(return_value=True)
    cc.redirect = AsyncMock(return_value=True)
    cc.fetch_call_to = AsyncMock(return_value=None)
    return cc


def _post(client: TestClient, path: str, params: dict[str, str]) -> Any:
    sig = _sign("test_token", f"{BASE}{path}", params)
    return client.post(path, data=params, headers={"X-Twilio-Signature": sig})


def _dial(client: TestClient, status: str = "no-answer", sid: str = "CA9") -> Any:
    return _post(client, DIAL_PATH, {"CallSid": sid, "DialCallStatus": status})


def _record_action(twiml: str) -> str:
    m = re.search(r'<Record action="([^"]+)"', twiml)
    assert m is not None, twiml
    return unescape(m.group(1))


def _bridge(
    store: CallQueueStore | None,
    settings: Settings,
    caller_context: CallerContext | None = None,
) -> tuple[PhoneBridge, MagicMock]:
    cc = _call_control()
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=None)
    resolver.prefetch = AsyncMock(return_value=None)

    async def send_twilio(_msg: dict[str, object]) -> None:
        return None

    bridge = PhoneBridge(
        _FakeLive(),
        _FakeKnowledge(),
        _FakeLog(),
        send_twilio,
        settings,
        call_control=cc,
        handoff_resolver=resolver,
        call_queue=store,
        caller_context=caller_context,
    )
    bridge.call_sid = "CA-BRIDGE"
    bridge._announcement_done.set()
    return bridge, cc


# --- ai_path_after_hours_twiml ---------------------------------------------


@pytest.mark.usefixtures("after_hours")
async def test_after_hours_non_urgent_gets_message_then_voicemail(store: CallQueueStore) -> None:
    twiml = ai_path_after_hours_twiml(_on(), BASE, "en", urgent=False)

    assert twiml is not None
    assert AFTER_HOURS_EN in twiml and AFTER_HOURS_MS in twiml
    assert twiml.index(AFTER_HOURS_EN) < twiml.index(AFTER_HOURS_MS)  # caller's language first
    assert twiml.index(AFTER_HOURS_MS) < twiml.index("<Record")
    assert _record_action(twiml) == AFTER_HOURS_ACTION

    # The unanswered dial-status branch answers with exactly that, and never
    # opens a queue visit (the caller was never offered to agents).
    log = _DialLog()
    cc = _call_control()
    client, _ = _handoff_client(log, _on(), call_queue=store, call_control=cc)
    res = _dial(client)
    assert res.status_code == 200
    assert res.text == twiml
    assert await store.get("CA9") is None
    cc.set_status_callback.assert_not_awaited()
    # Final review I6: the callback marker is still left (after the response),
    # so a caller who hangs up without a voicemail is owed a callback.
    assert log.tags == [("T-1", "unanswered_handoff")]
    assert log.comments == [("T-1", "[Handoff unanswered -- after_hours]", "open")]


async def test_after_hours_twiml_language_order_ms() -> None:
    twiml = ai_path_after_hours_twiml(_on(), BASE, "ms", urgent=False)
    assert twiml is not None
    assert twiml.index(AFTER_HOURS_MS) < twiml.index(AFTER_HOURS_EN)
    assert _record_action(twiml) == (
        f"{BASE}{VOICEMAIL_PATH}?lang=ms&cat=unselected&reason=after_hours"
    )


@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"phone_after_hours_enabled": True},
        {"phone_voicemail_ingest_enabled": True},
    ],
)
def test_ai_path_after_hours_none_unless_both_flags(kw: dict[str, Any]) -> None:
    assert ai_path_after_hours_twiml(_settings(**kw), BASE, "en", urgent=False) is None


def test_ai_path_after_hours_none_without_base() -> None:
    assert ai_path_after_hours_twiml(_on(), "", "en", urgent=False) is None


@pytest.mark.usefixtures("after_hours")
async def test_urgent_call_after_hours_skips_voicemail(store: CallQueueStore) -> None:
    settings = _on()
    assert settings.phone_rsa_after_hours_bypass is True  # the default
    assert ai_path_after_hours_twiml(settings, BASE, "en", urgent=True) is None

    log = _DialLog()
    log.get_conversation = AsyncMock(return_value={"id": 1, "priority": "urgent"})  # type: ignore[attr-defined]
    client, _ = _handoff_client(log, settings, call_queue=store, call_control=_call_control())

    res = _dial(client)

    assert QUEUE_BUSY_EN in res.text
    assert AFTER_HOURS_EN not in res.text and "<Record" not in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.urgent is True and visit.outcome is None


@pytest.mark.usefixtures("after_hours")
async def test_urgent_after_hours_without_bypass_gets_voicemail(store: CallQueueStore) -> None:
    """Ruling 2: the bypass flag is the ONLY thing that sends an urgent call
    into the queue at night; with it off, urgent is treated as non-urgent."""
    settings = _on(phone_rsa_after_hours_bypass=False)
    twiml = ai_path_after_hours_twiml(settings, BASE, "en", urgent=True)
    assert twiml is not None and AFTER_HOURS_EN in twiml

    log = _DialLog()
    log.get_conversation = AsyncMock(return_value={"id": 1, "priority": "urgent"})  # type: ignore[attr-defined]
    client, _ = _handoff_client(log, settings, call_queue=store, call_control=_call_control())

    res = _dial(client)

    assert res.text == twiml
    assert await store.get("CA9") is None


async def test_in_hours_still_queues(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "within_business_hours", AsyncMock(return_value=True))
    client, _ = _handoff_client(_DialLog(), _on(), call_queue=store, call_control=_call_control())

    res = _dial(client)

    assert QUEUE_BUSY_EN in res.text and AFTER_HOURS_EN not in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None


@pytest.mark.usefixtures("after_hours")
async def test_after_hours_closes_an_existing_visit_as_voicemail(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 1, re-entry: a visit already exists for the call (here the read
    that would have found it came back empty) -> it is closed as voicemail."""
    await store.enter("CA9", urgent=False)
    monkeypatch.setattr(store, "get", AsyncMock(return_value=None))
    client, _ = _handoff_client(_DialLog(), _on(), call_queue=store, call_control=_call_control())

    res = _dial(client)

    assert AFTER_HOURS_EN in res.text and "<Record" in res.text
    monkeypatch.undo()
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "voicemail"


async def test_hours_lookup_failure_fails_open(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 3: hours unknown -> within hours -> today's queue, logged once
    with the call sid."""
    monkeypatch.setattr(
        router_module, "within_business_hours", AsyncMock(side_effect=RuntimeError("down"))
    )
    client, _ = _handoff_client(_DialLog(), _on(), call_queue=store, call_control=_call_control())

    with capture_logs() as logs:
        res = _dial(client)

    assert QUEUE_BUSY_EN in res.text and AFTER_HOURS_EN not in res.text
    failed = [e for e in logs if e["event"] == "phone_queue_hours_failed"]
    assert len(failed) == 1 and failed[0]["call_sid"] == "CA9"


# --- voicemail-only route registration -------------------------------------


def test_voicemail_route_registered_without_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_processed_voicemails()
    ingest = AsyncMock(return_value=None)
    monkeypatch.setattr(ivr_router, "ingest_voicemail", ingest)
    settings = _settings(phone_voicemail_ingest_enabled=True)
    assert settings.phone_dtmf_menu_enabled is False
    client, _ = _handoff_client(_DialLog(), settings)

    params = {
        "CallSid": "CA9",
        "From": "+60123456789",
        "RecordingSid": "RE1",
        "RecordingUrl": "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1",
        "RecordingDuration": "7",
    }
    sig = _sign("test_token", AFTER_HOURS_ACTION, params)
    res = client.post(
        AFTER_HOURS_ACTION[len(BASE) :], data=params, headers={"X-Twilio-Signature": sig}
    )

    assert res.status_code == 200
    assert "<Hangup/>" in res.text and "<Record" not in res.text
    ingest.assert_awaited_once()
    assert ingest.await_args.kwargs["reason"] == "after_hours"
    for path in ("/voice/phone/ivr/menu", "/voice/phone/ivr/language", "/voice/phone/ivr/ring"):
        assert client.post(path, data={}).status_code == 404
    # The incoming call still goes straight to the AI bridge, no menu.
    assert "<Gather" not in client.post("/voice/phone/incoming").text


def test_voicemail_only_route_rejects_bad_signature() -> None:
    client, _ = _handoff_client(_DialLog(), _settings(phone_voicemail_ingest_enabled=True))
    res = client.post(VOICEMAIL_PATH, data={"CallSid": "CA9"}, headers={"X-Twilio-Signature": "x"})
    assert res.status_code == 401


async def test_queue_max_wait_goes_to_voicemail_without_menu(store: CallQueueStore) -> None:
    """Menu off + ingest on + queue on: the queue's max-wait ending is now
    voicemail (outcome `voicemail`), not the apology."""
    settings = _settings(phone_voicemail_ingest_enabled=True)
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA9", urgent=False, now=datetime.now(UTC) - timedelta(seconds=181))

    res = _post(client, RETRY_PATH, {"CallSid": "CA9", "CallStatus": "in-progress"})

    assert "<Record" in res.text and res.text != APOLOGY
    assert "reason=no_answer" in _record_action(res.text)
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "voicemail"


# --- flags off: unchanged ---------------------------------------------------


@pytest.mark.usefixtures("after_hours")
async def test_flags_off_unchanged(store: CallQueueStore) -> None:
    # Incoming: the Task 4 flags never change what /voice/phone/incoming says.
    plain, _ = _handoff_client(_DialLog(), _settings(), call_queue=store)
    flagged, _ = _handoff_client(_DialLog(), _on(), call_queue=store)
    incoming = plain.post("/voice/phone/incoming").text
    assert incoming == flagged.post("/voice/phone/incoming").text
    assert "<Record" not in incoming and AFTER_HOURS_EN not in incoming

    # Handoff, out of hours, both flags off: Task 3's apology, byte-identical.
    log = _DialLog()
    cc = _call_control()
    client, _ = _handoff_client(log, _settings(), call_queue=store, call_control=cc)
    assert _dial(client).text == APOLOGY
    assert await store.get("CA9") is None
    assert ("T-1", "unanswered_handoff") in log.tags

    # One flag alone is still off.
    only_hours, _ = _handoff_client(
        _DialLog(), _settings(phone_after_hours_enabled=True), call_queue=store
    )
    assert _dial(only_hours, sid="CA10").text == APOLOGY

    # Bridge "no target", out of hours: "ticket_created", no redirect.
    bridge, bcc = _bridge(store, _settings())
    assert await bridge._attempt_transfer() == "ticket_created"
    bcc.redirect.assert_not_awaited()


# --- the bridge's "no target" branch ----------------------------------------


@pytest.mark.usefixtures("after_hours")
async def test_bridge_after_hours_redirects_to_message_and_voicemail(store: CallQueueStore) -> None:
    settings = _on()
    bridge, cc = _bridge(store, settings)

    status = await bridge._attempt_transfer()

    assert status == "transferring"
    expected = ai_path_after_hours_twiml(settings, BASE, "en", urgent=False)
    cc.redirect.assert_awaited_once_with("CA-BRIDGE", expected)
    cc.set_status_callback.assert_not_awaited()
    assert await store.get("CA-BRIDGE") is None


@pytest.mark.usefixtures("after_hours")
async def test_bridge_after_hours_uses_callers_language(store: CallQueueStore) -> None:
    settings = _on()
    ctx = CallerContext(phone="+60123456789", source=SOURCE_CALLER_ID, language="ms-MY")
    bridge, cc = _bridge(store, settings, caller_context=ctx)

    assert await bridge._attempt_transfer() == "transferring"

    twiml = cc.redirect.await_args.args[1]
    assert twiml.index(AFTER_HOURS_MS) < twiml.index(AFTER_HOURS_EN)
    assert "lang=ms" in _record_action(twiml)


@pytest.mark.usefixtures("after_hours")
async def test_bridge_after_hours_closes_an_existing_visit(store: CallQueueStore) -> None:
    await store.enter("CA-BRIDGE", urgent=False)
    bridge, _cc = _bridge(store, _on())

    assert await bridge._attempt_transfer() == "transferring"

    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome == "voicemail"


@pytest.mark.usefixtures("after_hours")
async def test_bridge_urgent_after_hours_with_bypass_skips_voicemail(store: CallQueueStore) -> None:
    """Urgent + bypass (§8.1.6 RSA 24/7): no after-hours message; the caller
    enters the queue as an URGENT visit, exactly like the router's dial-status
    branch -- status callback set, redirected to the queue hold TwiML."""
    settings = _on()
    bridge, cc = _bridge(store, settings)
    bridge.handoff = {"reason": "car broke down on the highway", "summary": ""}

    assert await bridge._attempt_transfer() == "transferring"

    cc.redirect.assert_awaited_once_with(
        "CA-BRIDGE", queue_hold_twiml(settings, f"{BASE}{RETRY_PATH}")
    )
    cc.set_status_callback.assert_awaited_once_with(
        "CA-BRIDGE", f"{BASE}/webhooks/phone/queue/status"
    )
    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.urgent is True and visit.outcome is None


@pytest.mark.usefixtures("after_hours")
async def test_bridge_urgent_after_hours_max_wait_dials_rsa_line(store: CallQueueStore) -> None:
    """...and that urgent visit's max-wait ending dials the RSA line, outcome
    `timeout` (never voicemail, even though voicemail is served)."""
    settings = _on(phone_ivr_rsa_number="+60300000000", phone_queue_max_wait_seconds=0)
    bridge, _cc = _bridge(store, settings)
    bridge.handoff = {"reason": "car broke down on the highway", "summary": ""}
    assert await bridge._attempt_transfer() == "transferring"
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)

    res = _post(client, RETRY_PATH, {"CallSid": "CA-BRIDGE", "CallStatus": "in-progress"})

    assert "<Number>+60300000000</Number>" in res.text
    assert f'action="{BASE}{DIAL_PATH}"' in res.text
    assert "<Record" not in res.text and AFTER_HOURS_EN not in res.text
    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.urgent is True and visit.outcome == "timeout"


@pytest.mark.usefixtures("after_hours")
async def test_bridge_urgent_after_hours_flags_off_unchanged(store: CallQueueStore) -> None:
    """Task 4 flags off: an urgent out-of-hours bridge call keeps Task 3's
    answer ("ticket_created", no visit, no redirect)."""
    bridge, cc = _bridge(store, _settings())
    bridge.handoff = {"reason": "car broke down on the highway", "summary": ""}

    assert await bridge._attempt_transfer() == "ticket_created"
    cc.redirect.assert_not_awaited()
    cc.set_status_callback.assert_not_awaited()
    assert await store.get("CA-BRIDGE") is None


@pytest.mark.usefixtures("after_hours")
async def test_bridge_after_hours_failed_redirect_leaves_visit_open(
    store: CallQueueStore,
) -> None:
    """The existing visit is closed as voicemail only once the redirect
    succeeded."""
    await store.enter("CA-BRIDGE", urgent=False)
    bridge, cc = _bridge(store, _on())
    cc.redirect = AsyncMock(return_value=False)

    assert await bridge._attempt_transfer() == "ticket_created"

    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome is None


@pytest.mark.usefixtures("after_hours")
async def test_bridge_urgent_after_hours_without_bypass_gets_voicemail(
    store: CallQueueStore,
) -> None:
    settings = _on(phone_rsa_after_hours_bypass=False)
    bridge, cc = _bridge(store, settings)
    bridge.handoff = {"reason": "car broke down on the highway", "summary": ""}

    assert await bridge._attempt_transfer() == "transferring"
    twiml = cc.redirect.await_args.args[1]
    assert AFTER_HOURS_EN in twiml and "<Record" in twiml
    assert await store.get("CA-BRIDGE") is None


async def test_bridge_hours_failure_fails_open(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bridge_module, "within_business_hours", AsyncMock(side_effect=RuntimeError("down"))
    )
    settings = _on()
    bridge, cc = _bridge(store, settings)

    assert await bridge._attempt_transfer() == "transferring"
    cc.redirect.assert_awaited_once_with(
        "CA-BRIDGE", queue_hold_twiml(settings, f"{BASE}{RETRY_PATH}")
    )


# --- re-review of the final fix wave: an out-of-hours FIRST ring -----------
#
# C1 opens the visit when the handoff first rings. AgentClientResolver has no
# hours gate, so an out-of-hours softphone handoff can ring (and open a
# visit). Its unanswered first ring must still take the after-hours decision,
# not the queue loop.


def _first_ring_router(store: CallQueueStore, settings: Settings, log: Any = None) -> Any:
    return _router(store, settings, log=log or _DialLog())


async def _ring_unanswered_after_bridge_dial(
    store: CallQueueStore, settings_kw: dict[str, Any], *, urgent: bool = False, log: Any = None
) -> tuple[str, Any, Any]:
    bridge, _cc = _target_bridge(store, AGENT, **settings_kw)
    bridge.handoff = {
        "reason": "car broke down on the highway" if urgent else "wants a service booking",
        "summary": "",
    }
    assert await bridge._attempt_transfer() == "transferring"
    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.attempts == 0  # the first-ring visit
    log = log or _DialLog()
    router = _first_ring_router(store, _settings(**settings_kw), log)
    tasks = BackgroundTasks()
    res = await router.phone_dial_status_webhook(
        _signed_request(DIAL_PATH, {"CallSid": "CA-BRIDGE", "DialCallStatus": "no-answer"}),
        tasks,
    )
    await tasks()
    return res.body.decode(), await store.get("CA-BRIDGE"), log


@pytest.mark.usefixtures("after_hours")
async def test_out_of_hours_first_ring_unanswered_gets_after_hours_voicemail(
    store: CallQueueStore,
) -> None:
    flags = {"phone_after_hours_enabled": True, "phone_voicemail_ingest_enabled": True}
    body, visit, log = await _ring_unanswered_after_bridge_dial(store, flags)

    assert AFTER_HOURS_EN in body and "<Record" in body
    assert QUEUE_BUSY_EN not in body
    assert visit is not None and visit.outcome == "voicemail"
    assert ("T-1", "[Handoff unanswered -- after_hours]", "open") in log.comments  # I6 kept


@pytest.mark.usefixtures("after_hours")
async def test_out_of_hours_first_ring_flags_off_gets_todays_apology(
    store: CallQueueStore,
) -> None:
    body, visit, log = await _ring_unanswered_after_bridge_dial(store, {})

    assert body == APOLOGY  # exactly the no-visit outcome
    assert visit is not None and visit.outcome == "timeout"
    assert ("T-1", "unanswered_handoff") in log.tags


@pytest.mark.usefixtures("after_hours")
async def test_urgent_out_of_hours_first_ring_with_bypass_keeps_queueing(
    store: CallQueueStore,
) -> None:
    flags = {
        "phone_after_hours_enabled": True,
        "phone_voicemail_ingest_enabled": True,
        "phone_rsa_after_hours_bypass": True,
    }
    body, visit, _log = await _ring_unanswered_after_bridge_dial(store, flags, urgent=True)

    assert QUEUE_BUSY_EN in body and AFTER_HOURS_EN not in body
    assert visit is not None and visit.outcome is None and visit.urgent is True


async def test_in_hours_first_ring_unanswered_keeps_looping(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "within_business_hours", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge_module, "within_business_hours", AsyncMock(return_value=True))
    flags = {"phone_after_hours_enabled": True, "phone_voicemail_ingest_enabled": True}
    body, visit, log = await _ring_unanswered_after_bridge_dial(store, flags)

    assert QUEUE_BUSY_EN in body and AFTER_HOURS_EN not in body
    assert visit is not None and visit.outcome is None
    assert log.comments == []
