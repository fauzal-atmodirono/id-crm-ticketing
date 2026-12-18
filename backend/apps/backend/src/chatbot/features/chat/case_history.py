"""The case history for the dealer & team email: the thread plus our own marked notes.

Included: public customer messages, public agent/bot replies, and private notes
that carry a case-note marker (dealer replies, earlier team messages, sent
escalations -- see ``case_notes``). Never included: unmarked private notes.
An agent's internal remark or a handoff summary is private on purpose and this
email goes to dealers, so only notes written to be shared (marked) qualify;
anything unmarked is left out, however harmless it looks. Activity rows and
templates are dropped.

Paging is bounded: ``HISTORY_LIMIT`` entries are enough (paging stops once that
many exist) and ``HISTORY_MAX_FETCHES`` reads cap the cost of one send even when
most rows are filtered out. A failed read gives a shorter history, never an
exception: the email must still go.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog

from chatbot.features.chat.case_notes import read_note
from chatbot.features.chat.escalation_attachments import _name
from chatbot.features.chat.escalation_content import (
    _sender_name,
    _stamp,
    _zone,
    collect_messages,
)
from chatbot.features.chat.escalation_email import HistoryEntry
from chatbot.features.chat.quoted_trail import strip_quoted_trail

if TYPE_CHECKING:
    from chatbot.features.chat.escalation_content import _CWRequest
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

HISTORY_LIMIT = 50
HISTORY_MAX_FETCHES = 10
ENTRY_TEXT_LIMIT = 2000


def _cap(text: str) -> str:
    return text if len(text) <= ENTRY_TEXT_LIMIT else text[:ENTRY_TEXT_LIMIT] + "…"


def _is_image(attachment: dict[str, Any]) -> bool:
    return attachment.get("file_type") == "image" or str(
        attachment.get("content_type") or ""
    ).startswith("image/")


def _attachment_text(msg: dict[str, Any]) -> str:
    attachments = [a for a in (msg.get("attachments") or []) if isinstance(a, dict)]
    if not attachments:
        return ""
    names = ", ".join(_name(a, i) for i, a in enumerate(attachments, start=1))
    if len(attachments) == 1:
        kind = "photo" if _is_image(attachments[0]) else "file"
        return f"sent a {kind} ({names})"
    return f"sent {len(attachments)} files ({names})"


def _name_part(sender: str | None) -> str:
    """"Komang <a@test>" -> "Komang"; nothing usable -> "Dealer"."""
    if not sender:
        return "Dealer"
    head = sender.split("<", 1)[0].strip().strip('"').strip()
    return head or "Dealer"


def history_entry(
    msg: dict[str, Any], *, tz: ZoneInfo, customer_name: str | None
) -> HistoryEntry | None:
    """The history row for one Chatwoot message, or None when it is not shown."""
    mtype = msg.get("message_type")
    ca = msg.get("content_attributes")
    if isinstance(ca, dict) and ca.get("proton_lifecycle"):
        return None
    at = _stamp(msg.get("created_at"), tz)
    if msg.get("private"):
        note = read_note(msg)
        if note is None:
            return None
        text = note.body.strip()
        if note.kind == "dealer_reply":
            who, to = _name_part(note.sender), None
        else:
            who, to = note.sender or "Proton CRM", ", ".join(note.recipients) or None
        kind = note.kind
    elif mtype == 0:
        kind, who, to = "customer", _sender_name(msg, customer_name), None
        text = strip_quoted_trail(str(msg.get("content") or "").strip())
    elif mtype == 1:
        kind, who, to = "agent", _sender_name(msg, customer_name), customer_name or "Customer"
        text = strip_quoted_trail(str(msg.get("content") or "").strip())
    else:
        return None
    if not text:
        text = _attachment_text(msg)
    if not text:
        return None
    return HistoryEntry(at=at, who=who, to=to, text=_cap(text), kind=kind)


def _order(msg: dict[str, Any]) -> tuple[int, int]:
    mid = msg.get("id")
    return (int(msg.get("created_at") or 0), mid if isinstance(mid, int) else 0)


def _entries(messages: list[dict[str, Any]], tz: ZoneInfo, customer_name: str | None):
    ordered = sorted(messages, key=_order, reverse=True)
    out = (history_entry(m, tz=tz, customer_name=customer_name) for m in ordered)
    return [e for e in out if e is not None]


async def build_history(
    chatwoot_request: _CWRequest,
    conv_id: str,
    *,
    settings: Settings,
    customer_name: str | None = None,
) -> list[HistoryEntry]:
    """Up to ``HISTORY_LIMIT`` entries, newest first. Never raises."""
    try:
        tz = _zone(getattr(settings, "reporting_timezone", "UTC") or "UTC")

        def enough(messages: list[dict[str, Any]]) -> bool:
            return len(_entries(messages, tz, customer_name)) >= HISTORY_LIMIT

        messages = await collect_messages(
            chatwoot_request, conv_id, max_fetches=HISTORY_MAX_FETCHES, enough=enough
        )
        return _entries(messages, tz, customer_name)[:HISTORY_LIMIT]
    except Exception as exc:
        _log.warning("case_history_failed", conv_id=conv_id, error=type(exc).__name__)
        return []


__all__ = [
    "ENTRY_TEXT_LIMIT",
    "HISTORY_LIMIT",
    "HISTORY_MAX_FETCHES",
    "build_history",
    "history_entry",
]
