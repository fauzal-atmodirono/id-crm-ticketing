"""Final whole-branch review fixes for the call queue (RFP remaining builds).

- C1: the visit opens at the FIRST handoff ring (entered_at = ring start), so
  a call answered on its first ring is offered + answered with its real wait.
- M1: the bridge sets the queue status callback only after the redirect
  succeeded.
- I1: the status callback defers its `abandoned` close, so an answered close
  arriving a moment later wins the race.
- I2: an urgent caller with nobody available goes straight to the RSA line.
- I3: the fan-out stage's CRM lookups are bounded; the hold check runs once.
- I6: an after-hours caller sent to voicemail leaves a callback marker.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import update
from starlette.requests import Request

import chatbot.features.chat.phone.bridge as bridge_module
import chatbot.features.chat.router as router_module
from chatbot.features.chat.phone.bridge import PhoneBridge
from chatbot.features.chat.phone.call_queue import (
    CallQueueStore,
    CallQueueVisit,
    build_call_queue_store,
)
from chatbot.features.chat.phone.handoff_target import HandoffTarget
from chatbot.features.chat.phone.ivr_prompts import AFTER_HOURS_EN, QUEUE_BUSY_EN
from chatbot.features.chat.phone.test_handoff import (
    _DialLog,
    _FakeKnowledge,
    _FakeLive,
    _orchestrator,
)
from chatbot.features.chat.phone.test_queue_loop import (
    BASE,
    DIAL_PATH,
    RETRY_PATH,
    STATUS_URL,
    _agent,
    _ago,
    _call_control,
    _settings,
    _sign,
    _softphone_router_kwargs,
)
from chatbot.features.chat.router import ChatRouter

FANOUT_PATH = "/webhooks/phone/dial-status/fanout"
STATUS_PATH = "/webhooks/phone/queue/status"


@pytest.fixture(autouse=True)
def _fake_gemini_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-a-real-credential")


@pytest.fixture
async def store(tmp_path) -> CallQueueStore:
    s = build_call_queue_store(f"sqlite:///{tmp_path}/q.db", "UTC")
    await s.init()
    return s


def _signed_request(path: str, params: dict[str, str]) -> Request:
    """A real Starlette Request carrying a Twilio-signed form post for `path`
    on BASE, so handlers can be called directly with our own BackgroundTasks."""
    body = urlencode(params).encode()
    sig = _sign("test_token", f"{BASE}{path}", params)
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": path,
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
            (b"x-twilio-signature", sig.encode()),
        ],
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


async def _backdate(store: CallQueueStore, call_sid: str, seconds: float) -> None:
    """Move a visit's entered_at into the past (the ring started earlier)."""
    async with store._sessions() as session:
        await session.execute(
            update(CallQueueVisit)
            .where(CallQueueVisit.call_sid == call_sid)
            .values(entered_at=_ago(seconds))
        )
        await session.commit()


def _target_bridge(
    store: CallQueueStore | None, target: HandoffTarget | None, **settings_kw: Any
) -> tuple[PhoneBridge, MagicMock]:
    settings = _settings(**settings_kw)
    cc = _call_control()
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=target)
    resolver.prefetch = AsyncMock(return_value=None)

    async def send_twilio(_msg: dict[str, object]) -> None:
        return None

    bridge = PhoneBridge(
        _FakeLive(),
        _FakeKnowledge(),
        _DialLog(),
        send_twilio,
        settings,
        call_control=cc,
        handoff_resolver=resolver,
        call_queue=store,
    )
    bridge.call_sid = "CA-BRIDGE"
    bridge._announcement_done.set()
    return bridge, cc


def _router(store: CallQueueStore | Any, settings: Any = None, **kw: Any) -> ChatRouter:
    settings = settings or _settings(phone_agent_softphone_enabled=True)
    log = kw.pop("log", None) or _DialLog()
    return ChatRouter(orchestrator=_orchestrator(log, settings), call_queue=store, **kw)


AGENT = HandoffTarget(kind="client", value="agent_17")


# --- C1: the visit opens at the first handoff ring --------------------------


async def test_bridge_first_ring_opens_the_visit(store: CallQueueStore) -> None:
    bridge, cc = _target_bridge(store, AGENT)

    assert await bridge._attempt_transfer() == "transferring"

    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome is None and visit.attempts == 0
    assert (datetime.now(UTC) - visit.entered_at).total_seconds() < 5
    cc.set_status_callback.assert_awaited_once_with("CA-BRIDGE", STATUS_URL)


async def test_bridge_first_ring_flag_off_opens_nothing(store: CallQueueStore) -> None:
    bridge, cc = _target_bridge(store, AGENT, phone_queue_enabled=False)

    assert await bridge._attempt_transfer() == "transferring"

    assert await store.get("CA-BRIDGE") is None
    cc.set_status_callback.assert_not_awaited()


