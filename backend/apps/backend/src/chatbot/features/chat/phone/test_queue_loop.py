"""B-IVR-08 / FIX-60: hold the caller with the busy prompt and keep ringing.

Covers the caller half of the call queue: the unanswered dial-status branch
enters the queue instead of apologising, `/webhooks/phone/queue/retry` re-rings
the available agents (or ends the loop after the max wait), and the bridge's
"no target" branch redirects into the queue. Flag off stays byte-identical.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

import chatbot.features.chat.phone.bridge as bridge_module
import chatbot.features.chat.router as router_module
from chatbot.features.chat.phone.bridge import PhoneBridge
from chatbot.features.chat.phone.call_queue import CallQueueStore, build_call_queue_store
from chatbot.features.chat.phone.handoff_target import (
    HandoffTargetResolver,
    queue_hold_twiml,
    within_business_hours,
)
from chatbot.features.chat.phone.hold_transfer import HoldTransferController
from chatbot.features.chat.phone.ivr_prompts import QUEUE_BUSY_EN, QUEUE_BUSY_MS
from chatbot.features.chat.phone.test_handoff import _client as _handoff_client
from chatbot.features.chat.phone.test_handoff import (
    _dial_request,
    _DialLog,
    _FakeKnowledge,
    _FakeLive,
    _FakeLog,
    _orchestrator,
)
from chatbot.features.chat.phone.twiml import (
    GOOGLE_VOICE_EN_US,
    GOOGLE_VOICE_MS_MY,
    fallback_twiml,
)
from chatbot.features.chat.router import (
    _UNANSWERED_HANDOFF_APOLOGY_EN,
    _UNANSWERED_HANDOFF_APOLOGY_MS,
    ChatRouter,
)
from chatbot.platform.config import Settings

BASE = "http://testserver"
DIAL_PATH = "/webhooks/phone/dial-status"
RETRY_PATH = "/webhooks/phone/queue/retry"
STATUS_URL = f"{BASE}/webhooks/phone/queue/status"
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


def _retry(client: TestClient, sid: str = "CA9") -> Any:
    return _post(client, RETRY_PATH, {"CallSid": sid, "CallStatus": "in-progress"})


def _agent(agent_id: int, status: str = "online") -> SimpleNamespace:
    return SimpleNamespace(id=agent_id, availability_status=status)


def _ago(seconds: float) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


# --- the busy prompt --------------------------------------------------------


async def test_unanswered_enters_queue_and_plays_busy_prompt(store: CallQueueStore) -> None:
    log = _DialLog()
    cc = _call_control()
    settings = _settings()
    client, _ = _handoff_client(log, settings, call_queue=store, call_control=cc)

    res = _dial(client)

    assert res.status_code == 200
    assert QUEUE_BUSY_EN in res.text and QUEUE_BUSY_MS in res.text
    assert '<Pause length="20"/>' in res.text
    assert settings.phone_hold_media_url not in res.text  # agent-hold music, not the queue's
    assert "<Redirect" in res.text and f"{BASE}{RETRY_PATH}" in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None and visit.urgent is False
    cc.set_status_callback.assert_awaited_once_with("CA9", STATUS_URL)
    # Still waiting: no "unanswered" note/tag yet.
    assert log.comments == [] and log.tags == []


async def test_flag_off_unanswered_is_unchanged(store: CallQueueStore) -> None:
    log = _DialLog()
    cc = _call_control()
    settings = _settings(phone_queue_enabled=False)
    client, _ = _handoff_client(log, settings, call_queue=store, call_control=cc)

    res = _dial(client)

    assert res.text == APOLOGY
    assert await store.get("CA9") is None
    cc.set_status_callback.assert_not_awaited()
    assert ("T-1", "unanswered_handoff") in log.tags


def test_queue_hold_twiml_shape() -> None:
    s = _settings(phone_queue_hold_seconds=20, phone_queue_hold_media_url="https://x/clip.mp3")
    twiml = queue_hold_twiml(s, f"{BASE}{RETRY_PATH}")
    assert twiml.startswith('<?xml version="1.0" encoding="UTF-8"?><Response>')
    en = twiml.index(QUEUE_BUSY_EN)
    ms = twiml.index(QUEUE_BUSY_MS)
    play = twiml.index("<Play")
    redirect = twiml.index('<Redirect method="POST">')
    assert en < ms < play < redirect
    assert f'voice="{GOOGLE_VOICE_EN_US}"' in twiml and f'voice="{GOOGLE_VOICE_MS_MY}"' in twiml
    assert twiml.endswith(f'<Redirect method="POST">{BASE}{RETRY_PATH}</Redirect></Response>')


def test_queue_hold_media_setting_defaults_empty() -> None:
    assert Settings(_env_file=None).phone_queue_hold_media_url == ""


def test_queue_hold_without_clip_pauses_for_hold_seconds() -> None:
    """No queue clip: busy prompt, then <Pause> for the hold length -- never
    the (long) agent-hold music, so agents are re-rung on schedule."""
    s = _settings(phone_queue_hold_seconds=25)
    assert s.phone_hold_media_url  # the agent-hold music IS set by default
    twiml = queue_hold_twiml(s, "https://x/retry")
    assert "<Play" not in twiml
    assert s.phone_hold_media_url not in twiml
    assert twiml.index(QUEUE_BUSY_MS) < twiml.index('<Pause length="25"/>')
    assert twiml.index('<Pause length="25"/>') < twiml.index("<Redirect")


def test_queue_hold_uses_its_own_clip() -> None:
    s = _settings(phone_queue_hold_media_url="https://cdn.example/queue-20s.mp3")
    twiml = queue_hold_twiml(s, "https://x/retry")
    assert '<Play loop="1">https://cdn.example/queue-20s.mp3</Play>' in twiml
    assert s.phone_hold_media_url not in twiml
    assert "<Pause" not in twiml


# --- the retry loop ---------------------------------------------------------


def _softphone_router_kwargs(agents: list[SimpleNamespace], registered: set[int]) -> dict[str, Any]:
    registry = AsyncMock()
    registry.registered_ids.return_value = registered
    presence = AsyncMock()
    presence.fetch_agents.return_value = agents
    return {"softphone_registry": registry, "presence_fetcher": presence}


async def test_retry_rings_available_agents_with_final_action(store: CallQueueStore) -> None:
    kwargs = _softphone_router_kwargs([_agent(17), _agent(18, "busy")], {17, 18})
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store, **kwargs)
    await store.enter("CA9", urgent=False, now=_ago(30))

    res = _retry(client)

    assert res.status_code == 200
    assert "<Client><Identity>agent_17</Identity>" in res.text
    assert "agent_18" not in res.text
    assert f'action="{BASE}{DIAL_PATH}"' in res.text
    assert 'timeout="25"' in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.attempts == 1 and visit.outcome is None


async def test_retry_applies_inbox_membership_rule(store: CallQueueStore) -> None:
    """Task 1 rule: the conversation's ticket id reaches the fan-out lookup, so
    agents outside the conversation's inbox are not rung."""
    kwargs = _softphone_router_kwargs([_agent(17), _agent(18)], {17, 18})
    presence = kwargs["presence_fetcher"]
    presence.fetch_conversation_inbox_id.return_value = 5
    presence.filter_agents_for_inbox.return_value = [_agent(18)]
    settings = _settings(routing_inbox_membership_enabled=True)
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store, **kwargs)
    await store.enter("CA9", urgent=False, now=_ago(30))

    res = _retry(client)

    presence.fetch_conversation_inbox_id.assert_awaited_once_with("T-1")
    assert "agent_18" in res.text and "agent_17" not in res.text


