"""Task 31 (RFP 4.63, 4.72): the satisfaction survey after a HUMAN-handled call.

Nothing here places a call or reaches Twilio, Chatwoot or Gemini: the dial
outcome is a signed form post built in-test, Chatwoot is an in-memory log
port, Twilio's call lookup is an AsyncMock and Gemini Live is a scripted
fake session.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect
from structlog.testing import capture_logs

import chatbot.features.chat.phone.human_survey as survey_module
import chatbot.features.chat.router as router_module
from chatbot.features.chat.phone.bridge import PhoneBridge
from chatbot.features.chat.phone.call_control import CallControl
from chatbot.features.chat.phone.handoff_csat_tools import SUBMIT_CSAT_TOOL, SUBMIT_NPS_TOOL
from chatbot.features.chat.phone.human_survey import (
    AI_SURVEYED_TAG,
    CSAT_QUESTION,
    HUMAN_SURVEY_MAX_SECONDS,
    NPS_QUESTION,
    HumanSurveySession,
    survey_parameters,
)
from chatbot.features.chat.phone.live_events import AudioOut, LiveEvent, ToolCall, TurnComplete
from chatbot.features.chat.ports import ConversationLogResult
from chatbot.features.chat.router import ChatRouter, build_chat_router
from chatbot.features.metrics.mapping import map_chatwoot_conversation_to_row
from chatbot.platform.config import Settings

_BASE_URL = "https://example.ngrok.app"
_TOKEN = "test_token"
_CALL = "CA" + "1" * 32
_DIAL = "CA" + "2" * 32
_HANGUP = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'


def _settings(**overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "phone_transcript_live_enabled": True,
        "phone_handoff_enabled": True,
        "phone_agent_softphone_enabled": True,
        "phone_human_survey_enabled": True,
        "twilio_auth_token": _TOKEN,
        "twilio_account_sid": "AC1",
        "twilio_webhook_base_url": _BASE_URL,
    }
    kwargs.update(overrides)
    return Settings(_env_file=None, **kwargs)


class _SurveyLog:
    """In-memory ConversationLogPort: the call's conversation is "42", its
    assignee is agent 7 (who did NOT answer the call)."""

    def __init__(self) -> None:
        self.found: str | None = "42"
        self.found_calls: list[str] = []
        self.assignee: str | None = "7"
        self.comments: list[tuple[str, str, str | None]] = []
        self.tags: list[tuple[str, str]] = []
        # Every write, in order (comments and tags interleaved).
        self.writes: list[tuple[str, str]] = []

    async def find_conversation_ticket(
        self, session_id: str, phone: str | None = None
    ) -> str | None:
        self.found_calls.append(session_id)
        return self.found

    async def ensure_conversation_ticket(self, *a: Any, **k: Any) -> str:
        return "42"

    async def append_conversation_comment(
        self, ticket_id: str, text: str, status: str | None = None
    ) -> ConversationLogResult:
        self.comments.append((ticket_id, text, status))
        self.writes.append(("comment", text))
        return ConversationLogResult.OK

    async def add_ticket_tag(self, ticket_id: str, tag: str) -> None:
        self.tags.append((ticket_id, tag))
        self.writes.append(("tag", tag))

    async def has_ticket_tag(self, ticket_id: str, tag: str) -> bool:
        return (ticket_id, tag) in self.tags

    async def get_conversation_assignee(self, ticket_id: str) -> str | None:
        return self.assignee

    async def set_ticket_external_id(self, ticket_id: str, external_id: str) -> None:
        return None

    async def get_inbox_working_hours(self, inbox_id: int) -> dict[str, Any] | None:
        return None


def _orchestrator(log: _SurveyLog, settings: Settings) -> MagicMock:
    orch = MagicMock()
    orch._settings = settings
    orch._conversation_log_port = log
    orch._knowledge_port = MagicMock()
    return orch


def _sign(url: str, params: dict[str, str]) -> str:
    s = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(_TOKEN.encode(), s.encode(), hashlib.sha1).digest()).decode()


def _dial_request(params: dict[str, str], path: str = "/webhooks/phone/dial-status") -> Request:
    """A signed Twilio `<Dial action>` post, so the handler can be called
    directly and its TwiML read as Twilio would."""
    sig = _sign(f"{_BASE_URL}{path}", params)
    body = urlencode(params).encode()
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "server": ("example.ngrok.app", 443),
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


def _completed(**extra: str) -> dict[str, str]:
    """The human answered and then hung up; the caller is still on the line."""
    return {
        "CallSid": _CALL,
        "DialCallStatus": "completed",
        "CallStatus": "in-progress",
        "DialCallSid": _DIAL,
        "DialCallDuration": "95",
        **extra,
    }


async def _dial_status(
    params: dict[str, str], log: _SurveyLog | None = None, **settings_overrides: Any
) -> tuple[str, _SurveyLog]:
    log = log or _SurveyLog()
    router = ChatRouter(orchestrator=_orchestrator(log, _settings(**settings_overrides)))
    res = await router.phone_dial_status_webhook(_dial_request(params), BackgroundTasks())
    assert res.status_code == 200
    return bytes(res.body).decode(), log


def _stream_parameters(twiml: str) -> tuple[str, dict[str, str]]:
    root = ET.fromstring(twiml)  # noqa: S314 -- our own TwiML, built in this process
    stream = root.find("./Connect/Stream")
    assert stream is not None, twiml
    params = {p.attrib["name"]: p.attrib["value"] for p in stream.findall("Parameter")}
    return stream.attrib["url"], params


# --- when the survey runs ---------------------------------------------------------


async def test_human_handled_call_gets_the_survey_when_the_flag_is_on() -> None:
    twiml, log = await _dial_status(_completed())

    url, params = _stream_parameters(twiml)
    assert url == "wss://example.ngrok.app/voice/phone/stream"
    assert "<Hangup/>" not in twiml
    # Survey-only mode, on THIS call's conversation, signed (with the time it
    # was issued) so the unauthenticated websocket can trust it.
    assert params["mode"] == "human_survey"
    assert params["survey_conversation"] == "42" and params["survey_dial"] == _DIAL
    assert abs(int(params["survey_ts"]) - time.time()) < 5
    assert params == survey_parameters(
        _TOKEN, _CALL, "42", _DIAL, issued_at=int(params["survey_ts"])
    )
    assert log.found_calls == ["phone-" + _CALL]
    assert log.comments == [] and log.tags == [], "nothing is recorded before a rating"


async def test_a_fanout_answered_call_gets_the_survey_too() -> None:
    """Stage 1's own `<Dial action>` (/dial-status/fanout) delegates
    `completed` to the same handler, so a call the assigned agent took is
    surveyed the same way."""
    log = _SurveyLog()
    router = ChatRouter(orchestrator=_orchestrator(log, _settings()))
    res = await router.phone_dial_status_fanout_webhook(
        _dial_request(_completed(), path="/webhooks/phone/dial-status/fanout"),
        BackgroundTasks(),
    )

    url, params = _stream_parameters(bytes(res.body).decode())
    assert url == "wss://example.ngrok.app/voice/phone/stream"
    assert params["mode"] == "human_survey" and params["survey_conversation"] == "42"


async def test_flag_off_keeps_todays_end_of_call_twiml() -> None:
    twiml, log = await _dial_status(_completed(), phone_human_survey_enabled=False)

    assert twiml == _HANGUP
    assert log.found_calls == [], "flag off: no lookup in front of the TwiML"


def test_the_flag_defaults_off() -> None:
    assert Settings(_env_file=None).phone_human_survey_enabled is False


@pytest.mark.parametrize("status", ["no-answer", "busy", "failed", "canceled"])
async def test_no_survey_when_the_human_leg_never_connected(status: str) -> None:
    twiml, _log = await _dial_status(_completed(DialCallStatus=status))

    assert "<Stream" not in twiml
    assert "<Hangup/>" in twiml  # today's apology + hang-up


async def test_no_survey_when_the_caller_hung_up_first() -> None:
    twiml, log = await _dial_status(_completed(CallStatus="completed"))

    assert twiml == _HANGUP
    assert log.found_calls == []


async def test_no_survey_when_the_ai_already_surveyed_this_call() -> None:
    log = _SurveyLog()
    log.tags.append(("42", AI_SURVEYED_TAG))

    twiml, _log = await _dial_status(_completed(), log=log)

    assert twiml == _HANGUP


async def test_no_survey_when_the_call_has_no_conversation() -> None:
    log = _SurveyLog()
    log.found = None

    twiml, _log = await _dial_status(_completed(), log=log)

    assert twiml == _HANGUP


async def test_a_slow_conversation_lookup_hangs_up_as_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    # The survey's own lookup cap (not the queue's).
    monkeypatch.setattr(router_module, "_HUMAN_SURVEY_LOOKUP_TIMEOUT_SECONDS", 0.05)

    class _SlowLog(_SurveyLog):
        async def find_conversation_ticket(
            self, session_id: str, phone: str | None = None
        ) -> str | None:
            await asyncio.sleep(5)
            return "42"

    started = time.monotonic()
    twiml, _log = await _dial_status(_completed(), log=_SlowLog())

    assert twiml == _HANGUP
    assert time.monotonic() - started < 2


# --- the AI path marks a survey it already ran ------------------------------------


class _BridgeLive:
    def __init__(self, events: list[LiveEvent]) -> None:
        self._events = events

    async def send_audio(self, pcm16k: bytes) -> None:
        return None

    async def send_tool_response(self, call_id: str, name: str, response: dict[str, Any]) -> None:
        return None

    async def events(self) -> AsyncIterator[LiveEvent]:
        for e in self._events:
            yield e


async def _ai_call_that_rated_then_handed_off(settings: Settings) -> _SurveyLog:
    log = _SurveyLog()
    bridge = PhoneBridge(
        _BridgeLive(
            [
                ToolCall(id="c1", name="submit_csat", args={"score": 5}),
                ToolCall(
                    id="h1", name="request_human_handoff", args={"reason": "r", "summary": "s"}
                ),
            ]
        ),
        MagicMock(),
        log,  # type: ignore[arg-type]
        AsyncMock(),
        settings,
        call_control=CallControl(settings, client=MagicMock()),
    )
    await bridge.handle_twilio({"event": "start", "start": {"streamSid": "MZ1", "callSid": _CALL}})
    await bridge.pump()
    await bridge.finalize()
    return log


async def test_the_ai_path_marks_a_call_it_already_surveyed() -> None:
    log = await _ai_call_that_rated_then_handed_off(_settings(phone_agent_softphone_enabled=False))

    assert ("42", AI_SURVEYED_TAG) in log.tags
    # The AI's rating on a handed-off call is still not recorded, as before.
    assert not any(tag.startswith("csat_") for _tid, tag in log.tags)


async def test_the_ai_surveyed_marker_is_written_before_the_closing_writes() -> None:
    """The marker is what keeps the human-leg survey from asking again, and
    the human leg is already ringing while finalize runs: it goes first,
    right after the conversation is known, not after the closing comments."""
    log = await _ai_call_that_rated_then_handed_off(_settings(phone_agent_softphone_enabled=False))

    marker = log.writes.index(("tag", AI_SURVEYED_TAG))
    first_comment = next(i for i, (kind, _v) in enumerate(log.writes) if kind == "comment")
    assert marker < first_comment, log.writes


async def test_flag_off_the_ai_path_writes_no_marker() -> None:
    log = await _ai_call_that_rated_then_handed_off(
        _settings(phone_agent_softphone_enabled=False, phone_human_survey_enabled=False)
    )

    assert log.tags == []


# --- the survey-only session --------------------------------------------------------


class _SurveyLive:
    """Scripted Gemini Live session. `hold=True` keeps the event stream open
    (a real session never ends on its own) so only the session's own limits
    can end it."""

    def __init__(self, events: list[LiveEvent], *, hold: bool = False) -> None:
        self._events = events
        self._hold = hold
        self.tool_responses: list[tuple[str, str, dict[str, Any]]] = []
        self.greetings: list[str] = []

    async def send_audio(self, pcm16k: bytes) -> None:
        return None

    async def send_tool_response(self, call_id: str, name: str, response: dict[str, Any]) -> None:
        self.tool_responses.append((call_id, name, response))

    async def send_greeting(self, text: str) -> None:
        self.greetings.append(text)

    async def events(self) -> AsyncIterator[LiveEvent]:
        for e in self._events:
            yield e
        if self._hold:
            await asyncio.Event().wait()


def _never_receive() -> Any:
    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    return receive


def test_the_hard_cap_is_60_seconds() -> None:
    assert HUMAN_SURVEY_MAX_SECONDS == 60.0


async def test_survey_session_ends_after_60_seconds_with_no_rating_and_records_nothing() -> None:
    live = _SurveyLive([], hold=True)
    sent: list[dict[str, Any]] = []

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    session = HumanSurveySession(
        live, send, nps_mode=False, max_seconds=0.2, closing_lead_seconds=0.1
    )
    await session.handle_twilio({"event": "start", "start": {"streamSid": "MZ1", "callSid": _CALL}})
    started = time.monotonic()
    await asyncio.wait_for(session.run(_never_receive()), timeout=2)

    assert time.monotonic() - started < 1
    assert session.timed_out is True
    assert session.score is None
    # It asked once, then -- still nothing near the cap -- asked to be let go.
    assert len(live.greetings) == 2
    assert "goodbye" in live.greetings[1].lower()


async def test_a_rating_then_the_thank_you_ends_the_session_once_it_has_played() -> None:
    live = _SurveyLive(
        [
            ToolCall(id="s1", name="submit_csat", args={"score": 4}),
            AudioOut(b"\x00\x00" * 240),  # "thank you"
            TurnComplete(),
        ],
        hold=True,
    )
    sent: list[dict[str, Any]] = []
    marks = asyncio.Queue[dict[str, Any]]()

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)
        if msg.get("event") == "mark":
            # Twilio echoes a mark once the audio before it has played.
            await marks.put({"event": "mark", "mark": msg["mark"]})

    session = HumanSurveySession(live, send, nps_mode=False, max_seconds=5)
    await session.handle_twilio({"event": "start", "start": {"streamSid": "MZ1", "callSid": _CALL}})
    await asyncio.wait_for(session.run(marks.get), timeout=2)

    assert session.score == 4
    assert session.timed_out is False
    assert [m["event"] for m in sent] == ["media", "mark"]
    assert live.tool_responses == [("s1", "submit_csat", {"status": "recorded"})]


async def test_session_ends_shortly_after_the_score_when_the_model_stays_silent() -> None:
    """A score, then no thank-you at all: the caller is let go after the
    grace period, not left on the line until the hard cap."""
    live = _SurveyLive([ToolCall(id="s1", name="submit_csat", args={"score": 4})], hold=True)
    session = HumanSurveySession(
        live, AsyncMock(), nps_mode=False, max_seconds=5, thank_you_grace_seconds=0.1
    )
    await session.handle_twilio({"event": "start", "start": {"streamSid": "MZ1", "callSid": _CALL}})
    started = time.monotonic()
    await asyncio.wait_for(session.run(_never_receive()), timeout=2)

    assert time.monotonic() - started < 1
    assert session.score == 4
    assert session.timed_out is False


def test_the_thank_you_grace_is_8_seconds() -> None:
    assert survey_module.THANK_YOU_GRACE_SECONDS == 8.0


async def test_a_failing_model_stream_is_logged_and_a_hang_up_is_not() -> None:
    class _BrokenLive(_SurveyLive):
        async def events(self) -> AsyncIterator[LiveEvent]:
            raise RuntimeError("live socket died")
            yield  # pragma: no cover

    with capture_logs() as logs:
        await HumanSurveySession(_BrokenLive([]), AsyncMock(), nps_mode=False, max_seconds=1).run(
            _never_receive()
        )
    errors = [e for e in logs if e["event"] == "phone_human_survey_task_error"]
    assert len(errors) == 1 and "live socket died" in errors[0]["error"]

    async def hang_up() -> dict[str, Any]:
        raise WebSocketDisconnect(code=1000)

    with capture_logs() as logs:
        await HumanSurveySession(
            _SurveyLive([], hold=True), AsyncMock(), nps_mode=False, max_seconds=1
        ).run(hang_up)
    assert not [e for e in logs if e["event"] == "phone_human_survey_task_error"]


async def test_only_the_survey_tool_is_honoured() -> None:
    live = _SurveyLive(
        [
            ToolCall(id="k1", name="kb_search", args={"query": "x"}),
            ToolCall(id="s1", name="submit_csat", args={"score": 9}),  # out of range
        ]
    )
    session = HumanSurveySession(live, AsyncMock(), nps_mode=False, max_seconds=1)
    await session.run(_never_receive())

    assert session.score is None
    assert live.tool_responses == [
        ("k1", "kb_search", {"error": "unknown tool: kb_search"}),
        ("s1", "submit_csat", {"status": "ignored"}),
    ]


# --- end to end over the stream: wording, tools, attribution -----------------------


def _stream_app(
    log: _SurveyLog, settings: Settings, live: _SurveyLive, captured: dict[str, Any]
) -> tuple[TestClient, AsyncMock]:
    call_control = AsyncMock()
    call_control.fetch_call_to.return_value = "client:agent_29"

    @asynccontextmanager
    async def factory(_settings: Any, instruction: Any, tools: Any) -> AsyncIterator[_SurveyLive]:
        captured["instruction"] = instruction
        captured["tools"] = tools
        yield live

    app = FastAPI()
    app.include_router(
        build_chat_router(
            _orchestrator(log, settings),  # type: ignore[arg-type]
            live_session_factory=factory,
            call_control=call_control,  # type: ignore[arg-type]
        )
    )
    return TestClient(app), call_control


def _run_survey_stream(
    client: TestClient,
    params: dict[str, str],
    *,
    until: Callable[[], bool] | None = None,
    on_close: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Drive one survey stream until the server closes it.

    The score is written AFTER the stream closes (the caller is released
    first), and leaving the TestClient context cancels the server task -- so
    wait for `until` (the writes a test expects) before leaving, or briefly
    when no write is expected. `on_close` is set the moment the close
    arrives, for the ordering test."""
    frames: list[dict[str, Any]] = []
    with client.websocket_connect("/voice/phone/stream") as ws:
        ws.send_json({"event": "connected"})
        ws.send_json(
            {
                "event": "start",
                "start": {"streamSid": "MZ1", "callSid": _CALL, "customParameters": params},
            }
        )
        try:
            while True:
                frames.append(ws.receive_json())
        except WebSocketDisconnect:
            pass  # the session closes the stream itself once it is done
        if on_close is not None:
            on_close.set()
        deadline = time.monotonic() + (3.0 if until is not None else 0.2)
        while time.monotonic() < deadline and not (until is not None and until()):
            time.sleep(0.01)
    return frames


