"""Satisfaction survey after a HUMAN-handled phone call (Task 31, RFP 4.63, 4.72).

Until now only AI-handled calls were surveyed: the AI asks CSAT (or, for a
sampled call, NPS) once the caller is done, and `PhoneBridge.finalize()`
records it -- never on a call it handed off ("Do NOT ask for a rating if you
handed off to a human").

How the human leg is wired (read from the code, not assumed): a handoff
redirects the live call into `<Dial action=".../webhooks/phone/dial-status">`
(`/dial-status/fanout` for the softphone's stage 1) with a `<Client>` (the
agent's CRM softphone) or a `<Number>` (the PSTN hunt group); the call queue
re-dials the same way. When the dialled leg ends, Twilio posts that action
URL and runs the TwiML it answers ON THE SAME, STILL-LIVE CALL. The
`completed` branch answered `<Hangup/>`.

So the least invasive way back to the caller is that one answer. With
PHONE_HUMAN_SURVEY_ENABLED on, `completed` can answer `<Connect><Stream>` to
the AI's own Media Streams endpoint instead, carrying signed parameters that
put `/voice/phone/stream` into a survey-only mode (`HumanSurveySession`).
Nothing else about the dial, the queue, ACW or the AI path changes.

It runs only when ALL hold, and otherwise the call hangs up exactly as today:
- the flag is on;
- a human actually answered (`DialCallStatus=completed` -- no-answer, busy,
  failed and canceled keep their apology; a caller who left the queue never
  reaches this callback with `completed`);
- the caller is still connected (`CallStatus=in-progress`; Twilio sends
  `completed` there when the caller hung up first);
- the call's conversation is found and the AI did not already survey this
  call (`AI_SURVEYED_TAG`, stamped by the bridge with the flag on).
The lookups sit in front of a live caller's TwiML, so they are bounded and
any failure hangs up as today.

`HumanSurveySession` is deliberately NOT a `PhoneBridge`. The bridge creates
and live-streams the conversation, starts the recording, prefetches the
handoff target and, at finalize, writes the closing comment and flips the
status -- every one of which would be wrong a second time on a call that has
them already. This session only asks the one existing question (same
wording, same `submit_csat`/`submit_nps` tool), forwards audio both ways,
ends once its thank-you has PLAYED (a Twilio mark echo), and is hard-capped
at `HUMAN_SURVEY_MAX_SECONDS`. Shortly before the cap a still-silent caller
is thanked and let go. Nothing is written while it runs; silence or no
rating records nothing.

Attribution: to the agent who ANSWERED -- the winning `<Dial>` leg
(`DialCallSid`) mapped to its `client:agent_<id>` identity, the same lookup
ACW uses (`ChatRouter._answering_agent_id`) -- never the assignee at the
time. The score is written on the call's own conversation with channel
"phone" by the existing helpers: NPS with `nps_agent_<id>`, CSAT with its
sibling `csat_agent_<id>` (`csat.record_csat_agent_attribution`), which the
metrics mapping prefers over the live assignee, so `v_csat_by_agent` picks it
up unchanged. A PSTN leg has no agent behind it: the score is still recorded,
with no agent tag (the views then use the assignee, as for any other case).

Trust: the Media Streams websocket is unauthenticated, so the parameters
carry an HMAC (Twilio auth token) over CallSid, conversation and DialCallSid
-- the same scheme as the caller parameters (`caller_context.sign_caller`).
An unsigned or mis-signed survey stream is closed without opening Gemini.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.chat.csat import record_csat_agent_attribution, record_csat_on_ticket
from chatbot.features.chat.nps import record_nps_agent_attribution, record_nps_on_ticket
from chatbot.features.chat.phone.audio_codec import mulaw8k_to_pcm16k, pcm24k_to_mulaw8k
from chatbot.features.chat.phone.caller_context import build_language_instruction
from chatbot.features.chat.phone.handoff_csat_tools import parse_csat_score, parse_nps_score
from chatbot.features.chat.phone.live_events import (
    AudioOut,
    Interrupted,
    ToolCall,
    TurnComplete,
)
from chatbot.features.chat.phone.twiml import connect_stream_twiml

if TYPE_CHECKING:
    from chatbot.features.chat.phone.gemini_live import LiveSession
    from chatbot.features.chat.ports import ConversationLogPort

_log = structlog.get_logger(__name__)

# `<Stream>` parameters (delivered as `start.customParameters`).
SURVEY_MODE_PARAM = "mode"
SURVEY_MODE = "human_survey"
SURVEY_CONVERSATION_PARAM = "survey_conversation"
SURVEY_DIAL_PARAM = "survey_dial"
SURVEY_SIG_PARAM = "survey_sig"

# Stamped by the AI bridge (flag on) when the AI collected a rating on a call
# it then handed off: that caller was already asked.
AI_SURVEYED_TAG = "phone_ai_surveyed"

# The ruling's hard cap on the survey-only session.
HUMAN_SURVEY_MAX_SECONDS = 60.0
# How long before the cap a caller who has given no rating is thanked and let
# go, so the hard stop is not the first thing they hear.
CLOSING_LEAD_SECONDS = 10.0

# The AI path's own question wording (router.py's rating instruction is built
# from these), so both surveys ask the identical question.
CSAT_QUESTION = "How would you rate your experience from 1 to 5?"
NPS_QUESTION = "On a scale of 0 to 10, how likely are you to recommend us to a friend or colleague?"

_DONE_MARK = "human_survey_done"

_ASK_PROMPT = (
    "(The caller's call with our agent has just ended and they are listening. Ask the "
    "rating question now, exactly as instructed, in one short turn. Do not mention this "
    "note.)"
)
_CLOSING_PROMPT = (
    "(No rating was given and the time for this question is nearly up. Thank the caller "
    "briefly for their time and say goodbye now, in the language of the call. Do not ask "
    "anything and do not call any tool. Do not mention this note.)"
)


# --- parameters -------------------------------------------------------------------


def sign_survey(secret: str, call_sid: str, conversation_id: str, dial_call_sid: str) -> str:
    msg = f"survey|{call_sid}|{conversation_id}|{dial_call_sid}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def verify_survey(
    secret: str, call_sid: str, conversation_id: str, dial_call_sid: str, signature: str
) -> bool:
    if not secret or not signature or not call_sid or not conversation_id:
        return False
    expected = sign_survey(secret, call_sid, conversation_id, dial_call_sid)
    return hmac.compare_digest(expected, signature)


def survey_parameters(
    secret: str, call_sid: str, conversation_id: str, dial_call_sid: str
) -> dict[str, str]:
    return {
        SURVEY_MODE_PARAM: SURVEY_MODE,
        SURVEY_CONVERSATION_PARAM: conversation_id,
        SURVEY_DIAL_PARAM: dial_call_sid,
        SURVEY_SIG_PARAM: sign_survey(secret, call_sid, conversation_id, dial_call_sid),
    }


def human_survey_twiml(
    wss_url: str, secret: str, call_sid: str, conversation_id: str, dial_call_sid: str
) -> str:
    """The `<Dial action>` answer that reconnects the caller to the survey.
    Once the stream closes there is no further verb, so the call ends."""
    return connect_stream_twiml(
        wss_url, None, survey_parameters(secret, call_sid, conversation_id, dial_call_sid)
    )


def is_survey_start(custom: object) -> bool:
    return isinstance(custom, dict) and custom.get(SURVEY_MODE_PARAM) == SURVEY_MODE


# --- prompt ---------------------------------------------------------------------------


def survey_instruction(nps_mode: bool, start_language: str | None) -> str:
    question, tool = (NPS_QUESTION, "submit_nps") if nps_mode else (CSAT_QUESTION, "submit_csat")
    return (
        "You are Proton's phone assistant. The caller has just finished speaking with one "
        "of our human agents and is still on the line. Your ONLY task now is one short "
        "satisfaction question about that call: do not answer other questions, do not offer "
        "further help, and never promise a callback or a transfer. "
        + build_language_instruction(start_language)
        + "Ask — in the caller's language, never switching to English for it — "
        f"'{question}' then STOP and wait for their answer. Only after they say a number, "
        f"call {tool} with it and then give a brief thank-you and goodbye. If they decline "
        "or do not give a number, ask at most once more; then thank them and say goodbye "
        f"without calling {tool}. Never guess or invent a number. No markdown — this is "
        "spoken aloud."
    )


# --- recording ------------------------------------------------------------------------


async def record_human_survey(
    port: ConversationLogPort,
    ticket_id: str,
    score: int,
    *,
    nps_mode: bool,
    agent_id: int | None,
) -> None:
    """Write the rating with the existing helpers (channel "phone"), then the
    answering agent's attribution tag when one is known. Best-effort: each
    helper logs and swallows its own failure."""
    if nps_mode:
        await record_nps_on_ticket(port, ticket_id, score, "phone")
        if agent_id is not None:
            await record_nps_agent_attribution(port, ticket_id, str(agent_id))
    else:
        await record_csat_on_ticket(port, ticket_id, score, "phone")
        if agent_id is not None:
            await record_csat_agent_attribution(port, ticket_id, str(agent_id))


# --- the session ------------------------------------------------------------------------


class HumanSurveySession:
    """One survey-only Media Stream: ask, listen, take the one score, thank,
    end. See the module docstring for why this is not a `PhoneBridge`.

    `score` is the validated rating or None; `timed_out` says the hard cap
    ended it. The caller (router) records the score after `run()` returns, so
    nothing is written for a session that never got one."""

    def __init__(
        self,
        live: LiveSession,
        send_twilio: Callable[[dict[str, object]], Awaitable[None]],
        *,
        nps_mode: bool,
        max_seconds: float | None = None,
        closing_lead_seconds: float | None = None,
    ) -> None:
        self._live = live
        self._send = send_twilio
        self.nps_mode = nps_mode
        self._tool = "submit_nps" if nps_mode else "submit_csat"
        # Read at construction, not bound as defaults, so a test can shrink them.
        self._max_seconds = HUMAN_SURVEY_MAX_SECONDS if max_seconds is None else max_seconds
        self._closing_lead = (
            CLOSING_LEAD_SECONDS if closing_lead_seconds is None else closing_lead_seconds
        )
        self.score: int | None = None
        self.timed_out = False
        self.stream_sid: str | None = None
        self.call_sid: str | None = None
        # Closing = a score is in, or the goodbye was asked for. The thank-you
        # / goodbye turn that follows ends the session once it has played.
        self._closing = False
        self._audio_since_closing = False
        self._mark_sent = False
        self._done = asyncio.Event()

    async def handle_twilio(self, msg: dict[str, Any]) -> None:
        event = msg.get("event")
        if event == "start":
            start = msg.get("start")
            if isinstance(start, dict):
                sid = start.get("streamSid")
                self.stream_sid = str(sid) if sid else None
                csid = start.get("callSid")
                self.call_sid = str(csid) if csid else None
        elif event == "media":
            media = msg.get("media")
            payload = media.get("payload") if isinstance(media, dict) else None
            if payload:
                await self._live.send_audio(mulaw8k_to_pcm16k(base64.b64decode(str(payload))))
        elif event == "mark":
            mark = msg.get("mark")
            if isinstance(mark, dict) and mark.get("name") == _DONE_MARK:
                self._done.set()

    async def pump(self) -> None:
        async for event in self._live.events():
            if isinstance(event, AudioOut):
                await self._forward(event)
            elif isinstance(event, Interrupted):
                if self.stream_sid:
                    await self._send({"event": "clear", "streamSid": self.stream_sid})
            elif isinstance(event, TurnComplete):
                await self._finish_after_closing_turn()
            elif isinstance(event, ToolCall):
                await self._on_tool(event)

    async def run(self, receive: Callable[[], Awaitable[dict[str, Any]]]) -> None:
        """Ask, then run until the thank-you has played, the caller hangs up
        (`receive` raises), the model session ends, or the hard cap."""
        await self._prompt(_ASK_PROMPT)

        async def from_twilio() -> None:
            while True:
                await self.handle_twilio(await receive())

        tasks = {
            asyncio.create_task(from_twilio()),
            asyncio.create_task(self.pump()),
            asyncio.create_task(self._done.wait()),
        }
        closing = asyncio.create_task(self._closing_when_silent())
        try:
            done, _pending = await asyncio.wait(
                tasks, timeout=self._max_seconds, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                self.timed_out = True
                _log.info("phone_human_survey_capped", call_sid=self.call_sid)
        finally:
            for t in (*tasks, closing):
                t.cancel()
            # Retrieves every task's outcome, a caller hang-up included.
            await asyncio.gather(*tasks, closing, return_exceptions=True)

    async def _prompt(self, text: str) -> None:
        send = getattr(self._live, "send_greeting", None)
        if send is None:
            return
        try:
            await send(text)
        except Exception as e:
            _log.warning("phone_human_survey_prompt_failed", call_sid=self.call_sid, error=str(e))

    async def _closing_when_silent(self) -> None:
        await asyncio.sleep(max(0.0, self._max_seconds - self._closing_lead))
        if self._closing:
            return
        self._enter_closing()
        await self._prompt(_CLOSING_PROMPT)

    def _enter_closing(self) -> None:
        if not self._closing:
            self._closing = True
            self._audio_since_closing = False

    async def _forward(self, event: AudioOut) -> None:
        if not self.stream_sid:
            return
        if self._closing:
            self._audio_since_closing = True
        await self._send(
            {
                "event": "media",
                "streamSid": self.stream_sid,
                "media": {"payload": base64.b64encode(pcm24k_to_mulaw8k(event.pcm)).decode()},
            }
        )

    async def _finish_after_closing_turn(self) -> None:
        """After the closing turn's audio, ask Twilio to echo a mark once it has
        played -- the echo ends the session (the call then hangs up)."""
        if not (self._closing and self._audio_since_closing) or self._mark_sent:
            return
        if not self.stream_sid:
            return
        self._mark_sent = True
        await self._send(
            {"event": "mark", "streamSid": self.stream_sid, "mark": {"name": _DONE_MARK}}
        )

    async def _on_tool(self, event: ToolCall) -> None:
        if event.name != self._tool:
            _log.warning("phone_human_survey_unknown_tool", name=event.name, call_id=event.id)
            await self._live.send_tool_response(
                event.id, event.name, {"error": f"unknown tool: {event.name}"}
            )
            return
        parse = parse_nps_score if self.nps_mode else parse_csat_score
        score = parse(event.args)
        if score is not None:
            self.score = score
            self._enter_closing()
        await self._live.send_tool_response(
            event.id, event.name, {"status": "recorded" if score is not None else "ignored"}
        )