async def test_retry_with_nobody_available_holds_again(store: CallQueueStore) -> None:
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(30))

    res = _retry(client)

    assert QUEUE_BUSY_EN in res.text and f"{BASE}{RETRY_PATH}" in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None


async def test_retry_after_max_wait_goes_to_voicemail(store: CallQueueStore) -> None:
    # The voicemail route is registered on this app (today: by the DTMF menu's
    # IvrRoutes; after Task 4 also without the menu).
    settings = _settings(phone_voicemail_ingest_enabled=True, phone_dtmf_menu_enabled=True)
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(181))

    res = _retry(client)

    assert "<Record" in res.text
    assert "reason=no_answer" in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "voicemail"
    # The <Record action> is a route this app actually serves.
    m = re.search(r'<Record action="([^"]+)"', res.text)
    assert m is not None
    action = unescape(m.group(1))
    assert action.startswith(BASE)
    params = {"CallSid": "CA9"}
    sig = _sign("test_token", action, params)
    posted = client.post(action[len(BASE) :], data=params, headers={"X-Twilio-Signature": sig})
    assert posted.status_code == 200 and "<Hangup/>" in posted.text


async def test_queue_voicemail_ending_requires_registered_route(store: CallQueueStore) -> None:
    """Menu off, ingest on: /voice/phone/ivr/voicemail is not served, so the
    max-wait ending is the apology (outcome `timeout`), never a <Record> whose
    action would 404 on a caller who just left a message."""
    settings = _settings(phone_voicemail_ingest_enabled=True)
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)
    assert client.post("/voice/phone/ivr/voicemail", data={}).status_code == 404
    await store.enter("CA9", urgent=False, now=_ago(181))

    res = _retry(client)

    assert res.text == APOLOGY and "<Record" not in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "timeout"