def _agent_tagged(log: _SurveyLog) -> Callable[[], bool]:
    """The attribution tag is the survey's last write."""
    return lambda: any("_agent_" in tag for _tid, tag in log.tags)


def _rated(tool: str, score: int) -> _SurveyLive:
    return _SurveyLive(
        [
            ToolCall(id="s1", name=tool, args={"score": score}),
            AudioOut(b"\x00\x00" * 240),
            TurnComplete(),
        ]
    )


def test_rating_is_attributed_to_the_agent_who_answered_not_the_assignee() -> None:
    log = _SurveyLog()  # assignee 7; agent 29 answered the softphone leg
    captured: dict[str, Any] = {}
    client, call_control = _stream_app(log, _settings(), _rated("submit_csat", 4), captured)

    _run_survey_stream(
        client, survey_parameters(_TOKEN, _CALL, "42", _DIAL), until=_agent_tagged(log)
    )

    call_control.fetch_call_to.assert_awaited_once_with(_DIAL)
    assert ("42", "csat_4") in log.tags
    assert ("42", "csat_agent_29") in log.tags
    assert not any(tag == "csat_agent_7" for _tid, tag in log.tags)
    assert log.comments == [("42", "⭐ Customer satisfaction: 4/5 (via phone)", None)]
    # The same question and the same single tool the AI path uses.
    assert captured["tools"] == [SUBMIT_CSAT_TOOL]
    assert CSAT_QUESTION in captured["instruction"]


