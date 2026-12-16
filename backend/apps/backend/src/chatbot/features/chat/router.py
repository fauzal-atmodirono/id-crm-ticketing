from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import structlog
from fastapi import (
    APIRouter,
    BackgroundTasks,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from chatbot.features.chat.adapters.twilio_channel import TwilioChannelAdapter
from chatbot.features.chat.case_state import CHATWOOT_CASE_STATE_ATTR, CaseState, record_transition
from chatbot.features.chat.handoff_bridge import HandoffBridge, SurveyEvent
from chatbot.features.chat.models import AgentMessageEvent
from chatbot.features.chat.nps import parse_nps, record_nps_agent_attribution, should_survey_nps
from chatbot.features.chat.handoff_note import is_phone_conversation
from chatbot.features.chat.phone.agent_client_resolver import assignee_to_agent_id
from chatbot.features.chat.phone.agent_token import agent_id_from_identity, agent_identity
from chatbot.features.chat.phone.audio_ambience import RoomAmbienceProcessor
from chatbot.features.chat.phone.bridge import PhoneBridge
from chatbot.features.chat.phone.call_end_note import post_call_ended_note
from chatbot.features.chat.phone.caller_context import (
    SOURCE_CALLER_ID,
    SOURCE_WEB_CALL_AS,
    SOURCES,
    CallerContext,
    build_caller_instruction,
    build_language_instruction,
    is_recognised,
    mask,
    normalise_mobile,
    parse_number_list,
    sign_caller,
    usable_caller_id,
    verify_caller,
)
from chatbot.features.chat.phone.call_start_cache import (
    AnnouncementAudio,
    CallerPrefetch,
    PrefetchEntry,
)
from chatbot.features.chat.phone.caller_tools import (
    DENY_CALLER_IDENTITY_TOOL,
    LOOKUP_CALLER_TOOL,
    SAVE_CALLER_DETAILS_TOOL,
)
from chatbot.features.chat.phone.gemini_live import LiveSession, connect_live
from chatbot.features.chat.phone.handoff_csat_tools import (
    REQUEST_HANDOFF_TOOL,
    SUBMIT_CSAT_TOOL,
    SUBMIT_NPS_TOOL,
)
from chatbot.features.chat.phone import human_survey as human_survey_module
from chatbot.features.chat.phone.human_survey import (
    AI_SURVEYED_TAG,
    CSAT_QUESTION,
    NPS_QUESTION,
    SURVEY_CONVERSATION_PARAM,
    SURVEY_DIAL_PARAM,
    SURVEY_SIG_PARAM,
    SURVEY_TS_PARAM,
    HumanSurveySession,
    human_survey_twiml,
    is_survey_start,
    record_human_survey,
    survey_instruction,
    verify_survey,
)
from chatbot.features.chat.phone.call_sync import parse_duration_seconds, sync_call_to_chatwoot
from chatbot.features.chat.phone.recording_transcriber import process_recording
from chatbot.features.chat.phone import ivr
from chatbot.features.chat.phone.handoff_target import (
    HandoffTarget,
    dial_twiml,
    fanout_twiml,
    queue_hold_twiml,
    within_business_hours,
)
from chatbot.features.chat.phone.after_hours import ai_path_after_hours_twiml
from chatbot.features.chat.voice_locale import resolve_voice_locale
from chatbot.features.chat.phone.ivr_router import IvrRoutes, ivr_base_url
from chatbot.features.chat.phone.kb_tool import KB_SEARCH_TOOL
from chatbot.features.chat.phone.rate_limit import RateLimiter
from chatbot.features.chat.phone.token import mint_voice_token
from chatbot.features.chat.phone.twiml import (
    GOOGLE_VOICE_EN_US,
    GOOGLE_VOICE_MS_MY,
    connect_stream_twiml,
    fallback_twiml,
)
from chatbot.features.chat.ports import AuditEntry, AuditLogPort, HumanAgentBridgePort
from chatbot.features.chat.schemas import (
    ChatwootWebhookPayload,
    TtsRequest,
    ZendeskEmailWebhookPayload,
    ZendeskHandbackPayload,
    ZendeskSupportWebhookPayload,
    ZendeskWebhookPayload,
)
from chatbot.features.chat.service import OrchestratorService
from chatbot.features.chat.sla import FIRST_RESPONSE_STATE
from chatbot.features.chat.phone.call_queue import called_is_rsa
from chatbot.features.chat.twilio_signature import verify_twilio_signature

if TYPE_CHECKING:
    from chatbot.features.chat.phone.abandon_store import AbandonRecorder
    from chatbot.features.chat.phone.call_queue import CallQueueStore
    from chatbot.features.chat.phone.caller_context import CallerContextService
    from chatbot.features.chat.phone.call_control import CallControl
    from chatbot.features.chat.phone.hold_transfer import HoldTransferHook
    from chatbot.features.chat.phone.softphone_registry import SoftphoneRegistry
    from chatbot.features.chat.resolved_case_index import ResolvedCaseIndexer
    from chatbot.features.routing.acw import ACWController
    from chatbot.features.routing.presence import PresenceFetcher

_log = structlog.get_logger(__name__)

# R49: session ids only server-side code creates (see _guard_session).
SERVER_OWNED_SESSION_PREFIXES = (
    "whatsapp-",
    "crm-",
    "email-",
    "phone-",
    "zendesk-",
    "chatwoot-conv-",
    "sum-",
    "audit-",
)

# FIX-15: cap on the dial-status hold/transfer session lookup (fail open).
_HOLD_HOOK_TIMEOUT_SECONDS = 3.0
# Call queue (B-IVR-08 / FIX-60): cap on each queue-store read/write that sits
# in front of TwiML for a live caller (fail open; named for the answered-close
# it was first added for), and on the CRM/Twilio lookups the queue decisions
# need. Same style as the hold hook cap above. Every queue-visit WRITE on a
# live-call path (enter, status callback, the voicemail/timeout closes) runs
# after the response as a background task; only the answered close stays
# inline (it must land before the status callback's deferred abandon).
# Worst case with everything hanging:
# - dial-status ~8 s: hold hook 3 + get 2 + hours||priority||hold-session 3
#   (no visit, or a visit still at its first ring);
# - retry ~12 s: get 2 + enter-if-missing 2 + bump 2 + ticket 3 + fan-out 3
#   (the max-wait and the urgent-nobody-available RSA endings add nothing);
# - fan-out stage ~11 s: hold hook||context 3 + identities 3, then the
#   dial-status unanswered branch without its hold hook (get 2 + 3), out of
#   hours included -- all inside Twilio's ~15 s.
_QUEUE_CLOSE_TIMEOUT_SECONDS = 2.0
_QUEUE_LOOKUP_TIMEOUT_SECONDS = 3.0
# Final review I3: cap on each of the fan-out stage's two CRM lookups
# (`_fanout_context`, `_fanout_identities`). Read at call time (a module
# global, not a default argument) so a test can shrink it.
_FANOUT_LOOKUP_TIMEOUT_SECONDS = 3.0
# Final review I1: when the caller hangs up after an agent answered, Twilio
# posts the parent leg's status callback AND the `<Dial action>` (answered)
# at about the same moment. The status callback answers at once and closes
# the visit as abandoned only this long afterwards, and only if nothing
# (the answered close) closed it meanwhile.
_QUEUE_ABANDON_DEFER_SECONDS = 5.0
_QUEUE_RETRY_PATH = "/webhooks/phone/queue/retry"
_QUEUE_STATUS_PATH = "/webhooks/phone/queue/status"
# Task 31: cap on writing the survey's score after the survey stream ended
# (a couple of Chatwoot calls; nothing live is waiting on it any more).
_HUMAN_SURVEY_RECORD_TIMEOUT_SECONDS = 30.0
# Task 31 fix 1: the survey's own lookup cap -- the conversation + marker read
# in front of the `completed` TwiML, and the answering-agent lookup. Same
# value as the queue's, but its own knob.
_HUMAN_SURVEY_LOOKUP_TIMEOUT_SECONDS = 3.0
# A dial ends `canceled` when the caller hung up while it rang: nobody is
# left to put into the queue (an already-open visit just keeps its loop; the
# status callback closes it as abandoned).
_QUEUE_NO_ENTRY_STATUSES = frozenset({"canceled"})


class ChatTurnRequest(BaseModel):
    session_id: str
    text: str
    inbox_id: int | None = None
    audio_base64: str | None = None
    audio_mime_type: str | None = None
    image_base64: str | None = None
    image_mime_type: str | None = None
    video_base64: str | None = None
    video_mime_type: str | None = None
    # Test-console persona number (brief 6). Only honoured by the service
    # with CHAT_TURN_CALLER_CONTEXT_ENABLED + PHONE_WEB_CALL_AS_ENABLED and a
    # number on PHONE_WEB_CALL_AS_NUMBERS; anything else is ignored.
    persona_phone: str | None = None


class CsatRequest(BaseModel):
    session_id: str
    score: int = Field(ge=1, le=5)


class NpsRequest(BaseModel):
    session_id: str
    score: int = Field(ge=0, le=10)


class SlaEscalationPayload(BaseModel):
    ticket_id: str
    session_id: str = ""
    level: str = "escalate"
    pic_whatsapp: str = ""
    remark: str = ""


class ChatTurnResponse(BaseModel):
    reply: str | None
    language: str | None = None
    sentiment: str | None = None
    handoff: dict[str, Any] | None = None
    forwarded_to_agent: bool = False
    products: list[dict[str, Any]] = []


def _handoff_dict(turn_result: Any) -> dict[str, Any] | None:
    if turn_result.handoff is None:
        return None
    return {
        "reason": turn_result.handoff.reason,
        "language": turn_result.handoff.language,
        "summary": turn_result.handoff.summary,
        "urgency": turn_result.handoff.urgency,
        "live_chat_available": turn_result.handoff.live_chat_available,
        "lead_details": turn_result.handoff.lead_details,
        "classification": turn_result.handoff.classification,
    }


# Chatwoot conversation status -> case audit state. Chatwoot's `pending` /
# `snoozed` (an agent is actively working / waiting) map to the explicit WIP
# ("work in progress") case state; `open` -> OPEN; `resolved` -> RESOLVED.
_CHATWOOT_STATUS_TO_STATE: dict[str, CaseState] = {
    "open": CaseState.OPEN,
    "pending": CaseState.WIP,
    "snoozed": CaseState.WIP,
    "resolved": CaseState.SOLVED,
}


def _chatwoot_state(status: str | None) -> CaseState:
    """Map a Chatwoot conversation status to a case audit state (default OPEN)."""
    return _CHATWOOT_STATUS_TO_STATE.get((status or "").lower(), CaseState.OPEN)


def _webhook_secret_valid(expected: str, provided: str | None) -> bool:
    """Constant-time check of a shared-secret webhook header.

    Returns True when no secret is configured (endpoint open) or the provided
    header matches. Each fork MUST use a secret distinct from the sibling tenants
    sharing the Zendesk instance — a shared value defeats tenant isolation.
    """
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


_WHATSAPP_MARKDOWN_CHARS = re.compile(r"[*_~`]+")
# `[label](https://url)` / `![label](https://url)` -> "label (url)". WhatsApp
# renders the raw markdown otherwise and only auto-links bare URLs.
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]+)\]\((https?://[^\s)]+)\)")
# Markdown headings / blockquotes / list bullets at the start of a line.
_MARKDOWN_LINE_PREFIX = re.compile(r"(?m)^[ \t]*(?:#{1,6}|>|[-+])\s+")


def _sanitize_for_whatsapp(text: str) -> str:
    """Make agent/scraped text safe and readable on WhatsApp.

    WhatsApp only auto-links bare URLs and uses single `*`/`_`/`` ` `` as
    bold/italic/monospace toggles. LLM replies and scraped copy bring markdown
    that WhatsApp renders literally or mis-toggles, so we:

    - rewrite `[label](url)` links to "label (url)" (bare, clickable URL);
    - drop heading/blockquote/list markers at line starts;
    - strip stray `*_~`` formatting characters (footnote markers etc.);
    - collapse the run-on whitespace from scraped HTML.
    """
    delinked = _MARKDOWN_LINK.sub(r"\1 (\2)", text)
    deprefixed = _MARKDOWN_LINE_PREFIX.sub("", delinked)
    cleaned = _WHATSAPP_MARKDOWN_CHARS.sub(" ", deprefixed)
    return re.sub(r"\s+", " ", cleaned).strip()


# Convert (rather than strip) Markdown to WhatsApp formatting for the agent reply,
# so answers stay structured/scannable: **x**/__x__ -> *x* (WhatsApp bold),
# `# Heading` -> *Heading*, `- item`/`* item` -> `• item`, links -> "label (url)".
# Line breaks are preserved (only intra-line space runs and 3+ blank lines collapse).
_MD_BOLD = re.compile(r"(\*\*|__)(.+?)\1", re.DOTALL)
_MD_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*$")
_MD_BLOCKQUOTE = re.compile(r"(?m)^[ \t]*>[ \t]?")
_MD_BULLET = re.compile(r"(?m)^[ \t]*[-+*][ \t]+")
_INLINE_WS = re.compile(r"[^\S\n]{2,}")
_MANY_NEWLINES = re.compile(r"\n{3,}")


def _md_to_whatsapp(text: str) -> str:
    """Render the agent's Markdown reply as WhatsApp-native formatting.

    Unlike `_sanitize_for_whatsapp` (which strips structure from noisy scraped
    card copy), this preserves the reply's structure — bold, headings, bullet
    lists, and line breaks — converted to what WhatsApp actually renders.
    """
    t = _MARKDOWN_LINK.sub(r"\1 (\2)", text)
    t = _MD_BOLD.sub(r"*\2*", t)
    t = _MD_HEADING.sub(r"*\1*", t)
    t = _MD_BLOCKQUOTE.sub("", t)
    t = _MD_BULLET.sub("• ", t)
    t = _INLINE_WS.sub(" ", t)
    t = _MANY_NEWLINES.sub("\n\n", t)
    return "\n".join(line.rstrip() for line in t.split("\n")).strip()


_MAX_WHATSAPP_CARDS = 5

_HANDOFF_MESSAGE = "You're being connected to a human agent who will continue helping you here shortly. \U0001f9d1‍\U0001f4bc"
_SURVEY_MESSAGE = (
    "Thanks for chatting with our support team! How would you rate your experience? "
    "Reply with a number 1-5 (1 = poor, 5 = excellent)."
)
_CSAT_NUDGE = "Please reply with a number 1-5."
_CSAT_THANKS = (
    "Thank you for your feedback! \U0001f64f You're back with our automated assistant "
    "whenever you need anything."
)

# P8 task 5: sampled IN PLACE OF the CSAT survey above -- see
# `should_survey_nps`'s docstring for why this REPLACES rather than appends
# to the CSAT survey (never both, for the one conversation).
_NPS_SURVEY_MESSAGE = (
    "Thanks for chatting with our support team! On a scale of 0-10, how likely are you to "
    "recommend us to a friend or colleague? Reply with a number 0-10 (0 = not at all likely, "
    "10 = extremely likely)."
)
_NPS_NUDGE = "Please reply with a number 0-10."
_NPS_THANKS = (
    "Thank you for your feedback! \U0001f64f You're back with our automated assistant "
    "whenever you need anything."
)

_EMAIL_HANDOFF_MESSAGE = (
    "Thanks for reaching out. I'm connecting you with a specialist from our team "
    "who will reply to this email shortly."
)
_EMAIL_SURVEY_MESSAGE = (
    "Thanks for contacting Proton support! How would you rate your experience? "
    "Reply with a number from 1 to 5 (1 = poor, 5 = excellent)."
)
_EMAIL_CSAT_NUDGE = "Please reply with a single number from 1 to 5 to rate your experience."
_EMAIL_CSAT_THANKS = "Thank you for your feedback! Reply any time if you need further help."

# P8 task 5: email equivalents of the NPS constants above.
_EMAIL_NPS_SURVEY_MESSAGE = (
    "Thanks for contacting Proton support! On a scale of 0-10, how likely are you to recommend "
    "us to a friend or colleague? Reply with a number from 0 to 10 (0 = not at all likely, "
    "10 = extremely likely)."
)
_EMAIL_NPS_NUDGE = "Please reply with a single number from 0 to 10 to rate your experience."
_EMAIL_NPS_THANKS = "Thank you for your feedback! Reply any time if you need further help."

_NO_REPLY_RE = re.compile(r"(no-?reply|do-?not-?reply|mailer-daemon|postmaster)", re.IGNORECASE)


def _is_no_reply(email: str | None) -> bool:
    """True for automated/system senders we must never auto-reply to (loop guard)."""
    return bool(email and _NO_REPLY_RE.search(email))


def _call_sid_from_start(msg: dict[str, Any]) -> str | None:
    """Pull `callSid` out of Twilio's "start" frame, mirroring
    `PhoneBridge.handle_twilio`'s own parsing. Used by `phone_stream` to
    decide NPS sampling BEFORE the Gemini Live session (and its fixed tool
    list) is opened -- see the P8 task 5 comment there."""
    start = msg.get("start")
    if isinstance(start, dict):
        csid = start.get("callSid")
        return str(csid) if csid else None
    return None


def _custom_parameters(msg: dict[str, Any]) -> dict[str, Any]:
    """The "start" frame's `customParameters` (the TwiML `<Parameter>`s), or {}."""
    start = msg.get("start")
    custom = start.get("customParameters") if isinstance(start, dict) else None
    return custom if isinstance(custom, dict) else {}


# Twilio Media Streams sends {"event": "connected"} BEFORE "start" (live
# evidence 15 Nov 2026). Reading only the first frame took "connected" for
# the start frame, which lost the CallSid, the /incoming prefetch, the signed
# caller parameters and the notice request: a recognised caller was asked
# for their number and a cached PDPA notice was never played. Skip the
# frames before "start", bounded so a peer that never sends one cannot hold
# the socket in this loop.
_MAX_FRAMES_BEFORE_START = 5


async def _receive_start_frame(websocket: WebSocket) -> dict[str, Any]:
    """The Media Streams "start" frame, skipping "connected" (and any other
    pre-start frame) up to ``_MAX_FRAMES_BEFORE_START``. The last frame read
    is returned when no "start" arrives, so the call proceeds as before
    (unknown caller) instead of failing."""
    msg: dict[str, Any] = {}
    for _ in range(_MAX_FRAMES_BEFORE_START + 1):
        raw = json.loads(await websocket.receive_text())
        msg = raw if isinstance(raw, dict) else {}
        if msg.get("event") == "start" or isinstance(msg.get("start"), dict):
            return msg
    _log.warning("phone_stream_no_start_frame", frames=_MAX_FRAMES_BEFORE_START + 1)
    return msg


def _card_caption(product: Any) -> str:
    """Build the caption for a single WhatsApp image card (bold title + details)."""
    caption = f"*{_sanitize_for_whatsapp(product.title)}*"
    price = _sanitize_for_whatsapp(getattr(product, "price", "") or "")
    if price:
        caption += f" — {price}"
    desc = _sanitize_for_whatsapp(getattr(product, "description", "") or "")
    if desc:
        caption += f"\n{desc}"
    if getattr(product, "url", None):
        caption += f"\n{product.url}"
    return caption


def _whatsapp_reply_text(turn_result: Any) -> str:
    """Flatten a turn's reply + product carousel into WhatsApp-friendly text.

    WhatsApp can't render the product carousel (it's a frontend widget), so the
    model cards are serialized as a numbered list — bold title (WhatsApp `*...*`),
    price, sanitized description, and link. Scraped text is sanitized so stray
    markdown characters don't garble the message. Other channels keep the rich
    carousel via `_products_list`.
    """
    text = _md_to_whatsapp(turn_result.reply or "")
    products = getattr(turn_result, "products", None) or []
    if not products:
        return text

    blocks: list[str] = [text] if text else []
    for i, p in enumerate(products, start=1):
        title = _sanitize_for_whatsapp(p.title)
        header = f"*{i}. {title}*"
        price = _sanitize_for_whatsapp(p.price or "")
        if price:
            header += f" — {price}"
        block = [header]
        desc = _sanitize_for_whatsapp(p.description or "")
        if desc:
            block.append(desc)
        if p.url:
            block.append(p.url)
        blocks.append("\n".join(block))
    return "\n\n".join(blocks)


def _products_list(turn_result: Any) -> list[dict[str, Any]]:
    return [
        {
            "title": p.title,
            "description": p.description,
            "image_url": p.image_url,
            "price": p.price,
            "url": p.url,
        }
        for p in turn_result.products
    ]


_LiveFactory = Callable[..., AbstractAsyncContextManager[LiveSession]]

# Package C Task 6: plain hang-up TwiML for /webhooks/phone/dial-status's
# non-apology outcomes (a successful "completed" transfer, or an edge case
# with nothing sensible to say -- e.g. a missing CallSid). This is the
# action-URL response for a call already mid-<Dial>, so it must always be
# valid TwiML, never an empty body.
# Call queue status callback: a bare empty <Response/> is valid TwiML and
# changes nothing about a call that has already ended.
_QUEUE_STATUS_TWIML = "<Response/>"
_QUEUE_TERMINAL_STATUSES = frozenset({"completed", "canceled", "busy", "failed", "no-answer"})
_DIAL_HANGUP_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'

# Spoken on the live call when a transfer attempt goes unanswered (no-answer
# / busy / failed). Hard-coded rather than operator-configurable like
# phone_recording_announcement: that one exists because PDPA compliance
# specifically requires it to be reviewable/editable text; this is an
# ordinary UX apology with no such requirement, and every other phone-side
# spoken line (the bot's system_instruction below) is already hard-coded the
# same way. Kept as two separate per-language strings (review minor fix)
# rather than one bilingual blob, so fallback_twiml can emit a correctly
# pronounced <Say language=...> for each instead of reading both in
# Twilio's default English voice.
# Guardrails inserted BEFORE the handoff instruction (2026-08-19).
#
# From a real proton call: the model answered a Proton X70 question correctly,
# then escalated on the very next turn with the recorded reason "the user is
# asking a follow-up question". The caller's speech had come through as
# "Nya saya mau nanya pasal ada" -- garbled Malay. Telephone audio is mu-law at
# 8 kHz and callers code-switch between English, Malay and Chinese, so ASR
# degrades badly; the model then read "I did not understand this" as "I cannot
# resolve this issue" and reached for a human. The existing instruction had
# nothing distinguishing the two, which made premature handoff the DEFAULT
# behaviour on any hard-to-hear turn.
#
# Deliberately placed before the handoff text rather than replacing it: the
# existing wording covers what to SAY and in what order (which matters because
# a redirect can cut the line mid-sentence). These add when handing off is
# warranted at all.
# 2026-11-09 fast start: the PDPA notice played over the stream ends with this
# Twilio mark; the bridge starts recording only once Twilio echoes it back.
_NOTICE_MARK = "pdpa_notice"
# Stream <Parameter> telling /voice/phone/stream to play the notice itself.
_NOTICE_PARAM = "notice"
# 0.4 s of mu-law 8 kHz per media frame.
_NOTICE_FRAME_BYTES = 3200
# The model speaks first: one completed client turn, sent once, before the
# caller has said anything (PhoneBridge.greet_if_caller_silent).
_GREETING_PROMPT = (
    "(The call has just connected and the caller is listening. Greet them now in one "
    "short sentence as Proton's phone assistant and ask how you can help, following "
    "the LANGUAGE and CALL FLOW rules. Do not mention this note.)"
)
# R47 (brief 6): for a RECOGNISED caller the generic cue above won live --
# the model greeted anonymously and never used the name. This one points at
# the CALL FLOW rules instead. The name itself stays in the system
# instruction; the cue carries none.
_GREETING_PROMPT_RECOGNISED = (
    "(The call has just connected and the caller is listening. Greet them now in one "
    "short sentence as Proton's phone assistant, exactly as the CALL FLOW rules say for "
    "a recognised caller: by their first name, mentioning their car model where "
    "natural, then ask how you can help. Follow the LANGUAGE rules. Do not mention "
    "this note.)"
)


def _greeting_prompt_for(caller_ctx: CallerContext | None, *, caller_on: bool) -> str:
    """The fast-start greeting cue; the old one unless the caller is
    recognised (flag off / unknown / shared number: byte-identical)."""
    if caller_on and is_recognised(caller_ctx):
        return _GREETING_PROMPT_RECOGNISED
    return _GREETING_PROMPT


def _ms(seconds: float) -> int:
    return round(seconds * 1000)


# 2026-11-16 call gaps (PHONE_KB_FILLER_ENABLED): the caller hears a short
# "let me check" instead of 1-3 s of silence while kb_search runs. It lives in
# the system instruction only -- never as injected realtime text, which the
# Live API treats as a caller turn (the 27 Oct double-answer bug).
# How long startup waits for the notice synthesis (2026-11-16 call gaps).
_NOTICE_PRIME_TIMEOUT_SECONDS = 10

_KB_FILLER_INSTRUCTION = (
    "Before you call kb_search, first say one short phrase in the caller's language, "
    "such as 'Let me check that for you.', then call it; never say it twice in one "
    "answer and never use it when you answer without kb_search. "
)
_HANDOFF_GUARDRAILS = (
    "NEVER hand off because you could not hear or understand the caller. Phone audio "
    "is lossy and callers switch languages mid-sentence, so when a turn is unclear, ASK "
    "THEM TO REPEAT OR REPHRASE, and try at least twice, before you even consider a "
    "handoff. A follow-up question is normal conversation and is NOT a reason to hand "
    "off — keep answering. Before you conclude you cannot answer something, you MUST "
    "have actually called kb_search for it. Hand off ONLY when the caller explicitly "
    "asks for a human, when it is a complaint or a sensitive matter, or when kb_search "
    "genuinely returned nothing useful. "
    "You cannot book service appointments or make any change for the caller; a "
    "human agent does that, so never offer to do it yourself (never say 'would you "
    "like me to schedule...'). When the caller needs an appointment, ask whether they "
    "would like to be connected to an agent who can book it, WAIT FOR THEIR ANSWER, "
    "and call request_human_handoff only after they agree. Never ask the caller a "
    "question and call a tool in the same turn. "
)

_UNANSWERED_HANDOFF_APOLOGY_EN = (
    "We're sorry, none of our agents are available to take your call right now. "
    "We've noted your call and someone will call you back soon. Goodbye."
)
_UNANSWERED_HANDOFF_APOLOGY_MS = (
    "Maaf, tiada ejen kami tersedia untuk menjawab panggilan anda sekarang. "
    "Kami telah mencatatkan panggilan anda dan seseorang akan menghubungi anda semula. "
    "Selamat tinggal."
)


class ChatRouter:
    """Class-based router for CRM webhooks plus the frontend-facing chat/voice endpoints."""

    def __init__(
        self,
        orchestrator: OrchestratorService,
        handoff_bridge: HandoffBridge | None = None,
        human_agent_bridge: HumanAgentBridgePort | None = None,
        twilio_adapter: TwilioChannelAdapter | None = None,
        live_session_factory: _LiveFactory | None = None,
        audit_log: AuditLogPort | None = None,
        acw_controller: ACWController | None = None,
        resolved_case_index: ResolvedCaseIndexer | None = None,
        softphone_registry: SoftphoneRegistry | None = None,
        presence_fetcher: PresenceFetcher | None = None,
        call_control: CallControl | None = None,
        abandon_store: AbandonRecorder | None = None,
        hold_transfer: HoldTransferHook | None = None,
        caller_context_service: CallerContextService | None = None,
        call_queue: CallQueueStore | None = None,
        phone_knowledge_port: Any | None = None,
        staff_whatsapp_sender: Any | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self._phone_knowledge_port_override = phone_knowledge_port
        # 2026-11-09: None-defaulted like the collaborators below; main.py
        # passes one only when phone_caller_context_enabled is on. Both
        # conditions are checked at use, so a service with the flag off (or
        # the flag on with no Chatwoot) changes nothing.
        self._caller_context_service = caller_context_service
        # FIX-15: None-defaulted (flag off) -> dial-status behaves as before.
        self._hold_transfer = hold_transfer
        # FIX-16: None-defaulted (flag off) -> dial-status records nothing.
        self._abandon_store = abandon_store
        # Call queue: None-defaulted (flag off) -> dial-status closes nothing.
        self._call_queue = call_queue
        self._handoff_bridge = handoff_bridge
        self._human_agent_bridge = human_agent_bridge
        self._twilio_adapter = twilio_adapter
        # The ONE staff-facing send this router makes (the SLA webhook's PIC alert)
        # goes through the staff sender, so WHATSAPP_ALERTS_MOCK_ENABLED covers it.
        # Customer sends keep `twilio_adapter`. Unset = the real adapter, as before.
        self._staff_whatsapp_sender = staff_whatsapp_sender or twilio_adapter
        self._live_session_factory: _LiveFactory = live_session_factory or connect_live
        self._audit_log = audit_log
        # P6 task 5: None-defaulted so every existing caller (main.py,
        # every pre-existing test) is untouched until a later wiring wave
        # passes one in -- see `_enter_acw_best_effort`.
        self._acw_controller = acw_controller
        # P7 task 9: same None-defaulted pattern as `acw_controller` above --
        # a later wiring wave constructs the real ResolvedCaseIndexer (with a
        # real summariser/transcript/repository/embedder) and passes it in;
        # until then this is a no-op collaborator so main.py and every
        # existing test are untouched. See `resolved_case_index.py`'s module
        # docstring for what it does and its PII caveat.
        self._resolved_case_index = resolved_case_index
        # Task 8: None-defaulted, same pattern as acw_controller/
        # resolved_case_index above -- a later wiring wave passes in the
        # real SoftphoneRegistry/PresenceFetcher; until then _fanout_
        # identities() returns [] (see its own docstring) and every
        # existing caller/test is untouched.
        self._softphone_registry = softphone_registry
        self._presence_fetcher = presence_fetcher
        # Task 10: same None-defaulted pattern as acw_controller/softphone_
        # registry above -- lets `_enter_acw_best_effort` map a fan-out
        # `<Dial>`'s winning leg back to the agent who actually answered
        # (`_answering_agent_id`), falling back to today's assignee-based
        # `start_after_call` when it is None, same as every existing caller.
        self._call_control = call_control
        # 2026-11-09 call-start latency (phone/call_start_cache.py): the
        # caller lookup starts at /voice/phone/incoming, and the PDPA notice is
        # synthesised once for playing over the stream (fast start).
        self._caller_prefetch = CallerPrefetch()
        synth = getattr(orchestrator._tts_port, "synthesize_mulaw8k", None)
        tts_language = orchestrator._settings.phone_announcement_tts_language
        self._announcement_audio = AnnouncementAudio(
            (lambda text: synth(text, tts_language)) if callable(synth) else None
        )
        self._phone_token_limiter = RateLimiter(
            orchestrator._settings.phone_token_rate_limit,
            orchestrator._settings.phone_token_rate_window_seconds,
        )
        self.router = APIRouter(tags=["chat"])
        # 2026-11-16 call gaps: the PDPA notice is synthesised before the app
        # takes traffic, so the first call after a restart also gets the
        # ~10 s-faster streamed notice instead of <Say>.
        # FastAPI 0.137 runs an included router's startup handlers twice (its
        # copy on the app plus the merged lifespan), hence the once-only flag.
        self._notice_warm_started = False
        self.router.add_event_handler("startup", self._warm_phone_notice)

        self.router.add_api_route("/webhooks/chatwoot", self.chatwoot_webhook, methods=["POST"])
        self.router.add_api_route("/webhooks/zendesk", self.zendesk_webhook, methods=["POST"])
        self.router.add_api_route("/webhooks/sunshine", self.sunshine_webhook, methods=["POST"])
        self.router.add_api_route(
            "/webhooks/zendesk-support", self.zendesk_support_webhook, methods=["POST"]
        )
        self.router.add_api_route(
            "/webhooks/zendesk-handback", self.zendesk_handback_webhook, methods=["POST"]
        )
        self.router.add_api_route(
            "/webhooks/zendesk-email", self.zendesk_email_webhook, methods=["POST"]
        )
        self.router.add_api_route(
            "/webhooks/twilio-whatsapp", self.twilio_whatsapp_webhook, methods=["POST"]
        )
        self.router.add_api_route(
            "/webhooks/zendesk-sla-escalation",
            self.sla_escalation_webhook,
            methods=["POST"],
        )
        self.router.add_api_route(
            "/cases/{ticket_id}/audit",
            self.case_audit,
            methods=["GET"],
        )
        self.router.add_api_route(
            "/chat/turn",
            self.chat_turn,
            methods=["POST"],
            response_model=ChatTurnResponse,
        )
        self.router.add_api_route("/chat/csat", self.chat_csat, methods=["POST"])
        self.router.add_api_route("/chat/nps", self.chat_nps, methods=["POST"])
        self.router.add_api_route(
            "/chat/stream/{session_id}",
            self.chat_stream,
            methods=["GET"],
        )
        self.router.add_api_route(
            "/voice/turn",
            self.voice_turn,
            methods=["POST"],
        )
        self.router.add_api_route(
            "/voice/tts",
            self.voice_tts,
            methods=["POST"],
        )
        self.router.add_api_route("/voice/phone/incoming", self.phone_incoming, methods=["POST"])
        self.router.add_api_route("/voice/phone/token", self.phone_token, methods=["POST"])
        self.router.add_api_websocket_route("/voice/phone/stream", self.phone_stream)
        self.router.add_api_route(
            "/webhooks/phone/recording-status",
            self.phone_recording_status_webhook,
            methods=["POST"],
        )
        # Package C Task 6: unlike recording-status above (registered on
        # every tenant, 404-gated inside the handler), this route is only
        # registered when the tenant has actually turned the feature on --
        # a tenant that never enabled phone_handoff has no live-call
        # transfer to report an outcome for, so there is nothing for this
        # endpoint to do; not registering it at all means an unconfigured
        # tenant gets FastAPI's own 404 with zero handler code reachable,
        # rather than a live endpoint that merely refuses.
        if orchestrator._settings.phone_handoff_enabled:
            self.router.add_api_route(
                "/webhooks/phone/dial-status",
                self.phone_dial_status_webhook,
                methods=["POST"],
            )
        # Call queue hang-up tracking. Same gating idea as the routes above:
        # registered only when the tenant turned the queue on AND a store is
        # wired, so a flag-off tenant keeps FastAPI's own 404.
        if (
            orchestrator._settings.phone_queue_enabled
            and call_queue is not None
        ):
            self.router.add_api_route(
                _QUEUE_STATUS_PATH,
                self.phone_queue_status_webhook,
                methods=["POST"],
            )
            # The hold lap's <Redirect> target: its own path (Twilio signs
            # the exact URL, so no `?stage=` on the routes above).
            self.router.add_api_route(
                _QUEUE_RETRY_PATH,
                self.phone_queue_retry_webhook,
                methods=["POST"],
            )
        # Stage 2 of the softphone handoff. A SEPARATE PATH, not a query
        # parameter on the route above: Twilio signs the exact URL it posts
        # to, including any query string, but phone_dial_status_webhook
        # reconstructs the URL for verification as
        # f"{twilio_webhook_base_url}/webhooks/phone/dial-status" and drops
        # the query -- so `?stage=2` would fail the signature check, answer
        # 401, and drop a caller who is still on the line.
        if orchestrator._settings.phone_agent_softphone_enabled:
            self.router.add_api_route(
                "/webhooks/phone/dial-status/fanout",
                self.phone_dial_status_fanout_webhook,
                methods=["POST"],
            )
        # Task 31: the Proton SOP DTMF IVR. Same registration-gating as the
        # dial-status routes above: flag off -> no /voice/phone/ivr/* route
        # exists and phone_incoming() answers exactly as before.
        self._ivr: IvrRoutes | None = None
        if orchestrator._settings.phone_dtmf_menu_enabled:
            self._ivr = IvrRoutes(
                orchestrator._settings,
                orchestrator._conversation_log_port,
                bridge_twiml=self._bridge_twiml,
                fanout_identities=self._fanout_identities,
                record_dial_outcome=(
                    self._record_dial_outcome if abandon_store is not None else None
                ),
                # Final review I2: hold/transfer + ACW on IVR agent calls.
                hold_transfer_twiml=(
                    self._hold_transfer_twiml if hold_transfer is not None else None
                ),
                enter_acw=(
                    self._enter_acw_best_effort if acw_controller is not None else None
                ),
            )
            self._ivr.register(self.router)
        elif orchestrator._settings.phone_voicemail_ingest_enabled:
            # Task 4: menu off, ingest on -> only /voice/phone/ivr/voicemail,
            # the <Record action> of the AI path's after-hours message and of
            # the queue's max-wait voicemail (`_voicemail_route_registered`).
            # Deliberately NOT kept in self._ivr: that would make
            # phone_incoming() answer with the menu.
            IvrRoutes(
                orchestrator._settings,
                orchestrator._conversation_log_port,
                bridge_twiml=self._bridge_twiml,
                fanout_identities=self._fanout_identities,
                voicemail_only=True,
            ).register(self.router)

    # --- CRM webhooks -------------------------------------------------------

    async def chatwoot_webhook(  # noqa: PLR0911, PLR0912 — webhook dispatcher fans out to several event branches
        self,
        payload: ChatwootWebhookPayload,
        token: str | None = None,
        x_chatwoot_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, str]:
        # Shared-secret gate: token query param is primary, header is fallback.
        # Chatwoot's webhook UI cannot add custom headers, so we embed the secret
        # in the webhook URL as ?token=<secret>. Gate on the configured secret
        # directly (not on whether a bridge happens to be wired) so the endpoint
        # is never left unauthenticated when chatwoot_enabled is False.
        provided = token or x_chatwoot_webhook_secret
        if not _webhook_secret_valid(self.orchestrator._settings.chatwoot_webhook_secret, provided):
            _log.warning("chatwoot_webhook_secret_invalid")
            raise HTTPException(status_code=401, detail="Invalid secret")

        # EMAIL branch: an email that arrives in the configured EMAIL-type inbox is
        # a PARALLEL path to the API-channel handoff below — the conversation IS the
        # email thread (session_id = email-<conv_id>), so we run the AI and post a
        # PUBLIC reply for Chatwoot to email back. Checked BEFORE the API-inbox
        # isolation guard because the email inbox is a *different* inbox than
        # chatwoot_inbox_id and would otherwise be filtered out as "other inbox".
        email_inbox = self.orchestrator._settings.chatwoot_email_inbox_id
        if (
            email_inbox
            and payload.conversation.inbox_id is not None
            and payload.conversation.inbox_id == email_inbox
        ):
            return await self._handle_chatwoot_email_event(payload)

        # Shared-account isolation: Chatwoot account webhooks fire for ALL inboxes.
        # When we are pinned to one inbox, ignore events for any other inbox so we
        # never act on another team's conversations.
        our_inbox = self.orchestrator._settings.chatwoot_inbox_id
        if (
            our_inbox
            and payload.conversation.inbox_id is not None
            and payload.conversation.inbox_id != our_inbox
        ):
            return {"status": "ignored_other_inbox"}

        conv_id = str(payload.conversation.id)

        # Agent resolved the conversation → resume the AI.
        if payload.event in ("conversation_resolved", "conversation_status_changed"):
            # Structured status audit log: record EVERY status transition (incl.
            # open/pending/snoozed re-opens, which don't resume the AI) so the case
            # has a from→to trail with a WIP state. from_state is the last recorded
            # to_state for this case (unknown → empty on the first transition).
            await self._log_status_transition(conv_id, payload)
            # Only an actual resolve resumes the AI; a status change to open/pending
            # (e.g. an agent re-opening) must NOT hand control back to the bot.
            if (
                payload.event == "conversation_status_changed"
                and payload.conversation.status not in (None, "resolved")
            ):
                return {"status": "logged"}
            session_id = None
            if self._handoff_bridge is not None:
                session_id = await self._handoff_bridge.session_id_for(conv_id)
            if session_id:
                # Clear BOTH pause mechanisms: the adapter/web pause AND the ADK
                # WhatsApp handoff state the WhatsApp inbound path checks; then tear
                # down the mapping so a future handoff re-registers cleanly.
                await self.orchestrator._ticketing_port.unpause_ai_for_session(session_id)
                await self.orchestrator.resume_ai(session_id)
                if self._handoff_bridge is not None:
                    await self._handoff_bridge.unregister(session_id)
                _log.info("chatwoot_resolved_unpaused", session_id=session_id)
            # P7 task 9: fire the auto-summary / resolved-case index add-on.
            # This is the single point that both branches above (a genuine
            # `conversation_resolved` event, and a `conversation_status_changed`
            # that lands on "resolved") funnel through, so an agent re-opening a
            # case (status not in (None, "resolved")) already returned above and
            # never reaches this call -- only an actual resolve does.
            # `handle_resolved` never raises (see resolved_case_index.py), so
            # this is safe to await inline without a wrapping try/except here.
            # 2026-11-09: never for a phone call -- its transcript and handoff
            # note are already there, and an abandoned call got an EMPTY
            # "[Auto-summary — resolved case]" note.
            if self._resolved_case_index is not None and not is_phone_conversation(
                payload.conversation.model_dump()
            ):
                await self._resolved_case_index.handle_resolved(conversation_id=conv_id)
            return {"status": "resolved"}

        if payload.event != "message_created":
            return {"status": "ignored"}

        # Agent reply (outgoing, non-private) → relay to the customer channel.
        if payload.message_type == "outgoing" and not payload.private:
            # First-response marker for the SLA engine: an outgoing, non-private
            # message IS an agent reply, so the 8h no-response scan can tell a
            # responded case from an un-responded one. Deduped so re-fired webhooks
            # / subsequent agent replies don't append duplicate markers.
            await self._record_first_response(conv_id)
            if self._human_agent_bridge is None or self._handoff_bridge is None:
                return {"status": "no_bridge"}
            events = self._human_agent_bridge.parse_webhook_events(payload.model_dump())
            for event in events:
                await self._handoff_bridge.publish(event)
                await self._relay_agent_reply_to_whatsapp(event)
            return {"status": "relayed", "delivered": str(len(events))}

        # Customer message into a Chatwoot-hosted inbox → run the bot. Only when
        # Chatwoot is the customer channel; for a handoff-console deployment this is
        # OFF, or the escalation seed message / forwarded customer messages trigger
        # the bot and it re-escalates in an infinite loop.
        if payload.message_type != "incoming":
            return {"status": "ignored"}
        if not self.orchestrator._settings.chatwoot_bot_replies_to_incoming:
            return {"status": "ignored_incoming"}

        content = (payload.content or "").strip()
        if not content:
            return {"status": "empty_content"}

        session_id = f"chatwoot-conv-{conv_id}"

        _log.info("chatwoot_webhook_received", conv_id=conv_id, session_id=session_id)

        turn_result = await self.orchestrator.handle_turn(session_id=session_id, text=content)

        if turn_result.reply:
            await self.orchestrator._chat_port.send_message(
                conversation_id=conv_id, text=turn_result.reply
            )

        return {"status": "ok"}

    async def _log_status_transition(self, conv_id: str, payload: ChatwootWebhookPayload) -> None:
        """Append a case status transition to the audit log (best-effort).

        ``to_state`` is the WIP-aware mapping of the new Chatwoot status;
        ``from_state`` is the last recorded ``to_state`` for this case (empty on
        the first transition, since Chatwoot's webhook does not carry the prior
        status). The actor is the sender/assignee name when present, else "agent".
        No-op when no audit log is wired.
        """
        if self._audit_log is None:
            return
        to_state = _chatwoot_state(payload.conversation.status)
        # Task 29: parking a case (snooze) after the agent recorded a
        # TEMP_CLOSED must not turn it back into WIP -- neither the attribute
        # nor the audit trail, so the two never contradict each other. Open /
        # pending / resolved still supersede it.
        ticketing = getattr(self.orchestrator, "_ticketing_port", None)
        if (
            to_state is CaseState.WIP
            and (payload.conversation.status or "").lower() == "snoozed"
            and hasattr(ticketing, "_request")
            and await self._case_state_attr(ticketing, conv_id) == CaseState.TEMP_CLOSED.value
        ):
            return
        entries = await self._audit_log.list_for_ticket(conv_id)
        from_state = entries[-1].to_state if entries else ""
        sender = payload.sender
        actor_user_id: int | None = None
        if sender is not None and sender.type == "contact":
            # A customer's action is not an agent's: never record their contact
            # id as a Chatwoot user id, and never name them as the agent.
            actor = "customer"
        elif sender is not None and sender.type == "agent_bot":
            actor = "agent-bot"
        else:
            actor = (sender.name if sender and sender.name else None) or "agent"
            # Only a confirmed agent ("user") gets an id. Older payloads with no
            # `type` keep the name (as before) but no id.
            if sender is not None and sender.type == "user":
                actor_user_id = sender.id
        await self._audit_log.append(
            AuditEntry(
                ticket_id=conv_id,
                session_id=f"chatwoot-conv-{conv_id}",
                actor=actor,
                from_state=from_state,
                to_state=to_state.value,
                at=datetime.now(UTC).isoformat(),
                remark=f"status_changed -> {payload.conversation.status}",
                event_type="status_change",
                actor_user_id=actor_user_id,
                actor_name=actor,
                target=f"case:{conv_id}",
            )
        )
        _log.info("chatwoot_status_transition_logged", conv_id=conv_id, to_state=to_state.value)

        # Surface the case state in the Chatwoot right panel as a custom attribute.
        # This is best-effort: a failure here must not break the webhook handler.
        #
        # Package C Task 5 review fix (Critical 1, round 2): this fires on
        # EVERY Chatwoot status-change webhook -- by far the most common
        # trigger of any custom-attributes writer in this codebase. Posting
        # a bare `{case_state: ...}` object here (the old `_request` call)
        # would REPLACE the whole custom_attributes object on every status
        # change, silently erasing case_category/recording_url/external_id/
        # vehicle_model/etc. on every resolve. Routed through the adapter's
        # merge-safe helper instead -- see ChatwootAdapter._merge_custom_
        # attributes's docstring for why a bare POST clobbers.
        # `hasattr(ticketing, "_merge_custom_attributes")` duck-types the
        # SAME Chatwoot-only gate the old `hasattr(..., "_request")` check
        # used (only ChatwootAdapter defines either method).
        try:
            ticketing = self.orchestrator._ticketing_port
            if hasattr(ticketing, "_merge_custom_attributes"):
                await ticketing._merge_custom_attributes(
                    conv_id, {CHATWOOT_CASE_STATE_ATTR: to_state.value}
                )
        except Exception as exc:
            _log.warning("case_state_attr_write_failed", conv_id=conv_id, error=str(exc))

    @staticmethod
    async def _case_state_attr(ticketing: Any, conv_id: str) -> str | None:
        """The conversation's current `case_state` attribute, or None (fail-open)."""
        try:
            res = await ticketing._request("GET", f"/conversations/{conv_id}")
            attrs = res.get("custom_attributes") if isinstance(res, dict) else None
            value = (attrs or {}).get(CHATWOOT_CASE_STATE_ATTR)
            return str(value) if value else None
        except Exception:
            return None

    async def _record_first_response(self, conv_id: str) -> None:
        """Record a FIRST_RESPONSE audit marker on the first agent reply (deduped)."""
        if self._audit_log is None:
            return
        entries = await self._audit_log.list_for_ticket(conv_id)
        if any(e.to_state == FIRST_RESPONSE_STATE for e in entries):
            return  # already recorded — don't append duplicate markers
        from_state = entries[-1].to_state if entries else ""
        await self._audit_log.append(
            AuditEntry(
                ticket_id=conv_id,
                session_id=f"chatwoot-conv-{conv_id}",
                actor="agent",
                from_state=from_state,
                to_state=FIRST_RESPONSE_STATE,
                at=datetime.now(UTC).isoformat(),
                remark="first agent response",
                event_type="first_response",
                actor_name="agent",
                target=f"case:{conv_id}",
            )
        )
        _log.info("chatwoot_first_response_logged", conv_id=conv_id)

    async def _handle_chatwoot_email_event(  # noqa: PLR0911 — sequential loop/dedup guards each early-return
        self, payload: ChatwootWebhookPayload
    ) -> dict[str, str]:
        """Route a Chatwoot EMAIL-inbox event to the shared email flow.

        A Chatwoot conversation in the email inbox IS the email thread, exactly
        like a Zendesk email ticket: the conversation id plays the role of the
        ticket id and ``session_id = email-<conv_id>``. We run the AI and (unless
        email_draft_assist) post a PUBLIC reply so Chatwoot emails it back to the
        customer, reusing ``_handle_email_turn`` / ``_handle_email_survey`` so the
        Zendesk-ticket and Chatwoot-conversation email paths share one implementation.

        Loop/echo guards mirror the Zendesk email path: only incoming, non-private
        customer messages are answered; agent/AI outgoing messages and no-reply
        senders are ignored; a dedup marker skips re-fired webhooks and any reply
        fed back as input. Paused conversations are owned by a human, so we no-op.
        """
        # Only conversation-message events carry customer text; resolves etc. no-op.
        if payload.event != "message_created":
            return {"status": "ignored"}
        # Loop guard: only act on the customer's own inbound message. Our AI reply
        # and any agent reply come back as outgoing (or private notes) — never
        # answer those, or the bot talks to itself.
        if payload.message_type != "incoming" or payload.private:
            return {"status": "ignored"}

        conv_id = str(payload.conversation.id)
        session_id = f"email-{conv_id}"

        state = await self.orchestrator.conversation_state(session_id)
        if state == "paused":
            return {"status": "paused"}

        text = (payload.content or "").strip()
        requester_name = payload.sender.name if payload.sender else None
        requester_email = payload.sender.email if payload.sender else None
        if not text:
            return {"status": "ignored"}
        if _is_no_reply(requester_email):
            _log.info("chatwoot_email_no_reply_skipped", conv_id=conv_id)
            return {"status": "ignored"}

        # Dedup guard: a re-fired webhook, or the AI's own reply echoed back as an
        # incoming message, equals either the last inbound we processed or the last
        # reply we posted — skip it so the AI never answers itself or double-answers.
        last_inbound, last_reply = await self.orchestrator.get_email_dedup(session_id)
        if text in (last_inbound, last_reply):
            _log.info("chatwoot_email_duplicate_skipped", conv_id=conv_id)
            return {"status": "duplicate"}

        # Claim the inbound BEFORE the (slow) AI turn so concurrent re-fired
        # webhooks hit the dedup check above and skip instead of racing through.
        await self.orchestrator.remember_email_exchange(session_id, inbound=text)

        _log.info("chatwoot_email_received", session_id=session_id)
        return await self._handle_email_turn(conv_id, session_id, state, text, requester_name)

    async def twilio_whatsapp_webhook(self, request: Request) -> Response:
        """Inbound WhatsApp message from Twilio. Verify signature, run the AI,
        reply via Twilio REST, and mirror the conversation into Zendesk."""
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        token = self.orchestrator._settings.twilio_auth_token
        # Twilio signs the exact PUBLIC url it POSTs to. Behind a tunnel/proxy
        # (cloudflared, ngrok) request.url reports the local scheme/host, which
        # breaks the signature. Prefer the configured public base when set.
        base = self.orchestrator._settings.twilio_webhook_base_url
        verify_url = f"{base.rstrip('/')}/webhooks/twilio-whatsapp" if base else str(request.url)
        signature = request.headers.get("X-Twilio-Signature")
        if token and not verify_twilio_signature(token, verify_url, params, signature):
            _log.warning("twilio_whatsapp_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        from_addr = params.get("From", "")
        body = (params.get("Body") or "").strip()
        if not from_addr or not body:
            return Response(status_code=200)

        e164 = from_addr.replace("whatsapp:", "")
        session_id = f"whatsapp-{e164}"
        profile_name = params.get("ProfileName")
        _log.info("twilio_whatsapp_received", session_id=session_id)

        state = await self.orchestrator.whatsapp_state(session_id)
        if state == "awaiting_survey":
            await self._handle_whatsapp_survey(from_addr, session_id, body)
            return Response(status_code=200)
        if state == "paused":
            await self.orchestrator.forward_whatsapp_to_agent(session_id, body)
            return Response(status_code=200)

        result = await self.orchestrator.handle_turn(
            session_id=session_id, text=body, **self._whatsapp_caller(e164)
        )

        if await self.orchestrator.needs_whatsapp_handoff(session_id):
            summary = result.reply or "Customer requested a human agent."
            await self.orchestrator.begin_whatsapp_handoff(
                session_id, summary, customer_name=profile_name, customer_phone=e164
            )
            if self._twilio_adapter is not None:
                await self._twilio_adapter.send_message(
                    conversation_id=from_addr, text=_HANDOFF_MESSAGE
                )
        else:
            await self._send_whatsapp_reply(from_addr, result)

        await self.orchestrator.capture_conversation(
            session_id, channel="WhatsApp", customer_name=profile_name, customer_phone=e164
        )
        return Response(status_code=200)

    def _whatsapp_caller(self, e164: str) -> dict[str, Any]:
        """The sender's number for the turn's caller context (brief 6). Only
        from this Twilio-signed webhook -- never derived from a session id,
        which /chat/turn lets the browser choose. Flag off -> no kwarg, the
        call is exactly as before."""
        settings = self.orchestrator._settings
        # M-5: no Twilio token = the webhook verified no signature, so the
        # From number proves nothing.
        if not settings.chat_turn_caller_context_enabled or not e164 or not settings.twilio_auth_token:
            return {}
        return {"customer_phone": e164}

    async def _attribute_nps_agent(self, ticket_id: str) -> None:
        """Best-effort: stamp the agent assigned to `ticket_id` AT THIS
        MOMENT as the NPS attribution tag (P8 task 5). Called once, at the
        instant the survey is answered -- see nps.py's module docstring for
        why this must never be re-derived later from a live lookup."""
        port = self.orchestrator._conversation_log_port
        agent_id = await port.get_conversation_assignee(ticket_id)
        if agent_id is not None:
            await record_nps_agent_attribution(port, ticket_id, agent_id)

    async def _whatsapp_survey_giveup(self, from_addr: str, session_id: str, body: str) -> None:
        """Second invalid survey reply: stop trapping the customer, resume
        normal AI handling of this message."""
        await self.orchestrator.resume_ai(session_id)
        result = await self.orchestrator.handle_turn(
            session_id=session_id,
            text=body,
            **self._whatsapp_caller(from_addr.replace("whatsapp:", "")),
        )
        await self._send_whatsapp_reply(from_addr, result)
        await self.orchestrator.capture_conversation(session_id, channel="WhatsApp")

    async def _handle_whatsapp_nps_survey(self, from_addr: str, session_id: str, body: str) -> None:
        score = parse_nps(body)
        if score is not None:
            await self.orchestrator.record_nps(session_id, score, channel="WhatsApp")
            ticket_id = await self.orchestrator._conversation_log_port.find_conversation_ticket(
                session_id
            )
            if ticket_id:
                await self._attribute_nps_agent(ticket_id)
            # record_nps (unlike record_csat) deliberately does not touch
            # handoff state -- see its docstring -- so the "back to the bot"
            # transition the auto-survey flow needs is done explicitly here.
            await self.orchestrator.resume_ai(session_id)
            if self._twilio_adapter is not None:
                await self._twilio_adapter.send_message(conversation_id=from_addr, text=_NPS_THANKS)
            return
        # Invalid: nudge once, then stop trapping the customer.
        if await self.orchestrator.consume_survey_nudge(session_id):
            if self._twilio_adapter is not None:
                await self._twilio_adapter.send_message(conversation_id=from_addr, text=_NPS_NUDGE)
            return
        await self._whatsapp_survey_giveup(from_addr, session_id, body)

    async def _handle_whatsapp_survey(self, from_addr: str, session_id: str, body: str) -> None:
        # Re-hashes the SAME session_id used to pick the question when the
        # survey was sent, so the reply is always parsed against the
        # question this conversation was actually asked.
        if should_survey_nps(session_id, self.orchestrator._settings.nps_sample_rate):
            await self._handle_whatsapp_nps_survey(from_addr, session_id, body)
            return
        score = OrchestratorService.parse_csat(body)
        if score is not None:
            await self.orchestrator.record_csat(session_id, score, channel="WhatsApp")
            if self._twilio_adapter is not None:
                await self._twilio_adapter.send_message(
                    conversation_id=from_addr, text=_CSAT_THANKS
                )
            return
        # Invalid: nudge once, then stop trapping the customer.
        if await self.orchestrator.consume_survey_nudge(session_id):
            if self._twilio_adapter is not None:
                await self._twilio_adapter.send_message(conversation_id=from_addr, text=_CSAT_NUDGE)
            return
        # Second invalid → resume AI and process this message normally.
        await self._whatsapp_survey_giveup(from_addr, session_id, body)

    async def _send_whatsapp_reply(self, to: str, result: Any) -> None:
        """Send the AI reply to WhatsApp.

        When the turn produced model cards WITH images, send them as a sequence
        of image cards (lead-in text + one media message per model) — the closest
        thing to a carousel the WhatsApp sandbox allows without approved
        templates. Otherwise fall back to a single flattened text reply.
        """
        adapter = self._twilio_adapter
        if adapter is None:
            return

        products = getattr(result, "products", None) or []
        cards = [p for p in products if getattr(p, "image_url", None)][:_MAX_WHATSAPP_CARDS]
        if cards:
            lead = _sanitize_for_whatsapp(result.reply or "")
            if lead:
                await adapter.send_message(conversation_id=to, text=lead)
            for product in cards:
                await adapter.send_message(
                    conversation_id=to,
                    text=_card_caption(product),
                    media_url=product.image_url,
                )
            return

        text = _whatsapp_reply_text(result)
        if text:
            await adapter.send_message(conversation_id=to, text=text)

    async def zendesk_webhook(self, payload: ZendeskWebhookPayload) -> dict[str, str]:
        for event in payload.events:
            if event.type != "conversation:message":
                continue

            author_role = event.payload.message.author.role
            if author_role != "user":
                continue

            content = event.payload.message.content.text
            if not content or not content.strip():
                continue

            conv_id = event.payload.conversation.id
            session_id = f"zendesk-conv-{conv_id}"

            _log.info("zendesk_webhook_received", conv_id=conv_id, session_id=session_id)

            turn_result = await self.orchestrator.handle_turn(
                session_id=session_id, text=content.strip()
            )

            if turn_result.reply:
                await self.orchestrator._chat_port.send_message(
                    conversation_id=conv_id, text=turn_result.reply
                )

        return {"status": "ok"}

    async def sunshine_webhook(
        self,
        request: Request,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, str]:
        """Receive a Sunshine Conversations webhook payload.

        We only fan out `business`-author message events — those represent the
        Zendesk agent replying from their workspace. Customer (`user`) events
        are echoes of what the frontend already showed when the user pressed
        Send, so we ignore them.
        """
        if self._handoff_bridge is None or self._human_agent_bridge is None:
            raise HTTPException(status_code=503, detail="Handoff bridge not configured")

        body = await request.body()
        if not self._human_agent_bridge.verify_webhook_signature(body, x_api_key):
            _log.warning("sunshine_webhook_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid JSON") from None

        events = self._human_agent_bridge.parse_webhook_events(payload)
        for event in events:
            await self._handoff_bridge.publish(event)
            await self._relay_agent_reply_to_whatsapp(event)

        _log.info("sunshine_webhook_received", event_count=len(events))
        return {"status": "ok", "delivered": str(len(events))}

    async def _relay_agent_reply_to_whatsapp(self, event: AgentMessageEvent) -> None:
        """Bridge a human agent's Sunshine reply back to the customer's WhatsApp.

        Web chat receives agent replies over SSE (`/chat/stream/{session_id}`);
        WhatsApp has no such subscriber, so for `whatsapp-*` sessions we push the
        reply out through Twilio. Other channels are unaffected.
        """
        if self._twilio_adapter is None or self._handoff_bridge is None:
            return
        session_id = await self._handoff_bridge.session_id_for(event.conversation_id)
        if not session_id or not session_id.startswith("whatsapp-"):
            return
        to = "whatsapp:" + session_id[len("whatsapp-") :]
        await self._twilio_adapter.send_message(
            conversation_id=to, text=_sanitize_for_whatsapp(event.text)
        )

    async def zendesk_support_webhook(
        self,
        payload: ZendeskSupportWebhookPayload,
        x_proton_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, str]:
        """Receive a Zendesk Support webhook comment payload.

        Triggers on public agent replies on standard Support tickets, and
        relays them to the active SSE channel.
        """
        if self._handoff_bridge is None:
            raise HTTPException(status_code=503, detail="Handoff bridge not configured")

        expected_secret = self.orchestrator._settings.zendesk_support_webhook_secret
        if expected_secret and (
            not x_proton_webhook_secret or x_proton_webhook_secret != expected_secret
        ):
            _log.warning("zendesk_support_webhook_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        session_id = payload.session_id
        if not session_id or not session_id.strip():
            return {"status": "ignored"}

        if session_id.startswith("whatsapp-") and self._twilio_adapter is not None:
            to = "whatsapp:" + session_id[len("whatsapp-") :]
            await self._twilio_adapter.send_message(
                conversation_id=to, text=_sanitize_for_whatsapp(payload.text)
            )
            return {"status": "relayed"}

        if not session_id.startswith("sim-"):
            return {"status": "ignored"}

        # Check if the session is actually handed off / active in our bridge
        is_active = await self._handoff_bridge.is_handed_off(session_id)
        if not is_active:
            _log.info("zendesk_support_webhook_session_not_active", session_id=session_id)
            return {"status": "session_not_active"}

        conversation_id = await self._handoff_bridge.conversation_id_for(session_id)
        if not conversation_id:
            conversation_id = session_id

        event = AgentMessageEvent(
            conversation_id=conversation_id,
            author_name=payload.author_name,
            text=payload.text,
            timestamp=datetime.now(UTC),
        )

        # Populate cache mapping if missing
        if conversation_id not in self._handoff_bridge._conv_cache:
            self._handoff_bridge._conv_cache[conversation_id] = session_id
            self._handoff_bridge._session_cache[session_id] = conversation_id

        await self._handoff_bridge.publish(event)
        _log.info("zendesk_support_webhook_processed", session_id=session_id)
        return {"status": "ok"}

    async def zendesk_handback_webhook(
        self,
        payload: ZendeskHandbackPayload,
        x_proton_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, str]:
        """Receive a Zendesk/CRM ticket status update webhook.

        When a ticket is resolved or closed, this webhook unpauses the AI
        for the session so the bot takes back control of subsequent messages.
        """
        expected_secret = self.orchestrator._settings.zendesk_support_webhook_secret
        if expected_secret and (
            not x_proton_webhook_secret or x_proton_webhook_secret != expected_secret
        ):
            _log.warning("zendesk_handback_webhook_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        session_id = payload.session_id
        if not session_id or not session_id.strip():
            return {"status": "ignored"}

        _log.info("zendesk_handback_webhook_received", session_id=session_id, status=payload.status)

        # Unpause AI for the session
        await self.orchestrator._ticketing_port.unpause_ai_for_session(session_id)

        if session_id.startswith("whatsapp-"):
            # The handback trigger fires on EVERY update to a solved ticket
            # (including our own CSAT comment + tag writes), so only start the
            # survey on a genuine handoff (paused) -> solved transition. Once the
            # survey is sent (awaiting_survey) or completed (active), re-fires are
            # ignored — preventing duplicate survey messages.
            if await self.orchestrator.conversation_state(session_id) == "paused":
                await self.orchestrator.begin_survey(session_id)
                if self._twilio_adapter is not None:
                    to = "whatsapp:" + session_id[len("whatsapp-") :]
                    # P8 task 5: the SAME session_id is hashed again when the
                    # reply arrives (_handle_whatsapp_survey), so the question
                    # asked here and the one the reply is parsed against are
                    # always the same one for this conversation.
                    nps_mode = should_survey_nps(
                        session_id, self.orchestrator._settings.nps_sample_rate
                    )
                    text = _NPS_SURVEY_MESSAGE if nps_mode else _SURVEY_MESSAGE
                    await self._twilio_adapter.send_message(conversation_id=to, text=text)
        elif session_id.startswith("email-"):
            # Only on a genuine handoff (paused) -> solved transition; re-fires
            # from our own survey/CSAT writes are end-user-agnostic and ignored.
            if await self.orchestrator.conversation_state(session_id) == "paused":
                ticket_id = session_id[len("email-") :]
                await self.orchestrator.begin_survey(session_id)
                nps_mode = should_survey_nps(
                    session_id, self.orchestrator._settings.nps_sample_rate
                )
                text = _EMAIL_NPS_SURVEY_MESSAGE if nps_mode else _EMAIL_SURVEY_MESSAGE
                await self.orchestrator._conversation_log_port.post_public_reply(ticket_id, text)
        else:
            await self.orchestrator.begin_survey(session_id)
            if self._handoff_bridge is not None:
                await self._handoff_bridge.publish_survey(session_id)

        # Close the live agent stream AFTER the survey event is queued, so the
        # web client receives the survey event before the stream terminates.
        if self._handoff_bridge is not None:
            await self._handoff_bridge.unregister(session_id)

        return {"status": "unpaused", "session_id": session_id}

    async def sla_escalation_webhook(
        self,
        payload: SlaEscalationPayload,
        x_proton_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, str]:
        """SLA escalation webhook — records an audit transition and optionally alerts PIC via WhatsApp."""
        expected = self.orchestrator._settings.sla_webhook_secret
        if expected and (not x_proton_webhook_secret or x_proton_webhook_secret != expected):
            _log.warning("sla_escalation_webhook_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")
        if self._audit_log is None:
            raise HTTPException(status_code=503, detail="Audit log not configured")
        to_state = CaseState.WIP if payload.level == "escalate" else CaseState.PENDING
        await record_transition(
            self._audit_log,
            ticket_id=payload.ticket_id,
            session_id=payload.session_id,
            actor="sla-automation",
            from_state=CaseState.OPEN,
            to_state=to_state,
            at=datetime.now(UTC).isoformat(),
            remark=payload.remark or f"SLA {payload.level}",
        )
        if payload.pic_whatsapp and self._staff_whatsapp_sender is not None:
            await self._staff_whatsapp_sender.send_message(
                conversation_id="whatsapp:" + payload.pic_whatsapp.removeprefix("whatsapp:"),
                text=f"⚠️ SLA {payload.level} on case {payload.ticket_id}. Please action.",
            )
        return {"status": "recorded"}

    async def case_audit(self, ticket_id: str) -> dict[str, Any]:
        """Retrieve audit trail for a case (ticket)."""
        if self._audit_log is None:
            raise HTTPException(status_code=503, detail="Audit log not configured")
        rows = await self._audit_log.list_for_ticket(ticket_id)
        return {"ticket_id": ticket_id, "audit": [asdict(r) for r in rows]}

    async def zendesk_email_webhook(
        self,
        payload: ZendeskEmailWebhookPayload,
        x_proton_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, str]:
        """Inbound customer email, delivered by a Zendesk trigger.

        The ticket IS the conversation (session_id = email-<ticket_id>). We run
        the AI, post the reply as a public comment (Zendesk emails it), and route
        by conversation state. Paused sessions are handled by a human in Zendesk,
        so we no-op.
        """
        expected_secret = self.orchestrator._settings.zendesk_support_webhook_secret
        if expected_secret and (
            not x_proton_webhook_secret or x_proton_webhook_secret != expected_secret
        ):
            _log.warning("zendesk_email_webhook_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        ticket_id = payload.ticket_id.strip()
        if not ticket_id:
            return {"status": "ignored"}
        session_id = f"email-{ticket_id}"

        state = await self.orchestrator.conversation_state(session_id)
        if state == "paused":
            return {"status": "paused"}

        # The trigger sends only the ticket id (safe JSON); fetch the customer's
        # message from Zendesk. Payload text, if present, is preferred (tests / legacy).
        text = (payload.text or "").strip()
        requester_name = payload.requester_name
        requester_email = payload.requester_email
        if not text:
            (
                fetched_text,
                fetched_name,
                fetched_email,
            ) = await self.orchestrator._conversation_log_port.get_latest_public_comment(ticket_id)
            text = (fetched_text or "").strip()
            requester_name = requester_name or fetched_name
            requester_email = requester_email or fetched_email
        if not text:
            return {"status": "ignored"}
        if _is_no_reply(requester_email):
            _log.info("zendesk_email_webhook_no_reply_skipped", ticket_id=ticket_id)
            return {"status": "ignored"}

        # Dedup guard: a Zendesk trigger can fire more than once for one comment
        # (create+update, retries), and if the requester happens to BE a Zendesk
        # agent, the AI's own public reply is re-delivered as customer input. In
        # both cases the fetched text equals either the last inbound we processed
        # or the last reply we posted — skip it so the AI never answers itself or
        # double-answers a message.
        last_inbound, last_reply = await self.orchestrator.get_email_dedup(session_id)
        if text in (last_inbound, last_reply):
            _log.info("zendesk_email_webhook_duplicate_skipped", ticket_id=ticket_id)
            return {"status": "duplicate"}

        # Claim this inbound BEFORE the (slow, multi-second) AI turn. Zendesk can
        # re-fire the trigger several times for one email, all arriving while the
        # first turn is still running; writing the marker now means those re-fires
        # hit the dedup check above and skip instead of racing through.
        await self.orchestrator.remember_email_exchange(session_id, inbound=text)

        _log.info("zendesk_email_received", session_id=session_id)
        return await self._handle_email_turn(ticket_id, session_id, state, text, requester_name)

    async def _handle_email_turn(
        self,
        ticket_id: str,
        session_id: str,
        state: str,
        text: str,
        requester_name: str | None,
    ) -> dict[str, str]:
        """Run the AI turn for a (deduped, non-paused) inbound email and post the
        reply, routing by conversation state. The inbound is already recorded by
        the caller; here we record the reply so it is never fed back as input."""
        if state == "awaiting_survey":
            await self._handle_email_survey(ticket_id, session_id, text)
            return {"status": "ok"}

        result = await self.orchestrator.handle_turn(session_id=session_id, text=text)
        await self.orchestrator.bind_email_ticket(session_id, ticket_id)

        port = self.orchestrator._conversation_log_port
        if await self.orchestrator.needs_handoff(session_id):
            summary = result.reply or "Customer requested a human agent."
            await self.orchestrator.begin_handoff(
                session_id, summary, channel="email", customer_name=requester_name
            )
            await port.post_public_reply(ticket_id, _EMAIL_HANDOFF_MESSAGE)
            await self.orchestrator.remember_email_exchange(
                session_id, reply=_EMAIL_HANDOFF_MESSAGE
            )
        else:
            await self._post_email_active_reply(ticket_id, session_id, result.reply or "")
            await self.orchestrator.remember_email_exchange(session_id, reply=result.reply or "")
        return {"status": "ok"}

    async def _post_email_active_reply(self, ticket_id: str, session_id: str, reply: str) -> None:
        port = self.orchestrator._conversation_log_port
        if not reply:
            _log.warning("zendesk_email_empty_reply", session_id=session_id)
            return
        if self.orchestrator._settings.email_draft_assist:
            await port.append_conversation_comment(ticket_id, f"[AI draft]\n{reply}")
        else:
            await port.post_public_reply(ticket_id, reply, status="pending")

    async def _email_survey_giveup(self, ticket_id: str, session_id: str, body: str) -> None:
        """Second invalid survey reply: stop trapping the customer, resume
        normal AI handling of this message."""
        port = self.orchestrator._conversation_log_port
        await self.orchestrator.resume_ai(session_id)
        result = await self.orchestrator.handle_turn(session_id=session_id, text=body)
        await self.orchestrator.bind_email_ticket(session_id, ticket_id)
        reply = getattr(result, "reply", "") or ""
        if reply:
            await port.post_public_reply(ticket_id, reply, status="pending")

    async def _handle_email_nps_survey(self, ticket_id: str, session_id: str, body: str) -> None:
        port = self.orchestrator._conversation_log_port
        score = parse_nps(body)
        if score is not None:
            await self.orchestrator.record_nps(session_id, score, channel="email")
            await self._attribute_nps_agent(ticket_id)
            # record_nps deliberately does not touch handoff state -- see its
            # docstring -- so the "back to the bot" transition is explicit here.
            await self.orchestrator.resume_ai(session_id)
            await port.post_public_reply(ticket_id, _EMAIL_NPS_THANKS, status="solved")
            return
        if await self.orchestrator.consume_survey_nudge(session_id):
            await port.post_public_reply(ticket_id, _EMAIL_NPS_NUDGE)
            return
        await self._email_survey_giveup(ticket_id, session_id, body)

    async def _handle_email_survey(self, ticket_id: str, session_id: str, body: str) -> None:
        port = self.orchestrator._conversation_log_port
        # Re-hashes the SAME session_id used to pick the question when the
        # survey was sent -- see _handle_whatsapp_survey's identical note.
        if should_survey_nps(session_id, self.orchestrator._settings.nps_sample_rate):
            await self._handle_email_nps_survey(ticket_id, session_id, body)
            return
        score = OrchestratorService.parse_csat(body)
        if score is not None:
            await self.orchestrator.record_csat(session_id, score, channel="email")
            await port.post_public_reply(ticket_id, _EMAIL_CSAT_THANKS, status="solved")
            return
        if await self.orchestrator.consume_survey_nudge(session_id):
            await port.post_public_reply(ticket_id, _EMAIL_CSAT_NUDGE)
            return
        # Second invalid → resume AI and process this message as a normal turn.
        await self._email_survey_giveup(ticket_id, session_id, body)

    # --- Frontend-facing API (consumed by the Vue app) ----------------------

    def _guard_session(self, session_id: str, x_api_key: str | None) -> None:
        """R49/R53: /chat/turn, /voice/turn, /chat/stream, /chat/csat and
        /chat/nps are reachable from the browser, and
        the browser chooses ``session_id``. A server-owned id (a WhatsApp
        sender's, an agent-service crm- conversation, a phone call, ...)
        would let it read or steer that session -- including its cached
        customer paragraph. Such ids need the backend service credential the
        agent's ProtonConfigClient already sends (x-api-key ==
        PROTON_BACKEND_KEY, constant-time; blank key fails closed). In-process
        channel code (Twilio WhatsApp webhook, phone bridge) never passes
        through here."""
        if not session_id.strip().lower().startswith(SERVER_OWNED_SESSION_PREFIXES):
            return
        key = self.orchestrator._settings.proton_backend_key
        if (
            key
            and x_api_key
            and hmac.compare_digest(x_api_key.encode("utf-8"), key.encode("utf-8"))
        ):
            return
        _log.warning("chat_turn_server_owned_session_refused", session_prefix=session_id[:9])
        raise HTTPException(status_code=403, detail="Forbidden session id")

    async def chat_turn(
        self, req: ChatTurnRequest, x_api_key: str | None = Header(default=None)
    ) -> ChatTurnResponse:
        """Run a single text chat turn and return the assistant's reply."""
        self._guard_session(req.session_id, x_api_key)
        _log.info("chat_turn_received", session_id=req.session_id, text_length=len(req.text))
        result = await self.orchestrator.handle_turn(
            session_id=req.session_id,
            text=req.text,
            inbox_id=req.inbox_id,
            audio_base64=req.audio_base64,
            audio_mime_type=req.audio_mime_type,
            image_base64=req.image_base64,
            image_mime_type=req.image_mime_type,
            video_base64=req.video_base64,
            video_mime_type=req.video_mime_type,
            **({"persona_phone": req.persona_phone} if req.persona_phone else {}),
        )
        return ChatTurnResponse(
            reply=result.reply,
            language=result.language,
            sentiment=result.sentiment,
            handoff=_handoff_dict(result),
            forwarded_to_agent=result.forwarded_to_agent,
            products=_products_list(result),
        )

    async def chat_csat(
        self, payload: CsatRequest, x_api_key: str | None = Header(default=None)
    ) -> dict[str, str]:
        self._guard_session(payload.session_id, x_api_key)  # R53
        await self.orchestrator.record_csat(payload.session_id, payload.score, channel="web")
        return {
            "status": "ok",
            "message": "Thank you for your feedback!",
        }

    async def chat_nps(
        self, payload: NpsRequest, x_api_key: str | None = Header(default=None)
    ) -> dict[str, str]:
        self._guard_session(payload.session_id, x_api_key)  # R53
        await self.orchestrator.record_nps(payload.session_id, payload.score, channel="web")
        return {
            "status": "ok",
            "message": "Thank you for your feedback!",
        }

    async def chat_stream(
        self, session_id: str, x_api_key: str | None = Header(default=None)
    ) -> StreamingResponse:
        """SSE stream of human-agent messages for a handed-off session.

        Emits one event per agent message. A 30-second heartbeat keeps the
        connection alive through HTTP proxies. The stream terminates when the
        session is unregistered (e.g. `New session` clicked) or when the
        client disconnects.

        R53: a server-owned session id (a WhatsApp customer's agent replies)
        needs the backend key, as for /chat/turn.
        """
        self._guard_session(session_id, x_api_key)
        if self._handoff_bridge is None:
            raise HTTPException(status_code=503, detail="Live chat bridge disabled")

        bridge = self._handoff_bridge

        async def event_source() -> AsyncIterator[bytes]:
            queue = bridge.subscribe(session_id)
            try:
                yield b": connected\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=30.0)
                    except TimeoutError:
                        yield b": ping\n\n"
                        continue

                    if event is None:
                        # Session unregistered — close the stream.
                        return

                    if isinstance(event, SurveyEvent):
                        yield b'event: survey\ndata: {"type": "survey"}\n\n'
                        continue

                    data = json.dumps(
                        {
                            "type": "agent_message",
                            "author_name": event.author_name,
                            "text": event.text,
                            "timestamp": event.timestamp.isoformat(),
                        }
                    )
                    yield f"event: agent_message\ndata: {data}\n\n".encode()
            finally:
                bridge.unsubscribe(session_id, queue)

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    async def voice_turn(
        self,
        session_id: str = Form(...),
        audio: UploadFile = File(...),  # noqa: B008  (FastAPI file injection)
        persona_phone: str | None = Form(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> Response:
        """Run a single voice turn. Returns MP3 audio with X-Reply-Text + X-Handoff-* headers.

        ``persona_phone``: the test console's persona (brief 6), allowlisted
        by the service exactly as for /chat/turn."""
        self._guard_session(session_id, x_api_key)
        audio_bytes = await audio.read()
        mime_type = audio.content_type or "audio/ogg"
        _log.info(
            "voice_turn_received",
            session_id=session_id,
            size_bytes=len(audio_bytes),
            mime_type=mime_type,
        )

        audio_reply, turn_result = await self.orchestrator.handle_voice_turn(
            session_id=session_id,
            audio_bytes=audio_bytes,
            audio_mime_type=mime_type,
            **({"persona_phone": persona_phone} if persona_phone else {}),
        )

        headers: dict[str, str] = {}
        if turn_result.reply:
            # HTTP headers are latin-1; URL-encode the unicode reply text
            headers["X-Reply-Text"] = quote(turn_result.reply, safe="")
        if turn_result.handoff is not None:
            headers["X-Handoff-Reason"] = turn_result.handoff.reason
            headers["X-Handoff-Urgency"] = turn_result.handoff.urgency
            headers["X-Handoff-Language"] = turn_result.handoff.language
            headers["X-Handoff-Live-Chat"] = "1" if turn_result.handoff.live_chat_available else "0"
            if turn_result.handoff.summary:
                headers["X-Handoff-Summary"] = quote(turn_result.handoff.summary, safe="")

        if turn_result.forwarded_to_agent:
            headers["X-Forwarded-To-Agent"] = "1"
        if turn_result.user_transcription:
            headers["X-User-Transcription"] = quote(turn_result.user_transcription, safe="")

        media_type = "audio/wav" if audio_reply[:4] == b"RIFF" else "audio/mpeg"
        return Response(content=audio_reply, media_type=media_type, headers=headers)

    def _phone_wss_url(self) -> str:
        base = self.orchestrator._settings.public_wss_base_url
        if not base:
            https = self.orchestrator._settings.twilio_webhook_base_url
            base = https.replace("https://", "wss://").replace("http://", "ws://")
        return f"{base.rstrip('/')}/voice/phone/stream"

    async def phone_incoming(self, request: Request) -> Response:
        """Twilio Voice webhook: bridge the call into a Media Stream.

        Package C Task 6 review fix (carried from Task 5): when recording
        is enabled and an announcement is configured, speak it via `<Say>`
        BEFORE `<Connect><Stream>` -- see `connect_stream_twiml`'s
        docstring for why this, not the in-session text hint, is the
        provably-sequenced disclosure. Any other combination (recording
        off, or on with no announcement configured -- which
        `_maybe_start_recording` already refuses to record without) passes
        `announcement=None`, which is byte-identical to before this existed.

        Review minor fix: also requires `twilio_webhook_base_url` to be
        set, mirroring `_maybe_start_recording`'s OWN gate exactly (no
        callback base -> it refuses to actually start recording at all).
        Without this, a tenant with recording enabled + an announcement
        configured but no callback base would have the caller TOLD the
        call is recorded while it is never actually recorded.
        """
        if self._ivr is not None:
            # Task 31: PHONE_DTMF_MENU_ENABLED -> the SOP menu first. None
            # (no base url / auth token) keeps today's bridge, logged.
            ivr_xml = self._ivr.entry_twiml()
            if ivr_xml is not None:
                return Response(content=ivr_xml, media_type="application/xml")
        caller = await self._verified_caller(request)
        caller_params = self._caller_params(caller)
        return Response(content=self._bridge_twiml(caller_params), media_type="application/xml")

    def _start_call_prefetch(self, call_sid: str, caller: tuple[str, str, str] | None) -> None:
        """2026-11-09: start the caller lookup + dealer list NOW, seconds
        before Twilio opens the stream, and note the arrival time for the
        call's timing log. Only ever called for a request whose Twilio
        signature verified (R6); a lookup only for a usable caller number."""
        service = self._caller_context_service
        on = self.orchestrator._settings.phone_caller_context_enabled and service is not None
        self._caller_prefetch.start(
            call_sid,
            caller[1] if caller else None,
            caller[2] if caller else None,
            service.lookup if on and service is not None else None,
            service.dealer_slugs if on and service is not None else None,
        )

    def _caller_params(self, caller: tuple[str, str, str] | None) -> dict[str, str] | None:
        if caller is None:
            return None
        call_sid, phone, source = caller
        return {
            "caller": phone,
            "caller_source": source,
            "caller_sig": sign_caller(
                self.orchestrator._settings.twilio_auth_token, call_sid, source, phone
            ),
        }

    async def _verified_caller(self, request: Request) -> tuple[str, str, str] | None:
        """2026-11-09 caller context: (CallSid, number, source) for a caller
        whose number we may trust, or None (= no `<Stream>` caller
        parameters, and the assistant asks for the number).

        Trust chain: Twilio's X-Twilio-Signature proves this POST (and its
        `From`/`callAs`) came from Twilio; the HMAC binds the number to this
        CallSid so the unauthenticated Media Streams websocket can tell it
        was minted here. No auth token / base URL / valid signature -> None.
        `callAs` (test-console persona) is honoured only for a browser call
        (`From` = `client:...`) with phone_web_call_as_enabled -- never for
        a PSTN call, whose number is the network's word.
        """
        settings = self.orchestrator._settings
        if not settings.phone_caller_context_enabled or self._caller_context_service is None:
            return None
        token = settings.twilio_auth_token
        base = settings.twilio_webhook_base_url
        if not token or not base:
            _log.warning("phone_caller_context_unverifiable_no_token_or_base")
            return None
        try:
            form = await request.form()
        except Exception as e:
            _log.warning("phone_caller_context_form_unreadable", error_type=type(e).__name__)
            return None
        params = {k: str(v) for k, v in form.items()}
        url = f"{base.rstrip('/')}/voice/phone/incoming"
        if not verify_twilio_signature(token, url, params, request.headers.get("X-Twilio-Signature")):
            _log.warning("phone_caller_context_signature_invalid")
            return None
        call_sid = params.get("CallSid", "").strip()
        if not call_sid:
            return None
        caller = self._caller_from_form(call_sid, params)
        # Signed by Twilio: start the call's prefetch (arrival time always,
        # the lookup only for a usable number).
        self._start_call_prefetch(call_sid, caller)
        return caller

    def _caller_from_form(
        self, call_sid: str, params: dict[str, str]
    ) -> tuple[str, str, str] | None:
        settings = self.orchestrator._settings
        raw_from = params.get("From", "")
        phone = usable_caller_id(raw_from)
        source = SOURCE_CALLER_ID
        if (
            phone is None
            and raw_from.strip().lower().startswith("client:")
            and settings.phone_web_call_as_enabled
        ):
            phone = normalise_mobile(params.get("callAs"))
            source = SOURCE_WEB_CALL_AS
            # Fix round 1: only allowlisted demo numbers. Any number at all
            # would make the console a lookup oracle (pick a number, hear its
            # owner's first name and car). Empty list = deny all.
            if phone is not None and phone not in parse_number_list(
                settings.phone_web_call_as_numbers
            ):
                _log.warning("phone_call_as_not_allowlisted", phone=mask(phone))
                phone = None
        if phone is None:
            return None
        _log.info("phone_caller_context_number", call_sid=call_sid, phone=mask(phone), source=source)
        return call_sid, phone, source

    def _bridge_twiml(self, parameters: dict[str, str] | None = None) -> str:
        """Today's inbound TwiML: optional recording notice, then the AI
        voice bridge. Also the IVR's route to the AI (RSA with no RSA line,
        and the "ai" non-RSA route) -- which passes no parameters."""
        settings = self.orchestrator._settings
        announcement = None
        if (
            settings.phone_recording_enabled
            and settings.phone_recording_announcement
            and settings.twilio_webhook_base_url
        ):
            announcement = settings.phone_recording_announcement
        if announcement and settings.phone_fast_start_enabled:
            # 2026-11-09 fast start: with the notice's audio cached, answer
            # with <Connect><Stream> at once and let phone_stream play the
            # notice while Gemini Live connects. Cold cache (first call after
            # a restart, TTS down) -> today's <Say>; warming starts here.
            self._announcement_audio.warm(announcement)
            if self._announcement_audio.get(announcement) is not None:
                announcement = None
                parameters = {**(parameters or {}), _NOTICE_PARAM: "stream"}
        return connect_stream_twiml(self._phone_wss_url(), announcement, parameters)

    async def _warm_phone_notice(self) -> None:
        """Startup: prime the notice audio when fast start would use it.
        Bounded and never raises -- a TTS outage must not stop the app from
        starting; calls then fall back to <Say> and warm the cache as before."""
        if self._notice_warm_started:
            return
        self._notice_warm_started = True
        settings = self.orchestrator._settings
        if not (
            settings.phone_fast_start_enabled
            and settings.phone_recording_enabled
            and settings.phone_recording_announcement
        ):
            return
        try:
            await asyncio.wait_for(
                self._announcement_audio.prime(settings.phone_recording_announcement),
                timeout=_NOTICE_PRIME_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            _log.warning("phone_announcement_prime_failed", error_type=type(exc).__name__)

    async def _caller_from_start(
        self, start_msg: dict[str, Any], prefetch: PrefetchEntry | None = None
    ) -> CallerContext | None:
        """Verify the signed caller parameter in the "start" frame and look
        the caller up (bounded inside the service). None = unknown caller.

        2026-11-09: the lookup started at /voice/phone/incoming (`prefetch`)
        is used when it is for the same verified number; otherwise this
        looks up itself, exactly as before. A web call-as caller starts in
        their test-console persona's language."""
        settings = self.orchestrator._settings
        service = self._caller_context_service
        if service is None or not settings.phone_caller_context_enabled:
            return None
        start = start_msg.get("start")
        if not isinstance(start, dict):
            return None
        custom = start.get("customParameters")
        if not isinstance(custom, dict):
            return None
        phone = str(custom.get("caller") or "")
        source = str(custom.get("caller_source") or "")
        call_sid = str(start.get("callSid") or "")
        if source not in SOURCES or not verify_caller(
            settings.twilio_auth_token, call_sid, source, phone, str(custom.get("caller_sig") or "")
        ):
            if phone:
                _log.warning("phone_caller_param_rejected", call_sid=call_sid, phone=mask(phone))
            return None
        ctx = await prefetch.caller(phone, source) if prefetch is not None else None
        if ctx is None:
            ctx = await service.lookup(phone, source)
        if source == SOURCE_WEB_CALL_AS and not ctx.language:
            from chatbot.features.demo.personas import persona_language  # noqa: PLC0415

            ctx.language = persona_language(phone)
        return ctx

    async def _dealer_slugs(self, prefetch: PrefetchEntry | None) -> list[str]:
        if prefetch is not None:
            slugs = await prefetch.dealer_slugs()
            if slugs is not None:
                return slugs
        service = self._caller_context_service
        return await service.dealer_slugs() if service is not None else []

    async def _play_notice(self, websocket: WebSocket, stream_sid: str, audio: bytes) -> float:
        """Send the cached PDPA notice to Twilio as media frames, then a mark
        Twilio echoes back once it has PLAYED (the bridge starts recording
        on that echo, never before). Returns the notice's length in s."""
        for i in range(0, len(audio), _NOTICE_FRAME_BYTES):
            chunk = audio[i : i + _NOTICE_FRAME_BYTES]
            await websocket.send_json(
                {
                    "event": "media",
                    "streamSid": stream_sid,
                    "media": {"payload": base64.b64encode(chunk).decode()},
                }
            )
        await websocket.send_json(
            {"event": "mark", "streamSid": stream_sid, "mark": {"name": _NOTICE_MARK}}
        )
        return len(audio) / 8000

    async def phone_token(self, request: Request) -> dict[str, str]:
        """Mint a Twilio Voice access token for the browser softphone.

        Unauthenticated by nature (a public SPA calls it), so it is hardened with
        defense-in-depth: an Origin allowlist (blocks cross-site browser abuse), a
        per-IP rate limit (bounds the billing blast radius), and a short token TTL
        (set in mint_voice_token). None is airtight alone; together they make
        leaked-token abuse low-value and self-limiting.
        """
        settings = self.orchestrator._settings
        origin = request.headers.get("origin")
        if origin not in settings.frontend_origins:
            _log.warning("phone_token_origin_rejected", origin=origin)
            raise HTTPException(status_code=403, detail="Origin not allowed")
        client_ip = request.client.host if request.client else "unknown"
        if not self._phone_token_limiter.allow(client_ip):
            _log.warning("phone_token_rate_limited", client_ip=client_ip)
            raise HTTPException(status_code=429, detail="Too many token requests")
        identity = "proton-web-caller"
        token = mint_voice_token(settings, identity)
        return {"token": token, "identity": identity}

    async def voice_tts(self, payload: TtsRequest) -> Response:
        """Synthesize text into speech audio."""
        _log.info("voice_tts_received", text_length=len(payload.text), language=payload.language)
        try:
            audio_bytes = await self.orchestrator._tts_port.synthesize(
                text=payload.text, language_code=payload.language
            )
            media_type = "audio/wav" if audio_bytes[:4] == b"RIFF" else "audio/mpeg"
            return Response(content=audio_bytes, media_type=media_type)
        except Exception as e:
            _log.error("voice_tts_synthesis_failed", error=str(e))
            raise HTTPException(status_code=500, detail="Voice synthesis failed") from e

    def _phone_knowledge_port(self, settings: Settings, app: Any = None) -> Any:
        """Select the phone bridge's knowledge port (roadmap P4).

        Default off (`phone_kb_merged_enabled=False`): keeps the orchestrator's
        port byte-identical to today. When enabled, uses the merged CRM FAQ +
        pgvector port (injected or attached to `app.state.phone_knowledge_port`
        in `main.py`), falling back to the orchestrator's port if absent.
        """
        if getattr(settings, "phone_kb_merged_enabled", False):
            merged = self._phone_knowledge_port_override or getattr(
                getattr(app, "state", None), "phone_knowledge_port", None
            )
            if merged is not None:
                return merged
        return self.orchestrator._knowledge_port

    async def phone_stream(self, websocket: WebSocket) -> None:  # noqa: PLR0912, PLR0915 -- call setup is one sequenced flow
        """WebSocket endpoint that Twilio Media Streams connects to.

        Opens a Gemini Live session, constructs a PhoneBridge, then:
        1. Reads the mandatory Twilio "start" event synchronously so stream_sid
           is guaranteed to be set before the pump begins forwarding audio frames.
        2. Runs two concurrent tasks: receiving remaining Twilio messages and
           pumping Gemini live events back to Twilio.
        3. On either task completing (pump exhausted or caller hung up), cancels
           the pending task and finalises the bridge.
        """
        await websocket.accept()
        settings = self.orchestrator._settings
        stream_started_at = time.monotonic()
        try:
            # The Twilio Media Streams protocol always sends a "start" event as
            # the very first message. Read it BEFORE opening the Gemini Live
            # session -- moved here for P8 task 5: which survey tool to offer
            # (submit_csat vs submit_nps) is decided from the call's own
            # CallSid, which only this "start" frame carries, and the tool
            # list has to be fixed at session-open time. This costs nothing:
            # Twilio's websocket is a separate connection from Gemini's, so
            # reading "start" first and opening Gemini second takes the same
            # wall-clock time as the previous order, just swapped -- bridge.
            # stream_sid is still set (via bridge.handle_twilio below) before
            # pump_task begins forwarding audio frames.
            start_msg = await _receive_start_frame(websocket)
            call_sid = _call_sid_from_start(start_msg)
            survey_custom = _custom_parameters(start_msg)
            if settings.phone_human_survey_enabled and is_survey_start(survey_custom):
                # Task 31: the caller is back from a human agent for the
                # survey only -- never the AI path below (phone/human_survey.py).
                await self._run_human_survey(websocket, start_msg, call_sid, survey_custom)
                return
            prefetch = self._caller_prefetch.take(call_sid)
            # 2026-11-09 fast start: play the PDPA notice FIRST, while the
            # lookup and the Gemini Live connect below run -- the caller hears
            # the notice instead of silence, and the assistant can greet the
            # moment it ends. Requested by the TwiML only when the audio was
            # cached at /incoming.
            start_info = start_msg.get("start") if isinstance(start_msg, dict) else None
            start_info = start_info if isinstance(start_info, dict) else {}
            custom = start_info.get("customParameters")
            notice_requested = isinstance(custom, dict) and custom.get(_NOTICE_PARAM) == "stream"
            notice_seconds: float | None = None
            notice_sent_at: float | None = None
            stream_sid = str(start_info.get("streamSid") or "")
            if notice_requested and stream_sid:
                audio = self._announcement_audio.get(settings.phone_recording_announcement)
                if audio:
                    notice_sent_at = time.monotonic()
                    notice_seconds = await self._play_notice(websocket, stream_sid, audio)
                else:
                    _log.warning("phone_announcement_audio_missing_no_recording", call_sid=call_sid)
            # A conversation-keyed decision, exactly like the WhatsApp/email
            # survey flow -- see should_survey_nps's docstring. A missing
            # CallSid (malformed frame) fails closed to CSAT, today's
            # behaviour, rather than risking a tool list Gemini never agreed
            # to at session-open time.
            nps_mode = (
                should_survey_nps(f"phone-{call_sid}", settings.nps_sample_rate)
                if call_sid
                else False
            )
            # Whole-branch review fix (Important 2): the transfer-aware handoff
            # paragraph is built ONLY when phone_handoff_enabled is on. Task 6
            # rewrote it unconditionally, but with the flag off -- every
            # deployed tenant today -- `_attempt_transfer` returns
            # "ticket_created" 100% of the time, so the bot would promise "Let
            # me try to get a specialist for you now..." and then immediately
            # retract it with "a live transfer was not possible right now". That
            # is a customer-visible behaviour change with all flags off, which
            # this package's own runbook certifies cannot happen. Off ->
            # byte-identical to the pre-package wording; on -> Task 6's wording,
            # which is only honest when a transfer can actually occur.
            if settings.phone_handoff_enabled:
                handoff_instruction = (
                    "issue, they ask for a human, or it is a complaint or sensitive matter: a live "
                    "transfer is not always possible, so BEFORE calling request_human_handoff say "
                    "something like 'Let me try to get a specialist for you now — if I can't connect "
                    "you right away, they'll call you back soon,' THEN call request_human_handoff "
                    "with a short reason and summary — once you call it you may be transferred "
                    "immediately and unable to say anything further on this call, so say that line "
                    "before calling the tool, never after. Then check the tool's status: if it is "
                    '"transferring", say nothing further — you may already be off the line. If it is '
                    '"ticket_created", tell the caller a live transfer was not possible right now '
                    "but a specialist has the details and will call them back. "
                )
            else:
                handoff_instruction = (
                    "issue, they ask for a human, or it is a complaint or sensitive matter, call "
                    "request_human_handoff with a short reason and summary, then tell the caller a "
                    "specialist will follow up. "
                )
            # P8 task 5: NPS replaces CSAT for a sampled call, never both --
            # exactly one closing question, and exactly one matching tool.
            if nps_mode:
                rating_instruction = (
                    "Do NOT ask for a rating mid-conversation. ONLY once the caller clearly signals "
                    "they are finished (e.g. 'no, that's all', 'nothing else', 'goodbye'), ask — "
                    "in the caller's language, never switching to English for it — "
                    f"'{NPS_QUESTION}' then STOP and wait — do not thank them, wrap up, or say anything "
                    "else until the caller replies with a number. Only after they say a number, "
                    "call submit_nps with it and then give a brief thank-you. Do NOT ask for a "
                    "rating if you handed off to a human. No markdown — this is spoken aloud."
                )
            else:
                rating_instruction = (
                    "Do NOT ask for a rating mid-conversation. ONLY once the caller clearly signals "
                    "they are finished (e.g. 'no, that's all', 'nothing else', 'goodbye'), ask — "
                    "in the caller's language, never switching to English for it — "
                    f"'{CSAT_QUESTION}' then STOP and wait — do not thank "
                    "them, wrap up, or say anything else until the caller replies with a number. "
                    "Only after they say a number, call submit_csat with it and then give a brief "
                    "thank-you. Do NOT ask for a rating if you handed off to a human. No markdown — "
                    "this is spoken aloud."
                )
            # 2026-11-09 caller context: who is calling, looked up BEFORE the
            # session opens because the instruction and tool list are fixed
            # there. Bounded inside the service (1.5 s default) and run
            # concurrently with the dealer-list fetch; any failure is just
            # "unknown caller". Flag off / no service -> empty paragraph, no
            # extra tools: byte-identical.
            caller_ctx: CallerContext | None = None
            dealer_slugs: list[str] = []
            caller_instruction = ""
            caller_tools: list[Any] = []
            caller_on = (
                settings.phone_caller_context_enabled
                and self._caller_context_service is not None
            )
            lookup_started = time.monotonic()
            if caller_on and self._caller_context_service is not None:
                caller_ctx, dealer_slugs = await asyncio.gather(
                    self._caller_from_start(start_msg, prefetch),
                    self._dealer_slugs(prefetch),
                )
                caller_instruction = build_caller_instruction(
                    caller_ctx,
                    lookup_tool=caller_ctx is None,
                    single_car_model=settings.phone_kb_single_car_model_enabled,
                    denial_tool=settings.phone_caller_id_denial_enabled,
                )
                caller_tools = [SAVE_CALLER_DETAILS_TOOL]
                if caller_ctx is None:
                    caller_tools.append(LOOKUP_CALLER_TOOL)
                if settings.phone_caller_id_denial_enabled:
                    # Also with no caller ID: a number the caller tells and
                    # lookup_caller matches can be denied too.
                    caller_tools.append(DENY_CALLER_IDENTITY_TOOL)
            lookup_ms = _ms(time.monotonic() - lookup_started)
            # 2026-11-09 language: start in the caller's known language (web
            # call-as persona / stored contact language / the tenant's Live
            # language), then never drift -- see build_language_instruction.
            start_language = (
                caller_ctx.start_language if caller_ctx is not None else ""
            ) or settings.gemini_live_language
            voice_locale = resolve_voice_locale(
                settings.voice_locale_profile,
                tts_style_override=settings.gemini_tts_style_prompt,
                phone_accent_override=settings.phone_accent_instruction,
            )
            accent_instruction = (
                f"{voice_locale.phone_accent_instruction} "
                if voice_locale is not None and voice_locale.phone_accent_instruction
                else ""
            )
            system_instruction = (
                "You are Proton's friendly phone support agent. Answer spoken questions "
                "concisely and naturally. "
                + build_language_instruction(start_language)
                + accent_instruction
                + "Use the kb_search tool to ground answers in the "
                "Proton knowledge base before giving facts. "
                + (_KB_FILLER_INSTRUCTION if settings.phone_kb_filler_enabled else "")
                + caller_instruction
                + _HANDOFF_GUARDRAILS
                + "If you cannot resolve the caller's "
                + handoff_instruction
                + "After you answer, ask if there is anything else you can "
                "help with, and keep helping across as many questions as the caller has. "
                + rating_instruction
            )
            survey_tool = SUBMIT_NPS_TOOL if nps_mode else SUBMIT_CSAT_TOOL
            live_started = time.monotonic()
            async with self._live_session_factory(
                settings,
                system_instruction,
                [KB_SEARCH_TOOL, REQUEST_HANDOFF_TOOL, survey_tool, *caller_tools],
            ) as live:
                timing: dict[str, Any] = {
                    "incoming_to_stream_ms": (
                        _ms(stream_started_at - prefetch.incoming_at)
                        if prefetch is not None
                        else None
                    ),
                    "lookup_ms": lookup_ms,
                    "live_connect_ms": _ms(time.monotonic() - live_started),
                    "prefetched": prefetch is not None,
                    "notice": (
                        "stream"
                        if notice_seconds is not None
                        else ("missing" if notice_requested else "twiml_or_none")
                    ),
                }
                outbound_ambience = (
                    RoomAmbienceProcessor(
                        8000,
                        er_level=settings.voice_ambience_er_level,
                        tail_level=settings.voice_ambience_tail_level,
                        tail_decay=settings.voice_ambience_tail_decay,
                        headset_warmth=settings.voice_ambience_headset_warmth,
                    )
                    if settings.voice_ambience_enabled
                    else None
                )
                bridge = PhoneBridge(
                    live,
                    self._phone_knowledge_port(settings, getattr(websocket, "app", None)),
                    self.orchestrator._conversation_log_port,
                    websocket.send_json,
                    settings,
                    softphone_registry=self._softphone_registry,
                    presence_fetcher=self._presence_fetcher,
                    call_queue=self._call_queue,
                    caller_service=self._caller_context_service if caller_on else None,
                    caller_context=caller_ctx,
                    dealer_slugs=dealer_slugs,
                    announcement_mark=_NOTICE_MARK if notice_requested else None,
                    announcement_seconds=notice_seconds or 0.0,
                    announcement_sent_at=notice_sent_at,
                    timing=timing,
                    stream_started_at=stream_started_at,
                    greeting_prompt=(
                        _greeting_prompt_for(caller_ctx, caller_on=caller_on)
                        if settings.phone_fast_start_enabled
                        else None
                    ),
                    outbound_ambience=outbound_ambience,
                )
                if notice_requested and notice_seconds is None:
                    # Asked to play the notice over the stream but had no
                    # audio: fail CLOSED -- no recording on this call.
                    await bridge.announcement_watchdog_expired()

                # Feed the "start" frame read above so bridge.stream_sid is set
                # before pump_task begins forwarding audio frames — avoiding a
                # race between the two concurrent tasks.
                await bridge.handle_twilio(start_msg)
                # Fast start: the assistant greets first -- once, only if the
                # caller has not spoken, and (R40) not over the notice: with
                # one playing it greets at Twilio's mark echo (or watchdog).
                await bridge.greet_when_ready()

                async def from_twilio() -> None:
                    while True:
                        raw = await websocket.receive_text()
                        await bridge.handle_twilio(json.loads(raw))

                twilio_task = asyncio.create_task(from_twilio())
                pump_task = asyncio.create_task(bridge.pump())
                done, pending = await asyncio.wait(
                    {pump_task, twilio_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                # Retrieve the completed task's exception so it isn't lost: a normal
                # caller hangup surfaces as WebSocketDisconnect (expected, ignore);
                # anything else is a real error worth logging.
                for t in done:
                    if not t.cancelled():
                        exc = t.exception()
                        if exc is not None and not isinstance(exc, WebSocketDisconnect):
                            _log.error("phone_stream_task_error", error=str(exc))
                await bridge.finalize()
        except WebSocketDisconnect:
            pass
        except Exception as e:
            _log.error("phone_stream_failed", error=str(e))

    async def _run_human_survey(
        self,
        websocket: WebSocket,
        start_msg: dict[str, Any],
        call_sid: str | None,
        custom: dict[str, Any],
    ) -> None:
        """Task 31: the survey-only stream (see phone/human_survey.py).

        Refuses -- no Gemini session, nothing recorded -- a stream whose
        parameters were not signed by `_human_survey_twiml` for this CallSid,
        or were signed too long ago (replay). The answering agent is looked up
        (Twilio) while the question is asked.

        Fix 1: `HUMAN_SURVEY_MAX_SECONDS` caps everything the caller hears --
        the Gemini connect, the question and the session -- and the stream is
        closed (with no TwiML verb after `<Connect>`, that hangs the call up)
        the moment it ends, on every path. Only then is the agent lookup
        awaited and the score written, on the conversation the signed
        parameters name, so a slow Chatwoot never holds the caller on dead
        air. Never raises."""
        settings = self.orchestrator._settings
        conversation_id = str(custom.get(SURVEY_CONVERSATION_PARAM) or "")
        dial_call_sid = str(custom.get(SURVEY_DIAL_PARAM) or "")
        if not call_sid or not verify_survey(
            settings.twilio_auth_token,
            call_sid,
            conversation_id,
            dial_call_sid,
            str(custom.get(SURVEY_TS_PARAM) or ""),
            str(custom.get(SURVEY_SIG_PARAM) or ""),
        ):
            _log.warning("phone_human_survey_param_rejected", call_sid=call_sid)
            with contextlib.suppress(Exception):
                await websocket.close()
            return
        # The same per-call decision the AI path makes: NPS for a sampled call.
        nps_mode = should_survey_nps(f"phone-{call_sid}", settings.nps_sample_rate)
        agent_task = asyncio.create_task(self._survey_answering_agent(call_sid, dial_call_sid))
        session: HumanSurveySession | None = None
        capped = False
        loop = asyncio.get_running_loop()
        # Read at call time (module attribute), so a test can shrink it.
        deadline = loop.time() + human_survey_module.HUMAN_SURVEY_MAX_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                async with self._live_session_factory(
                    settings,
                    survey_instruction(nps_mode, settings.gemini_live_language),
                    [SUBMIT_NPS_TOOL if nps_mode else SUBMIT_CSAT_TOOL],
                ) as live:
                    # The session's own cap (and its goodbye nudge) is what is
                    # left of the budget once Gemini is connected.
                    session = HumanSurveySession(
                        live,
                        websocket.send_json,
                        nps_mode=nps_mode,
                        max_seconds=max(0.0, deadline - loop.time()),
                    )
                    await session.handle_twilio(start_msg)

                    async def receive() -> dict[str, Any]:
                        raw = json.loads(await websocket.receive_text())
                        return raw if isinstance(raw, dict) else {}

                    await session.run(receive)
        except TimeoutError:
            capped = True
            _log.info("phone_human_survey_capped", call_sid=call_sid)
        except Exception as e:
            _log.error("phone_human_survey_failed", call_sid=call_sid, error=str(e))
        finally:
            # Release the caller FIRST: everything below is bookkeeping.
            with contextlib.suppress(Exception):
                await websocket.close()
        agent_id = await agent_task
        score = session.score if session is not None else None
        _log.info(
            "phone_human_survey_ended",
            call_sid=call_sid,
            nps=nps_mode,
            rated=score is not None,
            timed_out=capped or bool(session and session.timed_out),
            agent_known=agent_id is not None,
        )
        if score is not None:
            try:
                await asyncio.wait_for(
                    record_human_survey(
                        self.orchestrator._conversation_log_port,
                        conversation_id,
                        score,
                        nps_mode=nps_mode,
                        agent_id=agent_id,
                    ),
                    timeout=_HUMAN_SURVEY_RECORD_TIMEOUT_SECONDS,
                )
            except Exception as e:
                _log.error("phone_human_survey_record_failed", call_sid=call_sid, error=str(e))

    async def _survey_answering_agent(self, call_sid: str, dial_call_sid: str) -> int | None:
        """The agent who answered the human leg (its `client:agent_<id>`), or
        None: softphone off, no leg sid, a PSTN leg, or a failed lookup (the
        score is then stamped unattributed). The same lookup ACW uses,
        bounded; never raises."""
        if not self.orchestrator._settings.phone_agent_softphone_enabled or not dial_call_sid:
            return None
        try:
            return await asyncio.wait_for(
                self._answering_agent_id(dial_call_sid),
                timeout=_HUMAN_SURVEY_LOOKUP_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.warning("phone_human_survey_agent_lookup_failed", call_sid=call_sid, error=str(e))
            return None

    async def phone_recording_status_webhook(
        self, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        """Twilio's recording-status callback (Package C Task 5).

        Review fix (Important 3): unlike ``/webhooks/twilio-whatsapp`` --
        which is only reachable in the first place on a tenant that has
        WhatsApp configured -- this route is registered on EVERY tenant
        regardless of whether phone recording is even turned on, so it
        needs its own gate: 404 when ``phone_recording_enabled`` is off (the
        feature doesn't exist for this tenant), and a hard 401 refusal, not
        the WhatsApp webhook's "skip verification" fallback, when no
        ``twilio_auth_token`` is configured -- an unauthenticated POST here
        can (via C1/C2 below) write an attacker-supplied ``RecordingUrl``
        onto -- or create -- a conversation, which is a materially higher-
        value target than an unauthenticated WhatsApp message.

        Otherwise authenticated exactly like ``/webhooks/twilio-whatsapp``:
        Twilio signs the form-encoded POST with X-Twilio-Signature over the
        exact PUBLIC url it posted to, verified against
        ``twilio_webhook_base_url`` when configured (a tunnelled dev
        environment sees a different local url than what Twilio signed).

        Twilio calls this endpoint more than once per recording with
        DIFFERENT payload shapes by ``RecordingStatus``
        (``in-progress`` fires as soon as recording starts, with no URL yet;
        ``completed`` is the only status that carries a usable
        RecordingUrl/RecordingDuration; ``failed``/``absent`` never will).
        Only ``completed`` is acted on -- everything else is logged and
        ignored rather than assumed to have the same shape.

        The ticket is resolved via ``find_conversation_ticket`` (review fix,
        Critical 2) keyed on the SAME ``phone-<CallSid>`` session id the
        bridge uses everywhere else -- deliberately NOT ``ensure_
        conversation_ticket``: this callback can fire well after the call
        (and the PhoneBridge instance) is gone -- on a restarted or
        different process than the one that handled the call, where the
        adapter's in-process cache is empty -- and by then finalize() may
        already have RESOLVED the conversation, which ``ensure_
        conversation_ticket``'s active-only reuse check would not find,
        creating a brand-new, empty conversation instead. ``find_
        conversation_ticket`` never creates: a call with no resolvable
        ticket (missing CallSid, or genuinely nothing found) is logged and
        ignored rather than risking a write to -- or creation of -- the
        wrong conversation.

        Idempotency: ``set_call_recording`` is a merge-safe custom-attribute
        SET, not an append (see ports.py's docstring), so a retried callback
        delivery for the same recording overwrites the same three keys with
        the same values -- it cannot attach the recording twice.
        """
        settings = self.orchestrator._settings
        if not settings.phone_recording_enabled:
            raise HTTPException(status_code=404, detail="Not found")

        token = settings.twilio_auth_token
        if not token:
            _log.warning("phone_recording_status_no_auth_token_configured")
            raise HTTPException(status_code=401, detail="Recording status webhook not configured")

        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        base = settings.twilio_webhook_base_url
        verify_url = (
            f"{base.rstrip('/')}/webhooks/phone/recording-status" if base else str(request.url)
        )
        signature = request.headers.get("X-Twilio-Signature")
        if not verify_twilio_signature(token, verify_url, params, signature):
            _log.warning("phone_recording_status_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        call_sid = params.get("CallSid", "").strip()
        status = params.get("RecordingStatus", "")
        if not call_sid:
            _log.warning("phone_recording_status_missing_call_sid")
            return Response(status_code=200)

        if status != "completed":
            _log.info("phone_recording_status_ignored", call_sid=call_sid, status=status)
            return Response(status_code=200)

        session_id = f"phone-{call_sid}"
        port = self.orchestrator._conversation_log_port
        try:
            ticket_id = await port.find_conversation_ticket(session_id)
        except Exception as e:
            _log.error(
                "phone_recording_status_ticket_resolve_failed", call_sid=call_sid, error=str(e)
            )
            return Response(status_code=200)
        if ticket_id is None:
            # ERROR, not WARNING (whole-branch review, Important 10): this is
            # a permanently lost recording attachment, not a notice. We
            # answer 200 (Twilio will not retry usefully -- the conversation
            # is not going to appear later), so this log line is the ONLY
            # trace that a customer's recording exists in Twilio with
            # nothing in the CRM pointing at it. The Settings validator now
            # makes the common cause (recording on, ticket-at-call-start
            # off) unreachable, so reaching here at all means something
            # else went wrong and deserves an alert.
            _log.error("phone_recording_status_unknown_call", call_sid=call_sid)
            return Response(status_code=200)

        try:
            await port.set_call_recording(
                ticket_id,
                recording_sid=params.get("RecordingSid", ""),
                recording_duration=params.get("RecordingDuration", ""),
                recording_url=params.get("RecordingUrl", ""),
            )
        except Exception as e:
            _log.error("phone_recording_status_write_failed", call_sid=call_sid, error=str(e))

        await sync_call_to_chatwoot(
            port,
            call_sid=call_sid,
            ticket_id=ticket_id,
            direction="incoming",
            status="completed",
            duration_seconds=parse_duration_seconds(params.get("RecordingDuration")),
            meta={
                "recording_sid": params.get("RecordingSid", ""),
                "to_number": settings.twilio_phone_number,
            },
        )

        # Post-call transcription of the finished recording. QUEUED, never
        # awaited: downloading the audio and running it through the model takes
        # far longer than Twilio's ~15 s webhook budget, and Starlette runs
        # background tasks only after this response has been sent, so it can
        # neither delay nor change the 200 above. This is the only way the
        # HUMAN agent's half of the call reaches the CRM -- the live transcript
        # stops the moment <Connect><Stream> is replaced by <Dial>.
        if settings.phone_recording_transcription_enabled or settings.phone_recording_archive_enabled:
            background_tasks.add_task(
                process_recording,
                settings,
                port,
                ticket_id,
                params.get("RecordingUrl", ""),
                call_sid,
                recording_sid=params.get("RecordingSid", ""),
            )
        return Response(status_code=200)

    async def phone_dial_status_webhook(
        self, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        """Twilio's `<Dial action>` callback (Package C Task 6): fires once
        the transferred leg of a live call ends, however it ended. This is
        the TwiML response Twilio runs NEXT on the same, still-live call --
        unlike ``phone_recording_status_webhook``, the body must always be
        valid TwiML, never a bare 200.

        Every ``DialCallStatus`` outcome the design doc's §5.3 calls out is
        handled explicitly -- silently dropping the caller is the worst
        outcome and is exactly what an untested implementation does:

        - ``"completed"``: a human genuinely took the call and it ran its
          course. No CRM write here -- ``PhoneBridge.finalize()`` already
          flipped the ticket to ``open`` with the handoff note the moment
          the transfer was dialled (redirecting the call ends the Media
          Stream, which is what drives finalize()); nothing further is
          knowable here about how the human resolved it. TwiML: hang up.
          P6 task 5: this is also the one place a completed call can enter
          After-Call-Work, via the optional ``acw_controller`` collaborator
          (``None`` by default, wired only once a later wave passes one in).
          Resolving which agent goes into ACW reuses ``find_conversation_
          ticket`` exactly like the branch below, then reads the resulting
          conversation's current Chatwoot assignee -- see ``acw.py``'s
          module docstring for why that, not a guess, is the only reliable
          answer here. It is **dispatched as a FastAPI background task, not
          awaited** (review-final I1): the chain behind it is up to six
          sequential Chatwoot/Firestore calls, three of them on a 10 s
          timeout, and Twilio's webhook budget is about 15 s -- awaiting it
          made a degraded Chatwoot answer this callback in 25-35 s, at which
          point Twilio abandons it and falls back to its own error handling
          on a call that is still up. Starlette runs background tasks after
          the response has been sent, so ACW entry can neither delay nor
          change the TwiML. It stays entirely best-effort besides: any
          failure (no controller wired, no ticket found, no assignee,
          ``acw_enabled`` off, a Chatwoot error) is logged and swallowed
          inside ``_enter_acw_best_effort``.
        - ``"no-answer"`` / ``"busy"`` / ``"failed"`` / anything else
          (e.g. Twilio's ``"canceled"``): nobody actually took the call.
          Resolve the ticket via ``find_conversation_ticket`` -- which,
          same as the recording-status callback, NEVER creates one: this
          can fire well after the websocket/PhoneBridge that handled the
          call is gone -- post an apology comment with status ``"open"``,
          and add an ``unanswered_handoff`` tag so the case is visibly
          owed a callback. TwiML: apologise (bilingual), then hang up.

        Authenticated exactly like ``/webhooks/phone/recording-status``:
        Twilio's ``X-Twilio-Signature`` over the exact public URL it posted
        to, refused (401) rather than skipped when no ``twilio_auth_token``
        is configured. Unlike that endpoint, THIS route is only registered
        at all when ``phone_handoff_enabled`` is on (see ``__init__``) --
        there is no in-handler 404 gate to duplicate.

        Idempotency: a redelivered callback for the same outcome must not
        post a second unanswered-handoff note or re-flip the status --
        gated on ``has_ticket_tag``, since ``add_ticket_tag`` (GET-then-
        union) is already idempotent and doubles as the "already handled"
        marker; see the comment at the write site below.
        """
        settings = self.orchestrator._settings
        token = settings.twilio_auth_token
        if not token:
            _log.warning("phone_dial_status_no_auth_token_configured")
            raise HTTPException(status_code=401, detail="Dial status webhook not configured")

        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        base = settings.twilio_webhook_base_url
        # Task 8: built from `request.url.path`, NOT a hardcoded
        # "/webhooks/phone/dial-status" suffix. `phone_dial_status_fanout_
        # webhook`'s "completed"/"nobody available" branches delegate here
        # with the SAME `request` object they were called with -- one whose
        # real, Twilio-signed path is `/webhooks/phone/dial-status/fanout`.
        # A hardcoded stage-1 suffix would reconstruct the WRONG url for
        # that delegated call, fail the signature check, answer 401, and
        # drop a caller who is still on the line -- the exact trap this
        # package's two-stage design exists to avoid. Reading the actual
        # request path keeps both call sites correct without duplicating
        # this whole verify-then-dispatch block. (Final review I3: the fan-out
        # handler now calls `_dial_status_response` directly after its own
        # verification, so it no longer comes through here; reading the
        # real path stays the safe default.)
        verify_url = f"{base.rstrip('/')}{request.url.path}" if base else str(request.url)
        signature = request.headers.get("X-Twilio-Signature")
        if not verify_twilio_signature(token, verify_url, params, signature):
            _log.warning("phone_dial_status_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")
        return await self._dial_status_response(params, background_tasks)

    async def _dial_status_response(  # noqa: PLR0912 -- one branch per documented dial outcome
        self,
        params: dict[str, str],
        background_tasks: BackgroundTasks,
        *,
        hold_checked: bool = False,
    ) -> Response:
        """The body of `phone_dial_status_webhook` once the signature passed.
        Also the fan-out stage's delegation target (its own signature already
        verified). `hold_checked=True` means the caller already ran the
        FIX-15 hold check and got None (final review I3), so it is not run a
        second time inside the same Twilio webhook budget."""
        settings = self.orchestrator._settings
        call_sid = params.get("CallSid", "").strip()
        status = params.get("DialCallStatus", "")
        if not call_sid:
            _log.warning("phone_dial_status_missing_call_sid")
            return Response(content=_DIAL_HANGUP_TWIML, media_type="application/xml")

        # Task 30: a call to the RSA line's number is flagged on its visit
        # (After the response; fail-open; no-op without a visit or RSA numbers).
        if self._rsa_call(params):
            background_tasks.add_task(self._stamp_queue_rsa, call_sid)

        # FIX-16: record the handoff outcome (canceled == caller hung up before
        # any agent answered). Background + fail-open: never delays the TwiML.
        # FIX-15: the agent pressed Hold/Transfer, which moved their leg into a
        # conference and ended this <Dial>. The caller goes to hold media (or
        # the room) instead of hanging up. Checked after the abandon record
        # (the call WAS answered) and before ACW (the agent is still on it;
        # ACW happens at the conference leave event instead).
        if hold_checked:
            if self._abandon_store is not None:
                background_tasks.add_task(self._record_dial_outcome, call_sid, status)
            held = None
        else:
            held = await self._record_outcome_then_hold_check(call_sid, status, background_tasks)
        if held is not None:
            # Call queue: FIX-15 Hold redirects the agent leg, which posts THIS
            # `completed` while the call is held -- an agent DID answer. Close
            # the visit as answered here (bounded, fail-open, no-op without a
            # visit): FIX-15 then replaces the queue's status callback, so
            # nothing else would close it and the stale rule would count an
            # answered call as abandoned.
            if status == "completed" and self._call_queue is not None:
                await self._close_queue_visit(
                    call_sid,
                    "answered",
                    self._queue_pick_up_time(call_sid, params.get("DialCallDuration")),
                )
                background_tasks.add_task(
                    self._record_queue_talk, call_sid, params, datetime.now(UTC)
                )
            return held

        if status == "completed":
            _log.info("phone_dial_status_completed", call_sid=call_sid)
            # P6 task 5 + review-final I1: best-effort ACW entry, QUEUED here
            # and executed by Starlette only after this response has been
            # sent. It was previously `await`ed -- the `Response` object was
            # constructed on the line above, which made the code *look* like
            # the TwiML was already decided, but a construction is not a
            # send: the await still sat in front of it, so up to six
            # sequential Chatwoot/Firestore calls (three on a 10 s timeout)
            # ran inside Twilio's ~15 s webhook budget on a still-live call.
            # A background task cannot delay the response and cannot change
            # it, which is the property this branch actually needs.
            # `settings.acw_enabled` is checked here too (not just inside the
            # controller) so that with the flag off, call-end handling
            # queues nothing and makes zero extra calls -- not even a
            # `find_conversation_ticket` lookup.
            if self._acw_controller is not None and settings.acw_enabled:
                background_tasks.add_task(
                    self._enter_acw_best_effort, call_sid, params.get("DialCallSid") or None
                )
            # FIX-78: the caller's call really ends here (TwiML: hang up), so
            # this -- not the AI bridge's finalize(), which runs when we
            # redirect the caller to the agent -- is where "[Call ended]" goes.
            # Background, after the response, like ACW; a held call (FIX-15)
            # returned above and gets its note from the caller-status callback.
            if settings.phone_transcript_live_enabled:
                background_tasks.add_task(
                    post_call_ended_note,
                    settings,
                    self.orchestrator._conversation_log_port,
                    call_sid,
                )
            # Call queue: a completed dial means an agent took the call, so
            # the open queue visit (if any) ends as answered. AWAITED inline,
            # not a background task: the queue status callback closes inline,
            # and if it landed first an answered call would be recorded as
            # abandoned (first closer wins). Bounded by
            # _QUEUE_CLOSE_TIMEOUT_SECONDS and fail-open, so it can never
            # cost the TwiML more than that; no-op when no visit exists.
            if self._call_queue is not None:
                await self._close_queue_visit(
                    call_sid,
                    "answered",
                    self._queue_pick_up_time(call_sid, params.get("DialCallDuration")),
                )
                # Task 30: talk time / who answered, a separate conditional
                # update AFTER the close (close keeps first-closer-wins). A
                # background task: its Twilio agent lookup must never sit in
                # front of the TwiML.
                background_tasks.add_task(
                    self._record_queue_talk, call_sid, params, datetime.now(UTC)
                )
            # Task 31: with the flag on, a caller still on the line after the
            # agent hung up is reconnected for the survey instead. Flag off ->
            # no lookup at all, today's hang-up.
            if settings.phone_human_survey_enabled:
                survey = await self._human_survey_twiml(call_sid, params)
                if survey is not None:
                    return Response(content=survey, media_type="application/xml")
            return Response(content=_DIAL_HANGUP_TWIML, media_type="application/xml")

        _log.info("phone_dial_status_unanswered", call_sid=call_sid, status=status)
        # B-IVR-08 / FIX-60: with the call queue on, an unanswered dial holds
        # the caller with the busy prompt and keeps ringing instead of
        # apologising. None (flag off, no store, out of hours, the visit is
        # already closed, ...) = today's apology below, unchanged.
        if settings.phone_queue_enabled and self._call_queue is not None:
            queued = await self._queue_after_unanswered(call_sid, status, params, background_tasks)
            if queued is not None:
                return Response(content=queued, media_type="application/xml")
        await self._mark_unanswered_handoff(call_sid, status, params)
        return Response(
            content=fallback_twiml(
                [
                    (_UNANSWERED_HANDOFF_APOLOGY_EN, "en-US", GOOGLE_VOICE_EN_US),
                    (_UNANSWERED_HANDOFF_APOLOGY_MS, "ms-MY", GOOGLE_VOICE_MS_MY),
                ]
            ),
            media_type="application/xml",
        )

    async def _mark_unanswered_handoff(
        self, call_sid: str, status: str, params: dict[str, str]
    ) -> None:
        """The unanswered branch's CRM write: an `[Handoff unanswered]` note
        (status `open`) and the `unanswered_handoff` tag, so the case is
        visibly owed a callback. Moved out of `phone_dial_status_webhook`
        unchanged so the queue's timeout path can reuse it. Never raises."""
        session_id = f"phone-{call_sid}"
        port = self.orchestrator._conversation_log_port
        try:
            ticket_id = await self._find_call_ticket(session_id, params)
        except Exception as e:
            _log.error("phone_dial_status_ticket_resolve_failed", call_sid=call_sid, error=str(e))
            ticket_id = None
        if ticket_id is None:
            # ERROR, not WARNING (whole-branch review, Important 10): an
            # owed `unanswered_handoff` tag is silently dropped here -- the
            # caller was promised a callback and nothing in the CRM records
            # that. Same reasoning as the recording-status callback above.
            _log.error("phone_dial_status_unknown_call", call_sid=call_sid)
        else:
            # Review fix (Important 3): Twilio may redeliver this callback
            # (retry on a non-2xx, or a genuine duplicate). append_
            # conversation_comment is an APPEND, not the merge-set shape
            # the sibling recording-status callback relies on for its own
            # idempotency -- a naive retry would post a second "[Handoff
            # unanswered]" note and re-flip the status on every redelivery.
            # add_ticket_tag itself is already idempotent (GET-then-union),
            # so it doubles as the "have we already recorded this outcome"
            # marker: skip the comment (and the status flip that rides
            # along with it) once the tag is already present. A read
            # failure here fails to False (assume not yet handled), so at
            # worst a redelivery during a Chatwoot outage duplicates the
            # note -- never silently drops the very first delivery.
            try:
                already_handled = await port.has_ticket_tag(ticket_id, "unanswered_handoff")
            except Exception as e:
                _log.error("phone_dial_status_tag_check_failed", call_sid=call_sid, error=str(e))
                already_handled = False
            try:
                if not already_handled:
                    await port.append_conversation_comment(
                        ticket_id, f"[Handoff unanswered -- {status or 'unknown'}]", status="open"
                    )
                await port.add_ticket_tag(ticket_id, "unanswered_handoff")
            except Exception as e:
                _log.error(
                    "phone_dial_status_ticket_update_failed", call_sid=call_sid, error=str(e)
                )

    async def _record_outcome_then_hold_check(
        self, call_sid: str, status: str, background_tasks: BackgroundTasks
    ) -> Response | None:
        """Stage-1 dial-status preamble: queue the FIX-16 abandon record, then
        return the FIX-15 hold/conference TwiML if this call has a session."""
        if self._abandon_store is not None:
            background_tasks.add_task(self._record_dial_outcome, call_sid, status)
        held = await self._hold_transfer_twiml(call_sid)
        return None if held is None else Response(content=held, media_type="application/xml")

    async def _hold_transfer_twiml(self, call_sid: str) -> str | None:
        """FIX-15 hook. None (flag off, no session, or any failure) = carry on
        exactly as before."""
        if self._hold_transfer is None or not call_sid:
            return None
        try:
            # Bounded: this sits in front of TwiML for a live caller, so a slow
            # Firestore read must fail open, not eat Twilio's webhook budget.
            return await asyncio.wait_for(
                self._hold_transfer.caller_twiml_after_dial(call_sid),
                timeout=_HOLD_HOOK_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.error("phone_hold_transfer_dial_hook_failed", call_sid=call_sid, error=str(e))
            return None

    async def _human_survey_twiml(self, call_sid: str, params: dict[str, str]) -> str | None:
        """Task 31: the survey TwiML for a `completed` dial, or None (= hang up
        as today). Called only with phone_human_survey_enabled on.

        None unless the caller is still connected (`CallStatus` in-progress:
        Twilio sends `completed` when the caller hung up first), the call's
        conversation is found, and the AI did not already survey this call
        (`AI_SURVEYED_TAG`). The lookups sit in front of a live caller's
        TwiML, so they are bounded together and any failure is a None."""
        settings = self.orchestrator._settings
        if params.get("CallStatus", "") != "in-progress":
            _log.info("phone_human_survey_skipped", call_sid=call_sid, reason="caller_gone")
            return None
        if not settings.twilio_auth_token or not (
            settings.public_wss_base_url or settings.twilio_webhook_base_url
        ):
            _log.warning("phone_human_survey_skipped", call_sid=call_sid, reason="unconfigured")
            return None
        try:
            ticket_id, ai_surveyed = await asyncio.wait_for(
                self._survey_conversation(call_sid, params),
                timeout=_HUMAN_SURVEY_LOOKUP_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.warning("phone_human_survey_lookup_failed", call_sid=call_sid, error=str(e))
            return None
        if ticket_id is None:
            _log.info("phone_human_survey_skipped", call_sid=call_sid, reason="no_conversation")
            return None
        if ai_surveyed:
            _log.info("phone_human_survey_skipped", call_sid=call_sid, reason="ai_surveyed")
            return None
        _log.info("phone_human_survey_started", call_sid=call_sid)
        return human_survey_twiml(
            self._phone_wss_url(),
            settings.twilio_auth_token,
            call_sid,
            ticket_id,
            params.get("DialCallSid", "").strip(),
        )

    async def _survey_conversation(
        self, call_sid: str, params: dict[str, str]
    ) -> tuple[str | None, bool]:
        """(the call's conversation, whether the AI already surveyed it).
        Never creates a conversation."""
        ticket_id = await self._find_call_ticket(f"phone-{call_sid}", params)
        if ticket_id is None:
            return None, False
        port = self.orchestrator._conversation_log_port
        return ticket_id, await port.has_ticket_tag(ticket_id, AI_SURVEYED_TAG)

    async def phone_queue_status_webhook(
        self, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        """Twilio's call status callback for a caller in the queue. A terminal
        status (`completed`/`canceled`/`busy`/`failed`/`no-answer`) on a visit
        that is still open means the caller hung up while waiting, so it is
        closed as abandoned. A visit already closed (answered, voicemail, ...)
        is left untouched -- `close` returns False. Authenticated exactly like
        `/webhooks/phone/dial-status` (signature over the public URL, no
        query string; 401 when unsigned or no token is configured). Always
        answers valid TwiML.

        Final review I1: the abandoned close is NOT done inline. When the
        caller hangs up after an agent answered, this callback and the
        `<Dial action>` (which closes the visit as answered) race; the first
        closer wins. So this answers `<Response/>` at once and a background
        task closes the visit as abandoned `_QUEUE_ABANDON_DEFER_SECONDS`
        later -- a no-op when the answered close landed meanwhile."""
        settings = self.orchestrator._settings
        token = settings.twilio_auth_token
        if not token:
            _log.warning("phone_queue_status_no_auth_token_configured")
            raise HTTPException(status_code=401, detail="Queue status webhook not configured")
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        base = settings.twilio_webhook_base_url
        verify_url = f"{base.rstrip('/')}{request.url.path}" if base else str(request.url)
        signature = request.headers.get("X-Twilio-Signature")
        if not verify_twilio_signature(token, verify_url, params, signature):
            _log.warning("phone_queue_status_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")
        call_sid = params.get("CallSid", "").strip()
        status = params.get("CallStatus", "")
        if call_sid and status in _QUEUE_TERMINAL_STATUSES:
            background_tasks.add_task(self._close_abandoned_after_defer, call_sid)
        return Response(content=_QUEUE_STATUS_TWIML, media_type="application/xml")

    async def _close_abandoned_after_defer(self, call_sid: str) -> None:
        """I1's deferred close (a background task; never raises): wait, then
        close as abandoned only if the visit is still open -- `close` is a
        conditional UPDATE, so an answered close that arrived meanwhile wins.
        The abandon time is the hang-up time, not the end of the wait."""
        hung_up_at = datetime.now(UTC)
        await asyncio.sleep(_QUEUE_ABANDON_DEFER_SECONDS)
        await self._close_queue_visit(call_sid, "abandoned", hung_up_at)

    @staticmethod
    def _queue_pick_up_time(call_sid: str, raw_duration: str | None) -> datetime:
        """When the agent picked up: now minus the dialed leg's talk time
        (`DialCallDuration`). The dial-status callback fires when the dial
        ENDS, so closing at "now" would count talk time as queue wait. A
        missing, non-numeric or negative duration falls back to now."""
        now = datetime.now(UTC)
        try:
            duration = int(str(raw_duration).strip())
            if duration < 0:
                raise ValueError
        except (TypeError, ValueError):
            _log.info("call_queue_answer_time_estimated", call_sid=call_sid)
            return now
        return now - timedelta(seconds=duration)

    async def _close_queue_visit(
        self, call_sid: str, outcome: str, at: datetime | None = None
    ) -> None:
        if self._call_queue is None:
            return
        try:
            await asyncio.wait_for(
                self._call_queue.close(call_sid, outcome, at),  # type: ignore[arg-type]
                timeout=_QUEUE_CLOSE_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.warning("phone_queue_close_failed", call_sid=call_sid, error=str(e))

    async def _record_queue_talk(
        self, call_sid: str, params: dict[str, str], at: datetime | None = None
    ) -> None:
        """Task 30: `DialCallDuration` -> talk_seconds, pick-up time ->
        answered_at, `at` (the callback's arrival) -> hangup_at, and the
        answering agent (softphone flag on, a `client:` leg). Run as a
        BACKGROUND task after the TwiML (the agent lookup is a Twilio round
        trip). A failed or slow lookup only costs the agent id: the talk time
        is still written. Bounded and fail-open: never raises."""
        if self._call_queue is None:
            return
        try:
            raw = str(params.get("DialCallDuration") or "").strip()
            talk = int(raw) if raw.isdigit() else None
            now = at or datetime.now(UTC)
            agent_id = None
            if self.orchestrator._settings.phone_agent_softphone_enabled:
                try:
                    agent_id = await asyncio.wait_for(
                        self._answering_agent_id(params.get("DialCallSid") or None),
                        timeout=_QUEUE_CLOSE_TIMEOUT_SECONDS,
                    )
                except Exception as e:
                    _log.warning(
                        "phone_queue_agent_lookup_failed", call_sid=call_sid, error=str(e)
                    )
            await asyncio.wait_for(
                self._call_queue.record_talk(
                    call_sid,
                    talk_seconds=talk,
                    answered_at=self._queue_pick_up_time(call_sid, raw),
                    hangup_at=now,
                    agent_id=agent_id,
                ),
                timeout=_QUEUE_CLOSE_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.warning("phone_queue_record_talk_failed", call_sid=call_sid, error=str(e))

    def _rsa_call(self, params: dict[str, str]) -> bool:
        """Task 30: did this call come in on the RSA line's number?"""
        return self._call_queue is not None and called_is_rsa(
            self.orchestrator._settings.phone_rsa_numbers, params.get("To") or params.get("Called")
        )

    async def _stamp_queue_rsa(self, call_sid: str) -> None:
        if self._call_queue is None:
            return
        try:
            await asyncio.wait_for(
                self._call_queue.stamp_rsa(call_sid), timeout=_QUEUE_CLOSE_TIMEOUT_SECONDS
            )
        except Exception as e:
            _log.warning("phone_queue_stamp_rsa_failed", call_sid=call_sid, error=str(e))

    # --- call queue loop (B-IVR-08 / FIX-60) --------------------------------
    #
    # The loop, all on the caller's own live leg:
    #   first handoff ring -> visit opened + status callback (final review
    #     C1: entered_at = ring start, so a first-ring answer is offered and
    #     answered with its real wait; bridge dial, or the fan-out stage)
    #   unanswered dial -> visit open -> hold lap (no visit yet: enter one)
    #   hold lap <Redirect> -> /webhooks/phone/queue/retry
    #   retry -> ring everyone available (action = FINAL dial-status), or
    #            another hold lap when nobody is (an urgent visit: the RSA
    #            line at once, I2), or END after the max wait
    #   that ring unanswered -> dial-status -> visit still open -> hold lap
    # Every path that ENDS the loop closes the visit before returning TwiML
    # (`timeout`); `answered` is closed by dial-status `completed`, and
    # `abandoned` by the status callback when the caller hangs up (deferred,
    # I1, so a simultaneous answered close wins).

    def _queue_url(self, path: str) -> str:
        base = self.orchestrator._settings.twilio_webhook_base_url
        return f"{base.rstrip('/')}{path}" if base else ""

    async def _queue_bounded(
        self,
        coro: Any,
        default: Any,
        event: str,
        call_sid: str,
        cap: float = _QUEUE_LOOKUP_TIMEOUT_SECONDS,
    ) -> Any:
        """Await one queue-path dependency under a cap (the lookup cap for
        CRM/Twilio calls, the shorter store cap for queue-store reads and
        writes); any failure or timeout is logged and answered with
        `default` (fail open)."""
        try:
            return await asyncio.wait_for(coro, timeout=cap)
        except Exception as e:
            _log.warning(event, call_sid=call_sid, error=str(e) or type(e).__name__)
            return default

    async def _queue_visit(self, call_sid: str) -> Any:
        if self._call_queue is None:
            return None
        return await self._queue_bounded(
            self._call_queue.get(call_sid),
            None,
            "phone_queue_get_failed",
            call_sid,
            _QUEUE_CLOSE_TIMEOUT_SECONDS,
        )

    async def _conversation_is_urgent(self, call_sid: str, params: dict[str, str]) -> bool:
        """Conversation priority == "urgent" (the handoff note raises it for
        breakdown/safety calls). False on any miss: a port without
        `get_conversation`, no conversation found, or a failed read."""
        getter = getattr(self.orchestrator._conversation_log_port, "get_conversation", None)
        if getter is None:
            return False
        ticket_id = await self._find_call_ticket(f"phone-{call_sid}", params)
        if ticket_id is None:
            return False
        conv = await getter(ticket_id)
        return isinstance(conv, dict) and str(conv.get("priority") or "").lower() == "urgent"

    async def _queue_after_unanswered(  # noqa: PLR0911 -- one return per documented queue decision
        self,
        call_sid: str,
        status: str,
        params: dict[str, str],
        background_tasks: BackgroundTasks,
    ) -> str | None:
        """The unanswered dial-status branch with the queue on. Returns the
        TwiML to answer with, or None for today's apology path.

        - A visit is still OPEN: the call is already offered -- either one
          of the queue's own rings, or (final review C1) the handoff's FIRST
          ring, whose visit opened when it started ringing -- so the loop
          goes on (another hold lap), or ends as `timeout` once the max wait
          has passed.
        - The visit is CLOSED (e.g. the RSA dial after a timeout rang out):
          None, so the caller gets today's apology and never a second lap.
        - No visit yet: enter the queue when within business hours OR the
          conversation is urgent (urgent calls queue at any hour; their
          timeout dials the RSA line), then hold. A `canceled` dial (the
          caller hung up while it rang) never starts a visit.
        - Task 4, out of hours with `phone_after_hours_enabled` +
          `phone_voicemail_ingest_enabled`: a non-urgent caller (or an urgent
          one with `phone_rsa_after_hours_bypass` off) hears the after-hours
          message and leaves a voicemail INSTEAD of entering the queue -- no
          visit is created (never offered to agents, so neither offered nor
          abandoned); a visit that already exists (re-entry, or a lost read)
          is closed as `voicemail`. The hours read below is the one Task 3
          already makes, so this adds no lookup; it fails open (in hours).
          No language is known on this path, so the message starts in English.
          Final review I6: the case still gets the `[Handoff unanswered]`
          note + `unanswered_handoff` tag (after the response), so a caller
          who hangs up without leaving a voicemail is still owed a callback.

        The queue entry itself (visit + status callback) runs after the
        response, as a background task: the hold lap lasts
        `phone_queue_hold_seconds` before the retry needs the visit (and the
        retry enters a missing one itself), so it need not sit in front of
        the TwiML -- that keeps the fan-out stage's delegation well inside
        Twilio's budget (final review I3).
        """
        settings = self.orchestrator._settings
        retry_url = self._queue_url(_QUEUE_RETRY_PATH)
        if not retry_url or self._call_queue is None:
            return None
        visit = await self._queue_visit(call_sid)
        if visit is not None:
            if visit.outcome is not None:
                return None
            waited = (datetime.now(UTC) - visit.entered_at).total_seconds()
            if waited >= settings.phone_queue_max_wait_seconds:
                return await self._end_queue_loop(call_sid, visit, params, background_tasks)
            if visit.attempts == 0 and status not in _QUEUE_NO_ENTRY_STATUSES:
                # Re-review of the final fix wave: a visit still at its FIRST
                # ring (C1 opened it when the handoff started ringing) has not
                # had the entry decision yet -- AgentClientResolver rings
                # agents with no hours gate, so this can be an out-of-hours
                # call. The SAME decision as a call with no visit; an ending
                # closes the visit to match (after the response).
                urgent, held, ending = await self._queue_entry_decision(
                    call_sid, params, urgent_floor=visit.urgent, need_hold_session=False
                )
                if ending is not None:
                    return self._queue_entry_ending(
                        call_sid, params, ending, background_tasks, close_skipped=True
                    )
            _log.info("phone_queue_ring_unanswered", call_sid=call_sid, status=status)
            return queue_hold_twiml(settings, retry_url)
        if status in _QUEUE_NO_ENTRY_STATUSES:
            return None
        urgent, held, ending = await self._queue_entry_decision(call_sid, params)
        if ending is not None:
            return self._queue_entry_ending(call_sid, params, ending, background_tasks)
        background_tasks.add_task(
            self._enter_queue,
            call_sid,
            urgent=bool(urgent),
            hold_session=bool(held),
            called=params.get("To") or params.get("Called"),
        )
        return queue_hold_twiml(settings, retry_url)

    async def _queue_entry_decision(
        self,
        call_sid: str,
        params: dict[str, str],
        *,
        urgent_floor: bool = False,
        need_hold_session: bool = True,
    ) -> tuple[bool, bool, str | None]:
        """The queue's entry decision, shared by a call with no visit yet and
        a visit still at its first ring. Returns `(urgent, hold_session,
        ending)`; `ending` is None (queue / keep looping), the after-hours
        TwiML (out of hours, Task 4 after-hours flags on), or "" (out of hours
        and not urgent, nothing to say: today's apology path). Hours, priority
        and the hold-session read run concurrently, each bounded; the hours
        read fails open (in hours). `urgent_floor` keeps an urgent first-ring
        visit urgent even when the conversation's priority is not written yet."""
        settings = self.orchestrator._settings
        port = self.orchestrator._conversation_log_port
        lookups: list[Any] = [
            self._queue_bounded(
                within_business_hours(settings, port), True, "phone_queue_hours_failed", call_sid
            ),
            self._queue_bounded(
                self._conversation_is_urgent(call_sid, params),
                False,
                "phone_queue_priority_failed",
                call_sid,
            ),
        ]
        if need_hold_session:
            lookups.append(self._caller_has_hold_session(call_sid))
        results = await asyncio.gather(*lookups)
        in_hours = bool(results[0])
        urgent = bool(results[1]) or urgent_floor
        held = bool(results[2]) if need_hold_session else False
        if not in_hours:
            after_hours = self._ai_path_after_hours_twiml(urgent)
            if after_hours is not None:
                return urgent, held, after_hours
        if not (in_hours or urgent):
            return urgent, held, ""
        return urgent, held, None

    def _queue_entry_ending(
        self,
        call_sid: str,
        params: dict[str, str],
        ending: str,
        background_tasks: BackgroundTasks,
        *,
        close_skipped: bool = False,
    ) -> str | None:
        """Act on an entry decision that ends the call instead of queueing.
        The after-hours TwiML closes any visit as `voicemail` and (I6) leaves
        the callback marker; "" is today's out-of-hours apology (None back to
        the caller, which writes the marker itself), and with `close_skipped`
        a first-ring visit is closed `timeout` to match. Every close runs
        after the response (bounded, fail-open, a no-op without a visit)."""
        if ending:
            background_tasks.add_task(self._close_queue_visit, call_sid, "voicemail")
            _log.info("phone_queue_after_hours_voicemail", call_sid=call_sid)
            background_tasks.add_task(
                self._mark_unanswered_handoff, call_sid, "after_hours", params
            )
            return ending
        if close_skipped:
            background_tasks.add_task(self._close_queue_visit, call_sid, "timeout")
        _log.info("phone_queue_skipped_out_of_hours", call_sid=call_sid)
        return None

    async def _open_first_ring_visit(
        self, call_sid: str, params: dict[str, str], ring_started_at: datetime
    ) -> None:
        """Final review C1, the fan-out stage's share: open the visit at the
        ring's start when the handoff's first ring did not already open one
        (normally the bridge opens it when it dials stage 1, so this is a
        read and nothing else). A background task, never in front of the
        TwiML; never raises (every step is bounded and fail-open)."""
        if self._call_queue is None:
            return
        try:
            if await self._queue_visit(call_sid) is not None:
                return
            urgent = await self._queue_bounded(
                self._conversation_is_urgent(call_sid, params),
                False,
                "phone_queue_priority_failed",
                call_sid,
            )
            await self._enter_queue(
                call_sid,
                urgent=bool(urgent),
                now=ring_started_at,
                called=params.get("To") or params.get("Called"),
            )
        except Exception as e:  # pragma: no cover -- every step above fails open
            _log.warning("phone_queue_first_ring_open_failed", call_sid=call_sid, error=str(e))

    async def _enter_queue(
        self,
        call_sid: str,
        *,
        urgent: bool,
        hold_session: bool | None = None,
        now: datetime | None = None,
        called: str | None = None,
    ) -> None:
        """Open the visit and point the caller leg's status callback at
        `/webhooks/phone/queue/status` (hang-up while waiting = abandoned).
        Both bounded and fail-open; run concurrently to keep the caller's
        silence short. `now` is the visit's `entered_at` (default: now) --
        the ring's start when the visit opens at the first ring (C1).

        The callback is NOT set when the caller leg has a live FIX-15
        hold/transfer session (`hold_session`, looked up here when the caller
        has not already): that session's own caller-status callback stays."""
        if self._call_queue is None:
            return
        status_url = self._queue_url(_QUEUE_STATUS_PATH)
        if hold_session is None:
            hold_session = await self._caller_has_hold_session(call_sid)
        if status_url and hold_session:
            # FIX-15 already watches this caller leg with its own status
            # callback; replacing it would strand held agents on a hang-up.
            # The visit's abandonment then falls back to the store's stale
            # rule (open past max wait + grace = abandoned).
            _log.info("call_queue_status_callback_kept_hold_transfer", call_sid=call_sid)
            status_url = ""
        # Task 30: working hours at entry (the same check the entry decision
        # uses, fail-open = in hours) and whether this is the RSA line.
        in_hours = await self._queue_bounded(
            within_business_hours(
                self.orchestrator._settings, self.orchestrator._conversation_log_port
            ),
            True,
            "phone_queue_entry_hours_failed",
            call_sid,
        )
        is_rsa = called_is_rsa(self.orchestrator._settings.phone_rsa_numbers, called)
        calls: list[Any] = [
            self._queue_bounded(
                self._call_queue.enter(
                    call_sid,
                    urgent=urgent,
                    now=now,
                    in_working_hours=bool(in_hours),
                    is_rsa=is_rsa,
                ),
                None,
                "phone_queue_enter_failed",
                call_sid,
                _QUEUE_CLOSE_TIMEOUT_SECONDS,
            )
        ]
        if self._call_control is not None and status_url:
            calls.append(
                self._queue_bounded(
                    self._call_control.set_status_callback(call_sid, status_url),
                    False,
                    "phone_queue_status_callback_failed",
                    call_sid,
                )
            )
        await asyncio.gather(*calls)
        _log.info("phone_queue_entered", call_sid=call_sid, urgent=urgent)

    async def _caller_has_hold_session(self, call_sid: str) -> bool:
        """Whether the caller leg has a live FIX-15 hold/transfer session
        (`HoldTransferController.has_session`, one session-store read).
        False when hold/transfer is off, the hook has no such method, or the
        read fails/times out."""
        checker = getattr(self._hold_transfer, "has_session", None)
        if checker is None:
            return False
        return bool(
            await self._queue_bounded(
                checker(call_sid), False, "phone_queue_hold_session_check_failed", call_sid
            )
        )

    def _ai_path_after_hours_twiml(self, urgent: bool) -> str | None:
        """Task 4: the after-hours message + voicemail for an out-of-hours
        caller at the queue's entry, or None to keep today's behaviour (see
        `ai_path_after_hours_twiml`). Also None when the voicemail
        `<Record action>` route is not served by this app."""
        if not self._voicemail_route_registered():
            return None
        settings = self.orchestrator._settings
        return ai_path_after_hours_twiml(settings, ivr_base_url(settings), "en", urgent)

    def _voicemail_route_registered(self) -> bool:
        """Whether this app serves the voicemail `<Record action>` route.
        Keyed on the route itself, not on which flag or object registered it:
        the DTMF menu's IvrRoutes, or (menu off) Task 4's voicemail-only
        registration."""
        return any(
            getattr(route, "path", None) == ivr.PATH_VOICEMAIL for route in self.router.routes
        )

    async def _end_queue_loop(
        self,
        call_sid: str,
        visit: Any | None,
        params: dict[str, str],
        background_tasks: BackgroundTasks,
        *,
        close: bool = True,
    ) -> str:
        """The max wait has passed (or, final review I2, an urgent caller's
        retry found nobody available): end the loop, closing the visit first
        (unless it is already closed -- a redelivery). The close runs after
        the response (a background task, bounded and fail-open), so it never
        sits in front of the TwiML; the next callback for this call comes a
        ring or a recording later, long after it landed. In order:

        1. an urgent visit with `phone_ivr_rsa_number` set dials the RSA
           line, closed as `timeout` (action = the final dial-status route;
           its unanswered outcome lands on this now-closed visit and gets
           today's apology);
        2. voicemail (`phone_voicemail_ingest_enabled`), reason `no_answer`,
           closed as `voicemail` -- only when `/voice/phone/ivr/voicemail`
           (the `<Record action>`) is actually served by this app; otherwise
           the recording would post to a 404 and Twilio would play its
           application error to a caller who just left a message;
        3. today's apology, closed as `timeout`, with the case tagged `unanswered_handoff` after
           the response (a background task, so the CRM writes cannot delay
           the TwiML).
        """
        settings = self.orchestrator._settings
        urgent = bool(getattr(visit, "urgent", False))
        _log.info("phone_queue_timeout", call_sid=call_sid, urgent=urgent)
        rsa = settings.phone_ivr_rsa_number.strip()
        action_url = self._dial_status_action_url()
        if urgent and rsa and action_url:
            if close:
                background_tasks.add_task(self._close_queue_visit, call_sid, "timeout")
            return dial_twiml(
                HandoffTarget(kind="pstn", value=rsa),
                action_url,
                settings.phone_handoff_timeout_seconds,
                settings.phone_handoff_caller_id.strip(),
            )
        base = self._queue_url("")
        if settings.phone_voicemail_ingest_enabled and base and self._voicemail_route_registered():
            # Recorded as `voicemail` (not `timeout`): the report's "Sent to
            # voicemail" figure counts exactly these.
            if close:
                background_tasks.add_task(self._close_queue_visit, call_sid, "voicemail")
            return ivr.voicemail_twiml(settings, base, "en", "unselected", "no_answer")
        if close:
            background_tasks.add_task(self._close_queue_visit, call_sid, "timeout")
        background_tasks.add_task(self._mark_unanswered_handoff, call_sid, "queue_timeout", params)
        return fallback_twiml(
            [
                (_UNANSWERED_HANDOFF_APOLOGY_EN, "en-US", GOOGLE_VOICE_EN_US),
                (_UNANSWERED_HANDOFF_APOLOGY_MS, "ms-MY", GOOGLE_VOICE_MS_MY),
            ]
        )

    async def phone_queue_retry_webhook(
        self, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        """The hold lap's `<Redirect>` (B-IVR-08 / FIX-60): one retry round.

        1. `bump_attempt` (debounced, so a Twilio redelivery is not a round);
        2. past `phone_queue_max_wait_seconds` -> close as `timeout` and end
           the loop (RSA line / voicemail / apology, see `_end_queue_loop`);
        3. otherwise ring every available agent of the conversation's inbox
           (Task 1 rule, via `_fanout_identities(ticket_id=...)`) with the
           FINAL dial-status route as `action` and the fan-out ring timeout;
        4. nobody available -> another hold lap.

        A store that cannot persist (attempt count stays 0) ends the loop
        rather than holding the caller forever with an elapsed time that
        never grows. Authenticated like the status callback; always answers
        valid TwiML on the live call.
        """
        settings = self.orchestrator._settings
        token = settings.twilio_auth_token
        if not token:
            _log.warning("phone_queue_retry_no_auth_token_configured")
            raise HTTPException(status_code=401, detail="Queue retry webhook not configured")
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        base = settings.twilio_webhook_base_url
        verify_url = f"{base.rstrip('/')}{request.url.path}" if base else str(request.url)
        if not verify_twilio_signature(
            token, verify_url, params, request.headers.get("X-Twilio-Signature")
        ):
            _log.warning("phone_queue_retry_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")
        twiml = await self._queue_retry_twiml(params, background_tasks)
        return Response(content=twiml, media_type="application/xml")

    async def _queue_retry_twiml(  # noqa: PLR0911 -- one return per documented loop step
        self, params: dict[str, str], background_tasks: BackgroundTasks
    ) -> str:
        settings = self.orchestrator._settings
        call_sid = params.get("CallSid", "").strip()
        if not call_sid or self._call_queue is None:
            _log.warning("phone_queue_retry_missing_call_sid")
            return _DIAL_HANGUP_TWIML
        visit = await self._queue_visit(call_sid)
        if visit is None:
            # Normally entered before the first hold lap; enter now (idempotent)
            # so a lost first write still gets a bounded wait.
            visit = await self._queue_bounded(
                self._call_queue.enter(call_sid, urgent=False),
                None,
                "phone_queue_enter_failed",
                call_sid,
                _QUEUE_CLOSE_TIMEOUT_SECONDS,
            )
        if visit is not None and visit.outcome is not None:
            # A redelivered retry after the loop already ended: answer the
            # same ending again without a second close; a call that was
            # answered or abandoned has nothing left to say.
            if visit.outcome in ("timeout", "voicemail"):
                return await self._end_queue_loop(
                    call_sid, visit, params, background_tasks, close=False
                )
            return _DIAL_HANGUP_TWIML
        attempts = await self._queue_bounded(
            self._call_queue.bump_attempt(call_sid),
            0,
            "phone_queue_bump_failed",
            call_sid,
            _QUEUE_CLOSE_TIMEOUT_SECONDS,
        )
        if visit is None or not attempts:
            _log.error("phone_queue_store_unavailable_ending_loop", call_sid=call_sid)
            return await self._end_queue_loop(call_sid, None, params, background_tasks, close=False)
        waited = (datetime.now(UTC) - visit.entered_at).total_seconds()
        if waited >= settings.phone_queue_max_wait_seconds:
            return await self._end_queue_loop(call_sid, visit, params, background_tasks)
        retry_url = self._queue_url(_QUEUE_RETRY_PATH)
        action_url = self._dial_status_action_url()
        ticket_id = await self._queue_bounded(
            self._find_call_ticket(f"phone-{call_sid}", params),
            None,
            "phone_queue_ticket_lookup_failed",
            call_sid,
        )
        identities = await self._queue_bounded(
            self._fanout_identities(ticket_id=ticket_id),
            [],
            "phone_queue_fanout_lookup_failed",
            call_sid,
        )
        if identities and action_url:
            _log.info(
                "phone_queue_ringing", call_sid=call_sid, attempt=attempts, agents=len(identities)
            )
            return fanout_twiml(
                identities,
                action_url,
                settings.phone_fanout_ring_timeout_seconds,
                {"conversation_id": ticket_id} if ticket_id else None,
            )
        if (
            not identities
            and visit.urgent
            and action_url
            and settings.phone_ivr_rsa_number.strip()
        ):
            # Final review I2 (§8.1.6 RSA 24/7): an urgent caller with nobody
            # available (e.g. at night) goes to the RSA line now rather than
            # holding for the whole max wait -- the same ending, and the same
            # `timeout` close, as the max-wait RSA path.
            _log.info("phone_queue_urgent_nobody_available_rsa", call_sid=call_sid)
            return await self._end_queue_loop(call_sid, visit, params, background_tasks)
        _log.info("phone_queue_nobody_available", call_sid=call_sid, attempt=attempts)
        return queue_hold_twiml(settings, retry_url)

    async def _record_dial_outcome(self, call_sid: str, status: str) -> None:
        try:
            await self._abandon_store.record(call_sid, status)
        except Exception as e:
            _log.warning("phone_abandon_record_failed", call_sid=call_sid, error=str(e))

    async def _enter_acw_best_effort(self, call_sid: str, dial_call_sid: str | None = None) -> None:
        """P6 task 5: resolve the call's conversation and hand it to
        ``ACWController`` -- the only place that decides which agent (if
        any) enters After-Call-Work.

        Called only from ``phone_dial_status_webhook``'s ``"completed"``
        branch, and only as a FastAPI **background task** -- Starlette runs
        it after that branch's TwiML has been sent, so nothing in here can
        delay or alter the response Twilio is already running on the still-
        live call (review-final I1; awaiting it put this whole chain inside
        Twilio's ~15 s webhook budget).

        Every exception is still caught and logged, never re-raised, and that
        is not redundant with being a background task: an exception escaping
        a Starlette background task propagates through the remaining ASGI
        middleware stack after the response, which would turn a Chatwoot blip
        into a noisy unhandled error rather than the one log line it is.

        The ACW timeout does **not** depend on this task running promptly, or
        at all. It is derived from the presence event's own timestamp on every
        read (``acw.py``'s ``expire_if_due``), never from an in-process
        sleeper, so deferring the *entry* by a moment cannot trap an agent
        out of routing -- the worst case of this task being lost entirely (a
        process killed between the response and the task) is that the agent
        is simply never put into wrap-up, which is exactly what ``acw_enabled
        = false`` does.

        Resolves the ticket via ``find_conversation_ticket`` -- same helper
        and reasoning as the unanswered branch below: this can run well
        after the call (and the ``PhoneBridge`` that handled it) is gone,
        on a different process, and must never create a conversation.
        ``find_conversation_ticket`` returning ``None`` (no ticket ever
        existed, or it can't be found) is a normal, silent skip here, not
        an error -- unlike the unanswered branch, there is no promised
        callback riding on this lookup succeeding.

        Task 10: **prefers the agent who actually answered** over the
        conversation's assignee. Before stage-2 fan-out these were the same
        person often enough for the assignee to be a fair proxy; fan-out
        deliberately rings agents who are NOT the assignee, so using it
        unconditionally would put the wrong person into wrap-up and leave
        the one actually on the call routable. ``dial_call_sid`` is Twilio's
        ``DialCallSid`` -- the winning `<Dial>` leg -- and is looked up via
        ``_answering_agent_id``; ``None`` from that helper (a PSTN leg
        answered, no child SID was sent, or the Twilio lookup failed) falls
        back to today's assignee-based ``start_after_call``.
        """
        if self._acw_controller is None:
            return
        session_id = f"phone-{call_sid}"
        port = self.orchestrator._conversation_log_port
        try:
            ticket_id = await port.find_conversation_ticket(session_id)
        except Exception as e:
            _log.error(
                "phone_dial_status_acw_ticket_resolve_failed", call_sid=call_sid, error=str(e)
            )
            return
        if ticket_id is None:
            _log.info("phone_dial_status_acw_no_ticket", call_sid=call_sid)
            return
        try:
            conversation_id = int(ticket_id)
        except (TypeError, ValueError):
            _log.error(
                "phone_dial_status_acw_non_numeric_ticket", call_sid=call_sid, ticket_id=ticket_id
            )
            return
        # Whole-branch review fix (Important 5): a "who answered" lookup is
        # only ever possible when the softphone is on -- a PSTN <Dial>'s `to`
        # never starts with `client:`, so `_answering_agent_id` can only ever
        # return None on a flag-off tenant anyway. Gating it here means a
        # flag-off tenant makes NO extra Twilio `calls().fetch()` per
        # completed handoff -- flag off must stay byte-identical to today.
        answering_agent_id = (
            await self._answering_agent_id(dial_call_sid)
            if self.orchestrator._settings.phone_agent_softphone_enabled
            else None
        )
        try:
            if answering_agent_id is not None:
                await self._acw_controller.enter(answering_agent_id)
            else:
                # No better answer than today's: a PSTN leg answered (no
                # Chatwoot agent behind it), Twilio sent no child SID, or the
                # lookup failed.
                await self._acw_controller.start_after_call(conversation_id)
        except Exception as e:
            _log.error("phone_dial_status_acw_failed", call_sid=call_sid, error=str(e))

    async def _answering_agent_id(self, dial_call_sid: str | None) -> int | None:
        """Map a winning `<Dial>` leg to a Chatwoot user id, or None.

        None is the ordinary answer on the PSTN fallback path -- a phone
        number is not an agent -- so callers must treat it as "fall back",
        never as an error.
        """
        if not dial_call_sid or self._call_control is None:
            return None
        to = await self._call_control.fetch_call_to(dial_call_sid)
        if not to or not to.startswith("client:"):
            return None
        return agent_id_from_identity(to[len("client:") :])

    def _dial_status_action_url(self) -> str:
        """Mirrors ``PhoneBridge._dial_status_action_url`` -- the URL the
        fan-out `<Dial>`'s own `action` posts to next. Empty string when
        unconfigured, same convention as every other action-url builder in
        this package (the caller must not dial with a blank action)."""
        base = self.orchestrator._settings.twilio_webhook_base_url
        if not base:
            return ""
        return f"{base.rstrip('/')}/webhooks/phone/dial-status"

    async def _fanout_identities(
        self, exclude_agent_id: int | None = None, ticket_id: str | None = None
    ) -> list[str]:
        """Agents to ring in stage 2: registered softphone AND `online` in
        Chatwoot.

        `busy` and `offline` are excluded deliberately -- `busy` in Chatwoot
        means already on something, and ringing them would interrupt one
        customer to serve another.

        Capped at `phone_fanout_max_agents` because Twilio rejects a `<Dial>`
        with more than 10 nouns, and a TwiML error here drops a live call. The
        cap is LOGGED when it bites: silently truncating would read as "we rang
        everyone" when we did not.

        Whole-branch review fix (Important 6): `exclude_agent_id` -- normally
        the stage-1 assignee -- is dropped from the eligible set. Without it,
        an agent who just declined (or let stage 1 ring out) gets rung again
        immediately in stage 2, which is both a bad experience for them and
        exactly what ``docs/testing/agent-softphone-verification.md``
        scenario E asserts must not happen.

        ``ticket_id`` (the conversation being rung for) lets
        ``routing_inbox_membership_enabled`` drop agents who cannot open that
        conversation's inbox; without it, no inbox filter applies.
        """
        settings = self.orchestrator._settings
        if self._softphone_registry is None or self._presence_fetcher is None:
            return []
        try:
            registered = await self._softphone_registry.registered_ids()
            agents = await self._presence_fetcher.fetch_agents()
            if ticket_id and settings.routing_inbox_membership_enabled:
                inbox_id = await self._presence_fetcher.fetch_conversation_inbox_id(ticket_id)
                agents = await self._presence_fetcher.filter_agents_for_inbox(agents, inbox_id)
        except Exception as e:
            _log.error("phone_fanout_lookup_failed", error=str(e))
            return []
        eligible = sorted(
            a.id
            for a in agents
            if a.id in registered
            and a.availability_status == "online"
            and a.id != exclude_agent_id
        )
        cap = settings.phone_fanout_max_agents
        if len(eligible) > cap:
            _log.warning(
                "phone_fanout_capped", eligible=len(eligible), cap=cap, dropped=eligible[cap:]
            )
            eligible = eligible[:cap]
        return [agent_identity(i) for i in eligible]

    async def _find_call_ticket(self, session_id: str, params: dict[str, str]) -> str | None:
        """find_conversation_ticket, plus (caller context on) the caller's
        number from Twilio's `From`, so a call attached to an EXISTING
        customer's contact is still found after a restart. Flag off or no
        usable number -> the exact previous call."""
        port = self.orchestrator._conversation_log_port
        phone = (
            usable_caller_id(params.get("From"))
            if self.orchestrator._settings.phone_caller_context_enabled
            else None
        )
        if phone:
            return await port.find_conversation_ticket(session_id, phone=phone)
        return await port.find_conversation_ticket(session_id)

    async def _fanout_context(
        self, call_sid: str, params: dict[str, str] | None = None
    ) -> tuple[str | None, int | None]:
        """Resolve the two pieces of state the fan-out handler needs but
        does not have -- the bridge that handled this call is long gone by
        the time Twilio posts here, so this is a fresh lookup, not a read of
        in-memory state, same as ``_answering_agent_id`` above.

        Returns ``(ticket_id, assignee_agent_id)``, either or both ``None``
        on any failure or "nothing found" -- fail-open, same convention as
        every other lookup in this handler: a caller on a still-live call
        must never be dropped because a CRM read came back empty or raised.

        Whole-branch review fix (Important 2 + 6): ``ticket_id`` feeds the
        `<Parameter conversation_id>` a fanned-out agent's browser needs to
        show "who is calling" before they accept (stage 1 already does
        this; stage 2 was the one case that needed it most, since a
        fanned-out agent is by construction not the assignee and has no
        prior context). ``assignee_agent_id`` is who stage 1 just rang, fed
        to ``_fanout_identities`` so stage 2 does not ring them again.
        """
        session_id = f"phone-{call_sid}"
        port = self.orchestrator._conversation_log_port
        try:
            ticket_id = await self._find_call_ticket(session_id, params or {})
            if ticket_id is None:
                return None, None
            assignee = await port.get_conversation_assignee(ticket_id)
        except Exception as e:
            _log.error("phone_fanout_context_lookup_failed", call_sid=call_sid, error=str(e))
            return None, None
        return ticket_id, assignee_to_agent_id(assignee)

    async def phone_dial_status_fanout_webhook(
        self, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        """Stage 1's `<Dial action>`: the assigned agent's ring has ended.

        `completed` means they took it -- delegate to the stage-1 handler,
        which already does ACW entry and returns hang-up TwiML. Anything else
        means they did not, so ring everyone available instead of apologising
        immediately. Only when THAT `<Dial>` also fails (it posts to the
        stage-1 route) does the caller hear the apology and the case get its
        `unanswered_handoff` tag.
        """
        settings = self.orchestrator._settings
        token = settings.twilio_auth_token
        if not token:
            _log.warning("phone_fanout_no_auth_token_configured")
            raise HTTPException(status_code=401, detail="Dial status webhook not configured")

        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        base = settings.twilio_webhook_base_url
        # Verified against THIS route's own path -- see the registration
        # comment in __init__ for why the two stages are separate paths.
        verify_url = (
            f"{base.rstrip('/')}/webhooks/phone/dial-status/fanout" if base else str(request.url)
        )
        if not verify_twilio_signature(
            token, verify_url, params, request.headers.get("X-Twilio-Signature")
        ):
            _log.warning("phone_fanout_signature_invalid")
            raise HTTPException(status_code=401, detail="Invalid signature")

        if params.get("DialCallStatus", "") == "completed":
            # Signature already verified above, against this route's path.
            return await self._dial_status_response(params, background_tasks)

        call_sid = params.get("CallSid", "")
        ring_started_at = datetime.now(UTC)
        # FIX-16: stage-1 `canceled` == caller hung up while the assigned agent
        # was ringing. Without this the fan-out branch below would dial stage 2
        # and never record the abandon (a stage-1 no-answer is NOT recorded
        # here: stage 2's own outcome is). First write per call_sid wins, so
        # the delegated paths recording again is harmless.
        if (
            self._abandon_store is not None
            and call_sid
            and params.get("DialCallStatus", "") == "canceled"
        ):
            background_tasks.add_task(self._record_dial_outcome, call_sid, "canceled")
        # Final review I3: every await here sits in front of TwiML for a live
        # caller. The FIX-15 hold check (own 3 s cap) and the context lookup
        # run concurrently (independent reads), each CRM lookup is capped at
        # _FANOUT_LOOKUP_TIMEOUT_SECONDS, and the hold result is passed into
        # the dial-status delegation below instead of being looked up again.
        held, (ticket_id, assignee_agent_id) = await asyncio.gather(
            self._hold_transfer_twiml(call_sid),  # FIX-15, see stage 1
            self._queue_bounded(
                self._fanout_context(call_sid, params),
                (None, None),
                "phone_fanout_context_timed_out",
                call_sid,
                _FANOUT_LOOKUP_TIMEOUT_SECONDS,
            ),
        )
        if held is not None:
            return Response(content=held, media_type="application/xml")
        fanout_kwargs: dict[str, Any] = {"exclude_agent_id": assignee_agent_id}
        if settings.routing_inbox_membership_enabled:
            fanout_kwargs["ticket_id"] = ticket_id
        identities = await self._queue_bounded(
            self._fanout_identities(**fanout_kwargs),
            [],
            "phone_fanout_identities_timed_out",
            call_sid,
            _FANOUT_LOOKUP_TIMEOUT_SECONDS,
        )
        if not identities:
            _log.info("phone_fanout_nobody_available", call_sid=call_sid)
            return await self._dial_status_response(params, background_tasks, hold_checked=True)

        # Review fix (Important 3): PhoneBridge._attempt_transfer already
        # refuses to dial with a blank action url; the fan-out handler must
        # too, rather than emitting <Dial action=""> -- which Twilio
        # resolves relative to THIS request's own URL, i.e. an unanswered
        # fan-out would silently re-POST to this same handler.
        action_url = self._dial_status_action_url()
        if not action_url:
            _log.warning("phone_fanout_no_action_url_configured", call_sid=call_sid)
            return await self._dial_status_response(params, background_tasks, hold_checked=True)

        _log.info(
            "phone_fanout_dialing",
            call_sid=call_sid,
            agents=len(identities),
        )
        if settings.phone_queue_enabled and self._call_queue is not None and call_sid:
            # Final review C1: a ring is starting; make sure the visit is open
            # from this ring's start (normally the bridge already opened it at
            # stage 1, so this is one read). After the response, never in
            # front of the TwiML.
            background_tasks.add_task(
                self._open_first_ring_visit, call_sid, params, ring_started_at
            )
        # Review fix (Important 2): conversation_id is the one piece of
        # stage-1 context this stateless handler can actually recover --
        # the AI's reason/summary are bridge state and genuinely gone by
        # the time Twilio posts here.
        parameters = {"conversation_id": ticket_id} if ticket_id else None
        return Response(
            content=fanout_twiml(
                identities,
                action_url,
                settings.phone_fanout_ring_timeout_seconds,
                parameters,
            ),
            media_type="application/xml",
        )


def build_chat_router(
    orchestrator: OrchestratorService,
    handoff_bridge: HandoffBridge | None = None,
    human_agent_bridge: HumanAgentBridgePort | None = None,
    twilio_adapter: TwilioChannelAdapter | None = None,
    live_session_factory: _LiveFactory | None = None,
    audit_log: AuditLogPort | None = None,
    acw_controller: ACWController | None = None,
    resolved_case_index: ResolvedCaseIndexer | None = None,
    softphone_registry: SoftphoneRegistry | None = None,
    presence_fetcher: PresenceFetcher | None = None,
    call_control: CallControl | None = None,
    abandon_store: AbandonRecorder | None = None,
    hold_transfer: HoldTransferHook | None = None,
    caller_context_service: CallerContextService | None = None,
    call_queue: CallQueueStore | None = None,
    phone_knowledge_port: Any | None = None,
    staff_whatsapp_sender: Any | None = None,
) -> APIRouter:
    """Builds and returns the configured FastAPI router instance."""
    return ChatRouter(
        orchestrator=orchestrator,
        handoff_bridge=handoff_bridge,
        human_agent_bridge=human_agent_bridge,
        twilio_adapter=twilio_adapter,
        staff_whatsapp_sender=staff_whatsapp_sender,
        live_session_factory=live_session_factory,
        audit_log=audit_log,
        acw_controller=acw_controller,
        resolved_case_index=resolved_case_index,
        call_control=call_control,
        softphone_registry=softphone_registry,
        presence_fetcher=presence_fetcher,
        abandon_store=abandon_store,
        hold_transfer=hold_transfer,
        caller_context_service=caller_context_service,
        call_queue=call_queue,
        phone_knowledge_port=phone_knowledge_port,
    ).router