async def test_max_wait_apology_records_timeout(store: CallQueueStore) -> None:
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(181))

    assert _retry(client).text == APOLOGY
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "timeout"


async def test_unanswered_past_max_wait_with_voicemail_records_voicemail(
    store: CallQueueStore,
) -> None:
    settings = _settings(phone_voicemail_ingest_enabled=True, phone_dtmf_menu_enabled=True)
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(200))

    assert "<Record" in _dial(client).text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "voicemail"


async def test_retry_after_max_wait_without_voicemail_apologises(store: CallQueueStore) -> None:
    log = _DialLog()
    client, _ = _handoff_client(log, _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(181))

    res = _retry(client)

    assert res.text == APOLOGY
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "timeout"
    # The case is visibly owed a callback, exactly like today's apology path.
    assert ("T-1", "unanswered_handoff") in log.tags


async def test_retry_redelivery_does_not_double_count(store: CallQueueStore) -> None:
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(30))

    assert _retry(client).status_code == 200
    assert _retry(client).status_code == 200

    visit = await store.get("CA9")
    assert visit is not None and visit.attempts == 1
    assert visit.last_attempt_at is not None


async def test_urgent_timeout_dials_rsa_line(store: CallQueueStore) -> None:
    settings = _settings(
        phone_ivr_rsa_number="+60300000000",
        phone_voicemail_ingest_enabled=True,
        phone_dtmf_menu_enabled=True,
    )
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA9", urgent=True, now=_ago(181))

    res = _retry(client)

    assert "<Number>+60300000000</Number>" in res.text
    assert f'action="{BASE}{DIAL_PATH}"' in res.text
    assert "<Record" not in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "timeout"


async def test_rsa_line_unanswered_after_timeout_does_not_requeue(store: CallQueueStore) -> None:
    """The RSA dial posts to the final dial-status route; its unanswered
    outcome lands on a CLOSED visit, so the caller gets today's apology, not
    another lap of the queue."""
    settings = _settings(phone_ivr_rsa_number="+60300000000")
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store)
    await store.enter("CA9", urgent=True, now=_ago(181))
    await store.close("CA9", "timeout")

    assert _dial(client).text == APOLOGY


async def test_retry_with_broken_store_ends_the_loop(tmp_path) -> None:
    """A store that cannot persist would make every lap look like the first
    one (elapsed 0) and hold the caller forever; the loop ends instead."""
    broken = build_call_queue_store(f"sqlite:///{tmp_path}/missing/dir/q.db", "UTC")
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=broken)

    res = _retry(client)

    assert res.status_code == 200 and res.text == APOLOGY


def test_retry_route_rejects_bad_signature_and_is_absent_when_flag_off(tmp_path) -> None:
    store = build_call_queue_store(f"sqlite:///{tmp_path}/q.db", "UTC")
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store)
    bad = client.post(RETRY_PATH, data={"CallSid": "CA9"}, headers={"X-Twilio-Signature": "x"})
    assert bad.status_code == 401

    off, _ = _handoff_client(_DialLog(), _settings(phone_queue_enabled=False), call_queue=store)
    assert _retry(off).status_code == 404


# --- controller ruling 2: the loop stays open until a path ends it ----------


@pytest.mark.parametrize("status", ["no-answer", "busy", "failed", "canceled"])
async def test_unanswered_on_open_visit_continues_the_loop(
    store: CallQueueStore, status: str
) -> None:
    log = _DialLog()
    cc = _call_control()
    client, _ = _handoff_client(log, _settings(), call_queue=store, call_control=cc)
    await store.enter("CA9", urgent=False, now=_ago(40))

    res = _dial(client, status)

    assert QUEUE_BUSY_EN in res.text and f"{BASE}{RETRY_PATH}" in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None
    cc.set_status_callback.assert_not_awaited()  # set once, on entry
    assert log.comments == []


async def test_unanswered_on_open_visit_past_max_wait_closes_as_timeout(
    store: CallQueueStore,
) -> None:
    log = _DialLog()
    client, _ = _handoff_client(log, _settings(), call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(200))

    res = _dial(client)

    assert res.text == APOLOGY
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "timeout"