def test_a_sampled_call_gets_the_nps_question_attributed_to_the_answering_agent() -> None:
    log = _SurveyLog()
    captured: dict[str, Any] = {}
    client, _cc = _stream_app(
        log, _settings(nps_sample_rate=1.0), _rated("submit_nps", 9), captured
    )

    _run_survey_stream(
        client, survey_parameters(_TOKEN, _CALL, "42", _DIAL), until=_agent_tagged(log)
    )

    assert ("42", "nps_9") in log.tags
    assert ("42", "nps_agent_29") in log.tags
    assert captured["tools"] == [SUBMIT_NPS_TOOL]
    assert NPS_QUESTION in captured["instruction"]


def test_a_pstn_answered_leg_records_the_score_as_unattributed() -> None:
    """A hunt-group / PSTN leg has no agent behind it. The score is recorded
    and stamped unattributed -- never left to fall back to the assignee."""
    log = _SurveyLog()
    captured: dict[str, Any] = {}
    client, call_control = _stream_app(log, _settings(), _rated("submit_csat", 5), captured)
    call_control.fetch_call_to.return_value = "+60388889999"

    _run_survey_stream(
        client, survey_parameters(_TOKEN, _CALL, "42", _DIAL), until=_agent_tagged(log)
    )

    assert log.tags == [("42", "csat_5"), ("42", "csat_agent_unattributed")]


