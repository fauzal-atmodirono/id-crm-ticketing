"""Structured case content for the escalation email, built from Chatwoot.

Why a separate builder: the renderer (``escalation_email``) is pure and
knows nothing about Chatwoot; the Escalate dialog API needs the same case
facts (title, transcript, customer, vehicle, channel) whichever channel
the conversation arrived on. Keeping the Chatwoot reads here means one
place decides what is shown and what is dropped.

Failure model: this runs in a request that must still send the email, so
every Chatwoot problem (None result, exception, missing key) degrades to
less content -- at worst ``Escalated conversation #<id>`` with an empty
transcript -- and never raises. Logs carry ids only, never message bodies
or contact details.

Message paging: GET .../messages returns only the newest page (20 rows,
private notes and activity included), so one page can hold fewer than 10
public lines and, in a long conversation, misses the first incoming message
(the title and the email threading id come from it). The builder therefore
pages backwards with ``?before=<oldest message id>`` until the start of the
conversation is reached (an empty or short page), de-duplicating by message
id, and stops after ``_MAX_MESSAGE_FETCHES`` (5) fetches in total: that cap
bounds the cost of one Escalate click. At the cap the earliest incoming
message seen is used, which in a very long conversation is not the true
first one. A failure on a later page keeps what was already collected.

Chatwoot calls per build: messages (1 to 5), the conversation (only when
not passed in, 1), the inbox (only for a Twilio channel whose medium the
payload lacks, 1), the contact (only when the conversation carries no
vehicle attributes and names a contact id, 1). No state is kept, so
concurrent builds are independent.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog

from chatbot.features.chat.escalation_email import EscalationContent, TranscriptLine
from chatbot.features.chat.handoff_note import is_phone_conversation

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Same shape as escalation_router._CWRequest; redeclared to avoid importing
# the router (which pulls in FastAPI wiring) for a type alias.
_CWRequest = Callable[..., Coroutine[Any, Any, dict[str, Any] | None]]

_TRANSCRIPT_LIMIT = 10
_PAGE_SIZE = 20  # Chatwoot's messages page size
_MAX_MESSAGE_FETCHES = 5
_TITLE_LIMIT = 100
_WS = re.compile(r"\s+")
_PLATE = re.compile(r"^([A-Za-z]+)\s*(\d+)$")
_DEMO_PREFIX = "[DEMO] "

_CHANNELS = {
    "Channel::Whatsapp": "WhatsApp",
    "Channel::Email": "Email",
    "Channel::FacebookPage": "Facebook",
    "Channel::Instagram": "Instagram",
}


def _single_line(text: str, limit: int = _TITLE_LIMIT) -> str:
    """Collapse to one line and cut at ``limit`` on a word boundary.

    Ported from agent/app/services/sync.py (a different service, so copied,
    not imported). Collapsing rather than truncating at the first newline
    keeps the leading content of a multi-line email body; the word-boundary
    cut avoids a title ending mid-word.
    """
    flat = _WS.sub(" ", text or "").strip()
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    if flat[limit] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip()


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _format_plate(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    match = _PLATE.match(text)
    return f"{match.group(1).upper()} {match.group(2)}" if match else text.upper()


async def _channel(request: _CWRequest, conv_id: str, conv: dict[str, Any]) -> str | None:
    meta = _as_dict(conv.get("meta"))
    inbox = _as_dict(conv.get("inbox"))
    ctype = str(
        meta.get("channel")
        or conv.get("channel")
        or conv.get("channel_type")
        or inbox.get("channel_type")
        or ""
    )
    if ctype == "Channel::TwilioSms":
        extra = _as_dict(conv.get("additional_attributes"))
        medium = str(extra.get("medium") or conv.get("medium") or inbox.get("medium") or "").lower()
        if not medium and conv.get("inbox_id") is not None:
            # Chatwoot's conversation payload never carries the Twilio medium;
            # only the inbox does. Twilio-only extra call.
            data = await _get(request, f"/inboxes/{conv['inbox_id']}", conv_id)
            medium = str(_as_dict(data).get("medium") or "").lower()
        if "whatsapp" in medium:
            return "WhatsApp"
        return "SMS" if medium == "sms" else "WhatsApp / SMS"
    if ctype in {"Channel::Api", "Channel::Voice"}:
        return "Phone" if is_phone_conversation(conv) or ctype == "Channel::Voice" else None
    return _CHANNELS.get(ctype)


def _strip_demo(name: str) -> str:
    name = name.strip()
    return name[len(_DEMO_PREFIX) :].strip() if name.startswith(_DEMO_PREFIX) else name


def _sender_name(msg: dict[str, Any], contact_name: str | None) -> str:
    sender = _as_dict(msg.get("sender"))
    if msg.get("message_type") == 0:
        return _strip_demo(str(sender.get("name") or "")) or contact_name or "Customer"
    if sender.get("type") == "agent_bot":
        return "Proton"
    return str(sender.get("name") or "Proton")


def _message_text(msg: dict[str, Any]) -> str:
    text = str(msg.get("content") or "").strip()
    if text:
        return text
    attachments = [a for a in (msg.get("attachments") or []) if isinstance(a, dict)]
    if not attachments:
        return ""
    first = attachments[0]
    is_image = first.get("file_type") == "image" or str(first.get("content_type") or "").startswith(
        "image/"
    )
    return "sent a photo" if is_image else "sent a file"


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def _stamp(value: Any, tz: ZoneInfo) -> str:
    try:
        moment = datetime.fromtimestamp(int(value), tz)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return f"{moment.day} {moment:%b, %H:%M}"


async def _get(request: _CWRequest, path: str, conv_id: str) -> Any:
    try:
        return await request("GET", path, None)
    except Exception as exc:
        _log.warning(
            "escalation_content_fetch_failed",
            conv_id=conv_id,
            kind=path.split("/")[1],
            error=type(exc).__name__,
        )
        return None


def _messages_of(data: Any) -> list[dict[str, Any]]:
    rows = data.get("payload") if isinstance(data, dict) else data
    return [m for m in rows if isinstance(m, dict)] if isinstance(rows, list) else []


def _msg_id(msg: dict[str, Any]) -> int | None:
    value = msg.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def collect_messages(
    request: _CWRequest,
    conv_id: str,
    *,
    max_fetches: int = _MAX_MESSAGE_FETCHES,
    enough: Callable[[list[dict[str, Any]]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Newest page, then older pages until the conversation start (or the cap).

    ``enough`` (the case history's early stop) is asked after each page with
    everything collected so far; True ends the paging. The defaults keep the
    Phase 1 escalation email's behaviour unchanged.
    """
    base = f"/conversations/{conv_id}/messages"
    collected: dict[Any, dict[str, Any]] = {}
    path = base
    for _ in range(max_fetches):
        page = _messages_of(await _get(request, path, conv_id))
        fresh = [m for m in page if _msg_id(m) is None or _msg_id(m) not in collected]
        for m in fresh:
            collected[_msg_id(m) if _msg_id(m) is not None else id(m)] = m
        ids = [i for i in (_msg_id(m) for m in page) if i is not None]
        # Empty or short page = start reached; no new rows or ids = no progress.
        if len(page) < _PAGE_SIZE or not fresh or not ids:
            break
        if enough is not None and enough(list(collected.values())):
            break
        path = f"{base}?before={min(ids)}"
    return list(collected.values())