async def test_canceled_dial_does_not_start_a_new_visit(store: CallQueueStore) -> None:
    """`canceled` before any visit means the caller hung up while ringing:
    there is nobody left to queue."""
    cc = _call_control()
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store, call_control=cc)

    res = _dial(client, "canceled")

    assert res.text == APOLOGY
    assert await store.get("CA9") is None
    cc.set_status_callback.assert_not_awaited()


async def test_fanout_nobody_available_enters_the_queue(store: CallQueueStore) -> None:
    kwargs = _softphone_router_kwargs([], set())
    cc = _call_control()
    settings = _settings(phone_agent_softphone_enabled=True)
    client, _ = _handoff_client(_DialLog(), settings, call_queue=store, call_control=cc, **kwargs)

    res = _post(
        client,
        "/webhooks/phone/dial-status/fanout",
        {"CallSid": "CA9", "DialCallStatus": "no-answer"},
    )

    assert res.status_code == 200 and QUEUE_BUSY_EN in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None
    cc.set_status_callback.assert_awaited_once_with("CA9", STATUS_URL)


async def test_urgent_conversation_enters_queue_out_of_hours(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "within_business_hours", AsyncMock(return_value=False))
    log = _DialLog()
    log.get_conversation = AsyncMock(return_value={"id": 1, "priority": "urgent"})  # type: ignore[attr-defined]
    client, _ = _handoff_client(log, _settings(), call_queue=store, call_control=_call_control())

    res = _dial(client)

    assert QUEUE_BUSY_EN in res.text
    visit = await store.get("CA9")
    assert visit is not None and visit.urgent is True


async def test_out_of_hours_does_not_queue(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "within_business_hours", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge_module, "within_business_hours", AsyncMock(return_value=False))
    cc = _call_control()
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store, call_control=cc)

    res = _dial(client)

    assert res.text == APOLOGY
    assert await store.get("CA9") is None
    cc.set_status_callback.assert_not_awaited()

    bridge, bcc = _bridge(store)
    assert await bridge._attempt_transfer() == "ticket_created"
    bcc.redirect.assert_not_awaited()
    assert await store.get("CA-BRIDGE") is None


# --- the queue never replaces the FIX-15 hold/transfer status callback ---


async def test_queue_keeps_hold_transfer_status_callback(store: CallQueueStore) -> None:
    """A caller leg with a live hold/transfer session already has FIX-15's
    caller-status callback; the queue must not swap it for its own."""
    hook = MagicMock()
    hook.caller_twiml_after_dial = AsyncMock(return_value=None)
    hook.has_session = AsyncMock(return_value=True)
    cc = _call_control()
    router = ChatRouter(
        orchestrator=_orchestrator(_DialLog(), _settings()),
        call_queue=store,
        call_control=cc,
        hold_transfer=hook,
    )
    with capture_logs() as logs:
        await router._enter_queue("CA9", urgent=False)

    cc.set_status_callback.assert_not_awaited()
    hook.has_session.assert_awaited_once_with("CA9")
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None  # still queued
    kept = [e for e in logs if e["event"] == "call_queue_status_callback_kept_hold_transfer"]
    assert kept and set(kept[0]) <= {"event", "log_level", "call_sid"}

    # No session -> the queue's own callback is set as usual.
    hook.has_session = AsyncMock(return_value=False)
    await router._enter_queue("CA10", urgent=False)
    cc.set_status_callback.assert_awaited_once_with("CA10", STATUS_URL)


async def test_hold_transfer_controller_has_session() -> None:
    store_ = MagicMock()
    store_.get = AsyncMock(side_effect=lambda sid: object() if sid == "CA1" else None)
    ctl = HoldTransferController(
        _settings(),
        call_control=_call_control(),
        store=store_,
        registry=MagicMock(),
        presence=MagicMock(),
        find_ticket=AsyncMock(return_value=None),
    )
    assert await ctl.has_session("CA1") is True
    assert await ctl.has_session("CA2") is False


async def test_answered_then_held_call_closes_answered(store: CallQueueStore) -> None:
    """FIX-15 Hold redirects the agent leg, which makes Twilio post dial-status
    `completed` while the call is held. The held TwiML is returned, but the
    queue visit must still close as answered (FIX-15 then replaces the
    queue's status callback, so nothing else would ever close it)."""
    hook = MagicMock()
    hook.caller_twiml_after_dial = AsyncMock(return_value="<Response><Play>h</Play></Response>")
    router = ChatRouter(
        orchestrator=_orchestrator(_DialLog(), _settings()), call_queue=store, hold_transfer=hook
    )
    await store.enter("CA9", urgent=False, now=_ago(60))
    params = {"CallSid": "CA9", "DialCallStatus": "completed", "DialCallDuration": "40"}
    request = _dial_request(params, _sign("test_token", f"{BASE}{DIAL_PATH}", params))
    request.scope["scheme"], request.scope["server"] = "http", ("testserver", 80)

    res = await router.phone_dial_status_webhook(request, BackgroundTasks())

    assert res.body == b"<Response><Play>h</Play></Response>"
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "answered"
    assert visit.answered_after_seconds == pytest.approx(20, abs=2)