def _mapped_agent(log: _SurveyLog) -> str | None:
    """What the reporting row says, for this conversation (assignee 7)."""
    row = map_chatwoot_conversation_to_row(
        {
            "id": 42,
            "status": "open",
            "labels": [tag for _tid, tag in log.tags],
            "created_at": 1_780_000_000,
            "meta": {"sender": {"identifier": "phone-" + _CALL}, "assignee": {"id": 7}},
        }
    )
    assert row is not None
    return row.agent_id


def test_an_unknown_answerer_is_not_credited_to_the_assignee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_module, "_HUMAN_SURVEY_LOOKUP_TIMEOUT_SECONDS", 0.05)
    log = _SurveyLog()  # assignee 7
    captured: dict[str, Any] = {}
    client, call_control = _stream_app(log, _settings(), _rated("submit_csat", 4), captured)

    async def twilio_never_answers(_sid: str) -> str:
        await asyncio.sleep(5)
        return "client:agent_29"

    call_control.fetch_call_to.side_effect = twilio_never_answers

    _run_survey_stream(
        client, survey_parameters(_TOKEN, _CALL, "42", _DIAL), until=_agent_tagged(log)
    )

    assert ("42", "csat_4") in log.tags
    assert ("42", "csat_agent_unattributed") in log.tags
    assert _mapped_agent(log) is None  # Unassigned in v_csat_by_agent, never agent 7