async def test_bridge_urgent_first_ring_opens_an_urgent_visit(store: CallQueueStore) -> None:
    bridge, _cc = _target_bridge(store, AGENT)
    bridge.handoff = {"reason": "car broke down on the highway", "summary": ""}

    assert await bridge._attempt_transfer() == "transferring"

    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.urgent is True


async def test_bridge_first_ring_visit_survives_stream_teardown(store: CallQueueStore) -> None:
    """The redirect ends the media stream, which cancels pump(); the visit
    open runs shielded in its own task and finalize() settles it."""
    bridge, cc = _target_bridge(store, AGENT)
    gate = asyncio.Event()

    async def slow_callback(*_a: Any) -> bool:
        await gate.wait()
        return True

    cc.set_status_callback = AsyncMock(side_effect=slow_callback)
    transfer = asyncio.create_task(bridge._attempt_transfer())
    await asyncio.sleep(0.05)
    transfer.cancel()  # the websocket closed: pump() is cancelled
    with pytest.raises(asyncio.CancelledError):
        await transfer
    gate.set()
    await bridge._settle_queue_visit_task()

    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome is None
    cc.set_status_callback.assert_awaited_once_with("CA-BRIDGE", STATUS_URL)


async def test_answered_on_first_ring_counts_as_answered_within_target(
    store: CallQueueStore,
) -> None:
    bridge, _cc = _target_bridge(store, AGENT)
    assert await bridge._attempt_transfer() == "transferring"
    await _backdate(store, "CA-BRIDGE", 8)  # the agent picked up 8 s into the ring
    router = _router(store)
    params = {"CallSid": "CA-BRIDGE", "DialCallStatus": "completed", "DialCallDuration": "0"}

    res = await router.phone_dial_status_fanout_webhook(
        _signed_request(FANOUT_PATH, params), BackgroundTasks()
    )

    assert b"<Hangup/>" in res.body
    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome == "answered"
    assert visit.answered_after_seconds == pytest.approx(8, abs=2)
    today = datetime.now(UTC).date()
    [row] = await store.daily_stats(today, today)
    assert row["offered"] == 1 and row["answered"] == 1
    assert row["answered_within_target"] == 1


async def test_wait_after_one_lap_is_measured_from_the_first_ring(
    store: CallQueueStore,
) -> None:
    """First ring (immediate fan-out, final action) unanswered -> one hold
    lap -> the retry rings -> answered. The wait runs from the FIRST ring."""
    bridge, _cc = _target_bridge(store, HandoffTarget(kind="clients", value="agent_17"))
    assert await bridge._attempt_transfer() == "transferring"
    await _backdate(store, "CA-BRIDGE", 45)
    first_ring = (await store.get("CA-BRIDGE")).entered_at  # type: ignore[union-attr]
    router = _router(store, _settings(), **_softphone_router_kwargs([_agent(17)], {17}))

    lap = await router.phone_dial_status_webhook(
        _signed_request(DIAL_PATH, {"CallSid": "CA-BRIDGE", "DialCallStatus": "no-answer"}),
        BackgroundTasks(),
    )
    assert QUEUE_BUSY_EN in lap.body.decode()
    ring = await router.phone_queue_retry_webhook(
        _signed_request(RETRY_PATH, {"CallSid": "CA-BRIDGE", "CallStatus": "in-progress"}),
        BackgroundTasks(),
    )
    assert "agent_17" in ring.body.decode()
    params = {"CallSid": "CA-BRIDGE", "DialCallStatus": "completed", "DialCallDuration": "5"}
    await router.phone_dial_status_webhook(_signed_request(DIAL_PATH, params), BackgroundTasks())

    visit = await store.get("CA-BRIDGE")
    assert visit is not None and visit.outcome == "answered"
    assert visit.entered_at == first_ring
    assert visit.answered_after_seconds == pytest.approx(40, abs=2)


async def test_fanout_stage_opens_a_missing_visit_at_ring_start(store: CallQueueStore) -> None:
    """Fallback first-ring path: the bridge's open was lost, the fan-out
    stage rings -> the visit opens (after the response) with its ring start."""
    cc = _call_control()
    router = _router(store, call_control=cc, **_softphone_router_kwargs([_agent(17)], {17}))
    tasks = BackgroundTasks()
    before = datetime.now(UTC)

    res = await router.phone_dial_status_fanout_webhook(
        _signed_request(FANOUT_PATH, {"CallSid": "CA9", "DialCallStatus": "no-answer"}), tasks
    )
    assert "agent_17" in res.body.decode()
    assert await store.get("CA9") is None  # nothing in front of the TwiML
    await tasks()

    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None
    assert before <= visit.entered_at <= datetime.now(UTC)
    cc.set_status_callback.assert_awaited_once_with("CA9", STATUS_URL)


