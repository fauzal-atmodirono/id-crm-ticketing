"""Marked case notes, writer side (the agent never reads markers).

A copy of the backend's ``features/chat/case_notes.build_note`` because the two
services share no code; ``contracts/case_note_markers.json`` is what keeps them
equal (both services' tests run every golden ``build`` case). Change the
grammar in the backend, the golden file and here together.

The note is a private Chatwoot message whose first lines say what it is and
who wrote it::

    [Dealer reply]            <- marker line, first_line mode only
    From: Komang <a@test>     <- always written (blank -> "Proton CRM")
    Recipients: a@x, b@x      <- zero or more, one per group
                              <- one blank line
    <body, verbatim>

In ``content_attributes`` mode the marker line is dropped and the kind (plus
the recipients union, for escalation_sent/team_message) rides in
``content_attributes``. Header values have whitespace (CR/LF included)
collapsed so a sender or body can never smuggle a header.
"""

from __future__ import annotations

from collections.abc import Sequence

MARKER_LINES = {
    "escalation_sent": "[Escalation sent]",
    "dealer_reply": "[Dealer reply]",
    "team_message": "[To dealer & team]",
}
KIND_ATTR = "proton_kind"
RECIPIENTS_ATTR = "recipients"
_RECIPIENT_KINDS = ("escalation_sent", "team_message")
_DEFAULT_SENDER = "Proton CRM"


def _collapse(value: object) -> str:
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
    kind: str,
    body: str,
    *,
    sender: str,
    groups: Sequence[Sequence[str]] = (),
    mode: str,
) -> tuple[str, dict | None]:
    """``(content, content_attributes)`` for one marked private note.

    ``mode`` follows the backend's ``marker_mode``: only ``"content_attributes"``
    (case-insensitive, stripped) selects that form; anything else is first_line.
    """
    attr_mode = str(mode or "").strip().lower() == "content_attributes"
    cleaned = [g for g in (_clean_group(group) for group in groups) if g]
    head: list[str] = []
    if not attr_mode:
        head.append(MARKER_LINES[kind])
    head.append("From: " + (_collapse(sender) or _DEFAULT_SENDER))
    head.extend("Recipients: " + ", ".join(group) for group in cleaned)
    content = "\n".join(head) + "\n\n" + body
    if not attr_mode:
        return content, None
    attrs: dict = {KIND_ATTR: kind}
    if kind in _RECIPIENT_KINDS:
        attrs[RECIPIENTS_ATTR] = list(dict.fromkeys(a for group in cleaned for a in group))
    return content, attrs