def test_softphone_off_is_unattributed_too() -> None:
    log = _SurveyLog()
    captured: dict[str, Any] = {}
    client, call_control = _stream_app(
        log,
        _settings(phone_agent_softphone_enabled=False, nps_sample_rate=1.0),
        _rated("submit_nps", 8),
        captured,
    )

    _run_survey_stream(
        client, survey_parameters(_TOKEN, _CALL, "42", _DIAL), until=_agent_tagged(log)
    )

    call_control.fetch_call_to.assert_not_awaited()
    assert log.tags == [("42", "nps_8"), ("42", "nps_agent_unattributed")]
    assert _mapped_agent(log) is None


def test_the_call_is_released_before_the_score_is_written() -> None:
    """After the thank-you, the caller hears the call end at once: the
    stream closes BEFORE the agent lookup and the Chatwoot writes."""
    closed = threading.Event()
    seen: dict[str, bool] = {}

    class _SlowLog(_SurveyLog):
        async def append_conversation_comment(
            self, ticket_id: str, text: str, status: str | None = None
        ) -> ConversationLogResult:
            # A slow Chatwoot: waits (up to 1 s) to see the caller released.
            for _ in range(100):
                if closed.is_set():
                    break
                await asyncio.sleep(0.01)
            seen["released_first"] = closed.is_set()
            return await super().append_conversation_comment(ticket_id, text, status)

    log = _SlowLog()
    captured: dict[str, Any] = {}
    client, _cc = _stream_app(log, _settings(), _rated("submit_csat", 4), captured)

    _run_survey_stream(
        client,
        survey_parameters(_TOKEN, _CALL, "42", _DIAL),
        until=_agent_tagged(log),
        on_close=closed,
    )

    assert seen == {"released_first": True}
    assert ("42", "csat_4") in log.tags  # and the score is still written