async def test_fanout_stage_reuses_the_first_ring_visit(store: CallQueueStore) -> None:
    await store.enter("CA9", urgent=False, now=_ago(25))
    cc = _call_control()
    router = _router(store, call_control=cc, **_softphone_router_kwargs([_agent(17)], {17}))
    tasks = BackgroundTasks()

    await router.phone_dial_status_fanout_webhook(
        _signed_request(FANOUT_PATH, {"CallSid": "CA9", "DialCallStatus": "no-answer"}), tasks
    )
    await tasks()

    visit = await store.get("CA9")
    assert visit is not None and (datetime.now(UTC) - visit.entered_at).total_seconds() >= 24
    cc.set_status_callback.assert_not_awaited()


async def test_fanout_stage_flag_off_opens_nothing(store: CallQueueStore) -> None:
    settings = _settings(phone_agent_softphone_enabled=True, phone_queue_enabled=False)
    cc = _call_control()
    router = _router(
        store, settings, call_control=cc, **_softphone_router_kwargs([_agent(17)], {17})
    )
    tasks = BackgroundTasks()

    await router.phone_dial_status_fanout_webhook(
        _signed_request(FANOUT_PATH, {"CallSid": "CA9", "DialCallStatus": "no-answer"}), tasks
    )
    await tasks()

    assert await store.get("CA9") is None
    cc.set_status_callback.assert_not_awaited()


# --- M1: the bridge sets the status callback only after the redirect -------


@pytest.mark.parametrize("target", [None, AGENT])
async def test_failed_redirect_sets_no_status_callback(
    store: CallQueueStore, target: HandoffTarget | None
) -> None:
    bridge, cc = _target_bridge(store, target)
    cc.redirect = AsyncMock(return_value=False)

    assert await bridge._attempt_transfer() == "ticket_created"

    cc.set_status_callback.assert_not_awaited()
    assert await store.get("CA-BRIDGE") is None


# --- I1: the abandoned close waits for a late answered close ----------------


async def test_status_callback_answers_at_once_and_defers_the_abandon(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "_QUEUE_ABANDON_DEFER_SECONDS", 2.0)
    router = _router(store)
    await store.enter("CA9", urgent=False, now=_ago(30))
    tasks = BackgroundTasks()

    res = await router.phone_queue_status_webhook(
        _signed_request(STATUS_PATH, {"CallSid": "CA9", "CallStatus": "completed"}), tasks
    )
    assert res.body == b"<Response/>"
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None  # not closed inline

    async def answered_one_second_later() -> None:
        await asyncio.sleep(1.0)
        await router._close_queue_visit("CA9", "answered")

    await asyncio.gather(tasks(), answered_one_second_later())

    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "answered"


async def test_status_callback_closes_abandoned_without_an_answer(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "_QUEUE_ABANDON_DEFER_SECONDS", 0.1)
    router = _router(store)
    await store.enter("CA9", urgent=False, now=_ago(30))
    tasks = BackgroundTasks()

    await router.phone_queue_status_webhook(
        _signed_request(STATUS_PATH, {"CallSid": "CA9", "CallStatus": "completed"}), tasks
    )
    await tasks()

    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "abandoned"


def test_abandon_defer_is_about_five_seconds() -> None:
    assert pytest.approx(5.0) == router_module._QUEUE_ABANDON_DEFER_SECONDS


# --- I2: urgent + nobody available -> the RSA line at once ------------------


async def test_urgent_with_nobody_available_dials_rsa_at_once(store: CallQueueStore) -> None:
    router = _router(store, _settings(phone_ivr_rsa_number="+60300000000"))
    await store.enter("CA9", urgent=True, now=_ago(30))  # well under max wait

    tasks = BackgroundTasks()
    res = await router.phone_queue_retry_webhook(
        _signed_request(RETRY_PATH, {"CallSid": "CA9", "CallStatus": "in-progress"}),
        tasks,
    )

    body = res.body.decode()
    assert "<Number>+60300000000</Number>" in body
    assert f'action="{BASE}{DIAL_PATH}"' in body
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None  # closed after the response
    await tasks()
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome == "timeout"


async def test_non_urgent_with_nobody_available_still_holds(store: CallQueueStore) -> None:
    router = _router(store, _settings(phone_ivr_rsa_number="+60300000000"))
    await store.enter("CA9", urgent=False, now=_ago(30))

    res = await router.phone_queue_retry_webhook(
        _signed_request(RETRY_PATH, {"CallSid": "CA9", "CallStatus": "in-progress"}),
        BackgroundTasks(),
    )

    assert QUEUE_BUSY_EN in res.body.decode() and "<Number>" not in res.body.decode()
    visit = await store.get("CA9")
    assert visit is not None and visit.outcome is None