async def test_held_after_unanswered_dial_leaves_visit_open(store: CallQueueStore) -> None:
    hook = MagicMock()
    hook.caller_twiml_after_dial = AsyncMock(return_value="<Response/>")
    client, _ = _handoff_client(_DialLog(), _settings(), call_queue=store, hold_transfer=hook)
    await store.enter("CA9", urgent=False, now=_ago(30))

    assert _dial(client, "no-answer").text == "<Response/>"
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None


# --- controller ruling 1: answered close is awaited before the response -----


async def test_answered_close_happens_before_response(store: CallQueueStore) -> None:
    settings = _settings()
    router = ChatRouter(orchestrator=_orchestrator(_DialLog(), settings), call_queue=store)
    await store.enter("CA9", urgent=False, now=_ago(60))
    params = {"CallSid": "CA9", "DialCallStatus": "completed", "DialCallDuration": "40"}
    request = _dial_request(params, _sign("test_token", f"{BASE}{DIAL_PATH}", params))
    request.scope["scheme"], request.scope["server"] = "http", ("testserver", 80)
    tasks = BackgroundTasks()

    res = await router.phone_dial_status_webhook(request, tasks)

    assert b"<Hangup/>" in res.body
    # Closed BEFORE the response is handed back -- nothing queued for later.
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "answered"
    assert visit.answered_after_seconds == pytest.approx(20, abs=2)
    assert not any(t.func == router._close_queue_visit for t in tasks.tasks)


async def test_answered_close_is_bounded_and_fails_open() -> None:
    settings = _settings()
    slow = MagicMock()

    async def _hang(*_a: Any, **_k: Any) -> bool:
        await asyncio.sleep(30)
        return True

    slow.close = _hang
    router = ChatRouter(orchestrator=_orchestrator(_DialLog(), settings), call_queue=slow)
    router_module_timeout = router_module._QUEUE_CLOSE_TIMEOUT_SECONDS
    assert router_module_timeout <= 2.0
    params = {"CallSid": "CA9", "DialCallStatus": "completed"}
    request = _dial_request(params, _sign("test_token", f"{BASE}{DIAL_PATH}", params))
    request.scope["scheme"], request.scope["server"] = "http", ("testserver", 80)

    res = await router.phone_dial_status_webhook(request, BackgroundTasks())

    assert b"<Hangup/>" in res.body


# --- the bridge's "no target" branch ----------------------------------------


def _bridge(store: CallQueueStore, **settings_kw: Any) -> tuple[PhoneBridge, MagicMock]:
    settings = _settings(**settings_kw)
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
    )
    bridge.call_sid = "CA-BRIDGE"
    bridge._announcement_done.set()
    return bridge, cc


async def test_bridge_no_target_in_hours_redirects_into_queue(store: CallQueueStore) -> None:
    bridge, cc = _bridge(store)

    status = await bridge._attempt_transfer()

    assert status == "transferring"
    expected = queue_hold_twiml(bridge._settings, f"{BASE}{RETRY_PATH}")
    cc.redirect.assert_awaited_once_with("CA-BRIDGE", expected)
    cc.set_status_callback.assert_awaited_once_with("CA-BRIDGE", STATUS_URL)
    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome is None


async def test_bridge_queue_flag_off_is_unchanged(store: CallQueueStore) -> None:
    bridge, cc = _bridge(store, phone_queue_enabled=False)

    assert await bridge._attempt_transfer() == "ticket_created"
    cc.redirect.assert_not_awaited()
    cc.set_status_callback.assert_not_awaited()
    assert await store.get("CA-BRIDGE") is None


# --- within_business_hours, lifted to a module function ---------------------


async def test_within_business_hours_fails_open() -> None:
    settings = _settings(chatwoot_inbox_id=3)
    log = MagicMock()
    log.get_inbox_working_hours = AsyncMock(side_effect=RuntimeError("down"))
    assert await within_business_hours(settings, log) is True
    resolver = HandoffTargetResolver(settings, log)
    assert await resolver._within_business_hours() is True