def test_a_silent_caller_is_let_go_at_the_cap_and_nothing_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    monkeypatch.setattr(survey_module, "HUMAN_SURVEY_MAX_SECONDS", 0.3)
    monkeypatch.setattr(survey_module, "CLOSING_LEAD_SECONDS", 0.1)
    log = _SurveyLog()
    captured: dict[str, Any] = {}
    live = _SurveyLive([], hold=True)
    client, _cc = _stream_app(log, _settings(), live, captured)

    _run_survey_stream(client, survey_parameters(_TOKEN, _CALL, "42", _DIAL))

    assert live.greetings and "goodbye" in live.greetings[-1].lower()
    assert log.tags == [] and log.comments == []


def test_a_forged_survey_stream_opens_no_session_and_records_nothing() -> None:
    log = _SurveyLog()
    captured: dict[str, Any] = {}
    client, _cc = _stream_app(log, _settings(), _rated("submit_csat", 5), captured)
    forged = {**survey_parameters(_TOKEN, _CALL, "42", _DIAL), "survey_conversation": "99"}

    _run_survey_stream(client, forged)

    assert captured == {}, "Gemini was opened for an unsigned survey"
    assert log.tags == [] and log.comments == []


def test_a_stale_survey_signature_is_refused_before_gemini_opens() -> None:
    """Replay: a captured survey stream (signed 10+ minutes ago) cannot be
    re-opened, and its issue time cannot be edited to look fresh."""
    stale_at = int(time.time()) - 601
    stale = survey_parameters(_TOKEN, _CALL, "42", _DIAL, issued_at=stale_at)
    edited = {**stale, "survey_ts": str(int(time.time()))}
    for params in (stale, edited):
        log = _SurveyLog()
        captured: dict[str, Any] = {}
        client, _cc = _stream_app(log, _settings(), _rated("submit_csat", 5), captured)

        _run_survey_stream(client, params)

        assert captured == {}, "Gemini was opened for a stale survey"
        assert log.tags == [] and log.comments == []