async def test_urgent_without_rsa_number_still_holds(store: CallQueueStore) -> None:
    router = _router(store, _settings())
    await store.enter("CA9", urgent=True, now=_ago(30))

    res = await router.phone_queue_retry_webhook(
        _signed_request(RETRY_PATH, {"CallSid": "CA9", "CallStatus": "in-progress"}),
        BackgroundTasks(),
    )

    assert QUEUE_BUSY_EN in res.body.decode()


# --- I3: the fan-out stage is bounded ----------------------------------------


async def _hang(*_a: Any, **_k: Any) -> Any:
    await asyncio.sleep(30)


async def test_fanout_stage_lookups_are_bounded(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "_FANOUT_LOOKUP_TIMEOUT_SECONDS", 0.2)
    log = _DialLog()
    log.find_conversation_ticket = _hang  # type: ignore[method-assign]
    registry = AsyncMock()
    registry.registered_ids = _hang
    presence = AsyncMock()
    presence.fetch_agents = _hang
    await store.enter("CA9", urgent=False, now=_ago(25))  # the first-ring visit
    router = _router(store, log=log, softphone_registry=registry, presence_fetcher=presence)
    started = time.monotonic()

    res = await asyncio.wait_for(
        router.phone_dial_status_fanout_webhook(
            _signed_request(FANOUT_PATH, {"CallSid": "CA9", "DialCallStatus": "no-answer"}),
            BackgroundTasks(),
        ),
        timeout=5,
    )

    assert time.monotonic() - started < 2.0
    assert res.status_code == 200
    assert res.body.startswith(b'<?xml version="1.0" encoding="UTF-8"?><Response>')
    assert QUEUE_BUSY_EN in res.body.decode()  # nobody found -> next hold lap


async def test_fanout_nobody_available_checks_hold_once(store: CallQueueStore) -> None:
    hook = MagicMock()
    hook.caller_twiml_after_dial = AsyncMock(return_value=None)
    hook.has_session = AsyncMock(return_value=False)
    router = _router(store, hold_transfer=hook, **_softphone_router_kwargs([], set()))

    await router.phone_dial_status_fanout_webhook(
        _signed_request(FANOUT_PATH, {"CallSid": "CA9", "DialCallStatus": "no-answer"}),
        BackgroundTasks(),
    )

    hook.caller_twiml_after_dial.assert_awaited_once_with("CA9")


# --- I6: after-hours voicemail leaves a callback marker ---------------------


async def test_after_hours_dial_status_marks_unanswered_handoff(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router_module, "within_business_hours", AsyncMock(return_value=False))
    log = _DialLog()
    settings = _settings(phone_after_hours_enabled=True, phone_voicemail_ingest_enabled=True)
    router = _router(store, settings, log=log)
    tasks = BackgroundTasks()

    res = await router.phone_dial_status_webhook(
        _signed_request(DIAL_PATH, {"CallSid": "CA9", "DialCallStatus": "no-answer"}), tasks
    )
    assert AFTER_HOURS_EN in res.body.decode()
    assert log.comments == []  # nothing in front of the TwiML
    await tasks()

    assert ("T-1", "[Handoff unanswered -- after_hours]", "open") in log.comments
    assert ("T-1", "unanswered_handoff") in log.tags


async def test_bridge_after_hours_redirect_marks_unanswered_handoff(
    store: CallQueueStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge_module, "within_business_hours", AsyncMock(return_value=False))
    bridge, _cc = _target_bridge(
        store, None, phone_after_hours_enabled=True, phone_voicemail_ingest_enabled=True
    )
    bridge.handoff = {"reason": "wants a service booking", "summary": ""}
    bridge.ticket_id = "T-7"
    bridge.transcript.append(("USER", "I want to book a service"))

    assert await bridge._attempt_transfer() == "transferring"
    await bridge.finalize()

    log = bridge._log_port
    texts = [c[1] for c in log.comments]
    assert "[Handoff unanswered -- after_hours]" in texts
    assert ("T-7", "unanswered_handoff") in log.tags


async def test_bridge_in_hours_transfer_adds_no_marker(store: CallQueueStore) -> None:
    bridge, _cc = _target_bridge(store, AGENT)
    bridge.handoff = {"reason": "wants a service booking", "summary": ""}
    bridge.ticket_id = "T-7"
    bridge.transcript.append(("USER", "I want to book a service"))

    assert await bridge._attempt_transfer() == "transferring"
    await bridge.finalize()

    log = bridge._log_port
    assert not any("Handoff unanswered" in c[1] for c in log.comments)
    assert ("T-7", "unanswered_handoff") not in log.tags
