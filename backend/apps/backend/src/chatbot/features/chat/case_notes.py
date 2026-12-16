"""Marked case notes: a private Chatwoot note the CRM and the agent can read back.

Why notes and not custom attributes: a case accumulates many rounds (several
escalations, dealer replies, team messages), and an attribute holds one value.
A private note is append-only, ordered, shown in the thread and needs no new
attribute or label. The marker says what kind of note it is; the headers say
who wrote it and who it went to.

The grammar (the contract the agent and the fork read; the shared golden file
is ``contracts/case_note_markers.json``)::

    [To dealer & team]                   <- marker line, first_line mode only
    From: Yuda                           <- always written (blank -> "Proton CRM")
    Recipients: pj@dealer.example, ...   <- zero or more, one per group
                                         <- one blank line
    Please confirm the part ETA.         <- body, verbatim

``From:`` is always written so the body is never at the top of the content,
where its first lines could be read as headers. Header values have whitespace
(CR/LF included) collapsed, so a sender or body cannot smuggle a header.

``content_attributes`` mode drops the marker line and carries the kind (and
the recipients union) in ``content_attributes`` instead. The reader accepts
BOTH forms whatever the mode: switching ``CASE_NOTE_MARKER`` must not orphan
notes already written in the other form.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast, get_args

import structlog

if TYPE_CHECKING:
    from chatbot.features.chat.escalation_router import _CWRequest

_log = structlog.get_logger(__name__)

NoteKind = Literal["escalation_sent", "dealer_reply", "team_message"]
MarkerMode = Literal["first_line", "content_attributes"]

MARKER_LINES: dict[NoteKind, str] = {
    "escalation_sent": "[Escalation sent]",
    "dealer_reply": "[Dealer reply]",
    "team_message": "[To dealer & team]",
}
KIND_ATTR = "proton_kind"
RECIPIENTS_ATTR = "recipients"

_KINDS: tuple[str, ...] = get_args(NoteKind)
_RECIPIENT_KINDS = ("escalation_sent", "team_message")
_DEFAULT_SENDER = "Proton CRM"
_FROM = "From: "
_RECIPIENTS = "Recipients: "


@dataclass(frozen=True)
class MarkedNote:
    kind: NoteKind
    sender: str | None  # the "From:" header value
    groups: tuple[tuple[str, ...], ...]  # one per "Recipients:" header, lowercased
    body: str

    @property
    def recipients(self) -> tuple[str, ...]:
        """Union of the groups, first-seen order."""
        seen: dict[str, None] = {}
        for group in self.groups:
            for address in group:
                seen.setdefault(address, None)
        return tuple(seen)


def marker_mode(settings: Any) -> MarkerMode:
    raw = str(getattr(settings, "case_note_marker", "") or "").strip().lower()
    return "content_attributes" if raw == "content_attributes" else "first_line"


def _collapse(value: Any) -> str:
    return " ".join(str(value or "").split())


def _clean_group(group: Sequence[str]) -> list[str]:
    out: dict[str, None] = {}
    for raw in group:
        address = str(raw or "").strip().lower()
        if "@" not in address or "," in address or any(ch.isspace() for ch in address):
            continue
        out.setdefault(address, None)
    return list(out)


def build_note(
    kind: NoteKind,
    body: str,
    *,
    sender: str,
    groups: Sequence[Sequence[str]] = (),
    mode: MarkerMode,
) -> dict[str, Any]:
    """The Chatwoot message payload for one marked private note."""
    cleaned = [g for g in (_clean_group(group) for group in groups) if g]
    head: list[str] = []
    if mode != "content_attributes":
        head.append(MARKER_LINES[kind])
    head.append(_FROM + (_collapse(sender) or _DEFAULT_SENDER))
    head.extend(_RECIPIENTS + ", ".join(group) for group in cleaned)
    payload: dict[str, Any] = {
        "content": "\n".join(head) + "\n\n" + body,
        "message_type": "outgoing",
        "private": True,
    }
    if mode == "content_attributes":
        attrs: dict[str, Any] = {KIND_ATTR: kind}
        if kind in _RECIPIENT_KINDS:
            attrs[RECIPIENTS_ATTR] = list(dict.fromkeys(a for group in cleaned for a in group))
        payload["content_attributes"] = attrs
    return payload


def _split_addresses(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(p.strip().lower() for p in value.split(",") if p.strip()))


def read_note(message: dict[str, Any]) -> MarkedNote | None:
    """The marked note a Chatwoot message is, or None. Never raises."""
    try:
        return _read(message)
    except Exception as exc:  # a malformed message is just not one of ours
        _log.debug("case_note_read_failed", error=str(exc))
        return None


def _read(message: dict[str, Any]) -> MarkedNote | None:  # noqa: PLR0912 - one linear parse
    if message.get("private") is not True:
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    attrs = message.get("content_attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    lines = content.split("\n")
    first = lines[0].rstrip(" \r")
    marker_kind = next((k for k, v in MARKER_LINES.items() if v == first), None)

    attr_kind = attrs.get(KIND_ATTR)
    kind = attr_kind if isinstance(attr_kind, str) and attr_kind in _KINDS else marker_kind
    if kind is None:
        return None
    start = 1 if marker_kind is not None else 0

    sender: str | None = None
    groups: list[tuple[str, ...]] = []
    i = start
    while i < len(lines):
        line = lines[i].rstrip("\r")
        if line.startswith(_FROM):
            if sender is None:
                sender = line[len(_FROM) :].strip()
        elif line.startswith(_RECIPIENTS):
            group = _split_addresses(line[len(_RECIPIENTS) :])
            if group:
                groups.append(group)
        else:
            break
        i += 1
    if i < len(lines) and lines[i].rstrip("\r") == "":
        i += 1
    body = "\n".join(lines[i:])

    if not groups:
        listed = attrs.get(RECIPIENTS_ATTR)
        if isinstance(listed, list):
            group = _split_addresses(",".join(str(a) for a in listed))
            if group:
                groups.append(group)
    return MarkedNote(kind=cast(NoteKind, kind), sender=sender, groups=tuple(groups), body=body)


async def post_note(chatwoot_request: _CWRequest, conv_id: str, payload: dict[str, Any]) -> bool:
    """POST the note to the conversation. True when Chatwoot answered; never raises."""
    try:
        answer = await chatwoot_request("POST", f"/conversations/{conv_id}/messages", payload)
    except Exception as exc:
        _log.warning("case_note_post_failed", conv_id=conv_id, error=str(exc))
        return False
    return answer is not None