def test_the_signature_age_limit_is_10_minutes() -> None:
    assert survey_module.SURVEY_SIGNATURE_MAX_AGE_SECONDS == 600


def test_the_cap_covers_opening_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 60 s cap is everything the caller hears: a slow Gemini connect
    counts against it."""
    monkeypatch.setattr(survey_module, "HUMAN_SURVEY_MAX_SECONDS", 0.3)
    log = _SurveyLog()
    call_control = AsyncMock()
    call_control.fetch_call_to.return_value = "client:agent_29"

    @asynccontextmanager
    async def slow_factory(*_a: Any) -> AsyncIterator[_SurveyLive]:
        await asyncio.sleep(5)
        yield _rated("submit_csat", 5)

    app = FastAPI()
    app.include_router(
        build_chat_router(
            _orchestrator(log, _settings()),  # type: ignore[arg-type]
            live_session_factory=slow_factory,
            call_control=call_control,  # type: ignore[arg-type]
        )
    )
    started = time.monotonic()
    _run_survey_stream(TestClient(app), survey_parameters(_TOKEN, _CALL, "42", _DIAL))

    assert time.monotonic() - started < 2
    assert log.tags == [] and log.comments == []


def test_the_ai_path_asks_the_same_question_words() -> None:
    """Drift guard: the survey reuses the AI path's wording, verbatim."""
    log = _SurveyLog()
    for rate, question in ((0.0, CSAT_QUESTION), (1.0, NPS_QUESTION)):
        captured: dict[str, Any] = {}
        client, _cc = _stream_app(log, _settings(nps_sample_rate=rate), _SurveyLive([]), captured)
        with client.websocket_connect("/voice/phone/stream") as ws:
            ws.send_json({"event": "start", "start": {"streamSid": "MZ1", "callSid": _CALL}})
        assert f"'{question}'" in captured["instruction"]
        assert "kb_search" in str(captured["tools"])  # the full AI path, not the survey