async def build_content(
    chatwoot_request: _CWRequest,
    conv_id: str,
    *,
    settings: Settings,
    agent_name: str | None,
    agent_message: str | None,
    conversation: dict[str, Any] | None = None,
) -> EscalationContent:
    """Build the email's case content. Never raises."""
    conv = conversation if isinstance(conversation, dict) else None
    if conv is None:
        conv = _as_dict(await _get(chatwoot_request, f"/conversations/{conv_id}", conv_id))
    messages = await collect_messages(chatwoot_request, conv_id)

    try:
        return await _assemble(
            chatwoot_request,
            conv_id,
            conv,
            messages,
            settings,
            agent_name,
            agent_message,
        )
    except Exception as exc:  # defensive: malformed payloads must not break the send
        _log.warning("escalation_content_build_failed", conv_id=conv_id, error=type(exc).__name__)
        return EscalationContent(
            conv_id=conv_id,
            title=f"Escalated conversation #{conv_id}",
            transcript=(),
            agent_name=agent_name,
            agent_message=agent_message,
        )


async def _assemble(
    request: _CWRequest,
    conv_id: str,
    conv: dict[str, Any],
    messages: list[dict[str, Any]],
    settings: Settings,
    agent_name: str | None,
    agent_message: str | None,
) -> EscalationContent:
    tz = _zone(getattr(settings, "reporting_timezone", "UTC") or "UTC")
    sender = _as_dict(_as_dict(conv.get("meta")).get("sender"))
    customer_name = _strip_demo(str(sender.get("name") or "")) or None

    public = sorted(
        (m for m in messages if not m.get("private") and m.get("message_type") in (0, 1)),
        key=lambda m: m.get("created_at") or 0,
    )
    lines = [
        TranscriptLine(_stamp(m.get("created_at"), tz), _sender_name(m, customer_name), text)
        for m in public
        if (text := _message_text(m))
    ]

    first_in = next(
        (m for m in public if m.get("message_type") == 0 and str(m.get("content") or "").strip()),
        None,
    )
    title = _single_line(str(first_in["content"])) if first_in else ""
    first_incoming = next((m for m in public if m.get("message_type") == 0), None)
    in_reply_to = (
        str(first_incoming.get("source_id"))
        if first_incoming and first_incoming.get("source_id")
        else None
    )

    model, plate = _vehicle_from(_as_dict(conv.get("custom_attributes")), "vehicle_plate")
    if not (model or plate) and sender.get("id") is not None:
        data = await _get(request, f"/contacts/{sender['id']}", conv_id)
        contact = (
            _as_dict(data.get("payload"))
            if isinstance(data, dict) and "payload" in data
            else _as_dict(data)
        )
        model, plate = _vehicle_from(_as_dict(contact.get("custom_attributes")), "vehicle_no")
    vehicle = " · ".join(p for p in (model, plate) if p) or None

    priority = str(conv.get("priority") or "").strip()
    return EscalationContent(
        conv_id=conv_id,
        title=title or f"Escalated conversation #{conv_id}",
        transcript=tuple(lines[-_TRANSCRIPT_LIMIT:]),
        customer_name=customer_name,
        customer_phone=str(sender.get("phone_number") or "") or None,
        customer_email=str(sender.get("email") or "") or None,
        vehicle=vehicle,
        vehicle_model=model,
        vehicle_plate=plate,
        channel=await _channel(request, conv_id, conv),
        priority=priority.capitalize() or None,
        agent_name=agent_name,
        agent_message=agent_message,
        customer_in_reply_to=in_reply_to,
    )


def _vehicle_from(attrs: dict[str, Any], plate_key: str) -> tuple[str | None, str | None]:
    model = str(attrs.get("vehicle_model") or "").strip() or None
    return model, _format_plate(attrs.get(plate_key))
