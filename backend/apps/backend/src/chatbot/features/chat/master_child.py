"""Master and child cases: the shared rules. Pure, except two small Chatwoot
helpers that take the request function as an argument.

One customer issue often arrives as several cases (WhatsApp, then a call,
then an email), and one incident can bring in many customers at once. A
**master** case is where the work happens; other cases are linked to it as
**children** (docs/proposals/2026-12-11-master-child-cases.md).

**Where the link lives.** On the child, as the Chatwoot conversation custom
attribute ``master_case_id`` (the master's display id, a number). Nothing on
the master: its children are found with Chatwoot's conversation filter on
that attribute. One fact in one place means a link cannot be half-written
(child says yes, master says no), it survives a restart, it is visible in
the CRM's own attribute panel, and every engine that already reads
conversation attributes (the SLA scan, the ladder, the BigQuery sync, the
agent's webhooks) can honour it without a new store. The price is that the
attribute needs a Chatwoot definition before the filter accepts it
(``ensure_attribute_definition``), and that finding a master's children is
one filter call, paged.

**The rules** (``link_problem``): one level only -- a child cannot have
children and a master cannot become a child; a case cannot be its own
master; a resolved case is neither linked nor unlinked (its history is
closed); a case already under one master must be unlinked before it is
linked to another, so a re-link is always two recorded acts.

**Two changes come from the agent, not from here** (agent/app/services/
master_child.py): resolving a master resolves its open children, and a child
that goes from resolved back to open or pending (its customer wrote again) is
unlinked -- ``master_case_id`` set to null, a private note on both cases.
Every engine reads the link live, so that child is a normal case at once.

**Flag.** ``MASTER_CHILD_CASES_ENABLED`` off means ``is_child_case`` is
always False: a ``master_case_id`` typed by hand, or left behind after the
feature was switched off, changes nothing in the SLA engine, the ladder,
the Escalate dialog or the reports. Switching the flag off is therefore a
full rollback of the behaviour without touching any conversation.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

import structlog

_log = structlog.get_logger(__name__)

MASTER_ATTR = "master_case_id"
# Written by the agent's duplicate detection (agent/app/services/
# duplicate_detection.py): the label on the NEWER case, and the older open
# cases it matched as a comma-joined string of display ids.
DUPLICATE_LABEL = "possible_duplicate"
RELATED_ATTR = "related_case_ids"

RESOLVED = "resolved"

# Chatwoot pages the conversation filter by 25. Four pages is 100 children,
# far beyond any real incident; the cap only bounds the request time.
FILTER_MAX_PAGES = 4
_FILTER_PAGE_SIZE = 25

_CHANNELS = {
    "Channel::Whatsapp": "WhatsApp",
    "Channel::Email": "Email",
    "Channel::FacebookPage": "Facebook",
    "Channel::Instagram": "Instagram",
    "Channel::WebWidget": "Website",
    "Channel::Telegram": "Telegram",
    "Channel::Sms": "SMS",
    "Channel::Line": "LINE",
    "Channel::Voice": "Phone",
}

_CWRequest = Callable[..., Coroutine[Any, Any, Any]]


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def case_id(value: Any) -> int | None:
    """A positive case number from whatever Chatwoot or an operator stored:
    an int, an integral float (a number attribute can come back as 300.0),
    or a numeric string. Anything else is None, never an exception: the
    attribute is editable in the CRM, so it can hold anything."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value > 0 else None
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        return int(text) if text.isdigit() and int(text) > 0 else None
    return None


def master_of(conv: dict[str, Any] | None) -> int | None:
    """The master this conversation is linked under, or None."""
    return case_id(_as_dict(_as_dict(conv).get("custom_attributes")).get(MASTER_ATTR))


def is_child_case(conv: dict[str, Any] | None, settings: Any) -> bool:
    """True only with the feature on AND a master on the conversation. The
    one question the SLA engine, the ladder and the reports ask."""
    if not getattr(settings, "master_child_cases_enabled", False):
        return False
    return master_of(conv) is not None


def status_of(conv: dict[str, Any] | None) -> str:
    return str(_as_dict(conv).get("status") or "")


def labels_of(conv: dict[str, Any] | None) -> list[str]:
    raw = _as_dict(conv).get("labels")
    return [str(label) for label in raw] if isinstance(raw, list) else []


def related_ids(conv: dict[str, Any] | None) -> list[int]:
    """The older cases duplicate detection matched, in the order it wrote
    them, without repeats or the case itself."""
    own = case_id(_as_dict(conv).get("id"))
    raw = _as_dict(_as_dict(conv).get("custom_attributes")).get(RELATED_ATTR)
    parts = raw if isinstance(raw, list) else str(raw or "").split(",")
    out: list[int] = []
    for part in parts:
        value = case_id(part)
        if value is not None and value != own and value not in out:
            out.append(value)
    return out


def channel_label(conv: dict[str, Any] | None) -> str | None:
    """The channel as an agent names it, from the conversation alone (no
    extra Chatwoot call: the children panel lists several cases)."""
    data = _as_dict(conv)
    meta, inbox = _as_dict(data.get("meta")), _as_dict(data.get("inbox"))
    ctype = str(
        meta.get("channel")
        or data.get("channel")
        or data.get("channel_type")
        or inbox.get("channel_type")
        or ""
    )
    if ctype == "Channel::TwilioSms":
        medium = str(_as_dict(data.get("additional_attributes")).get("medium") or "").lower()
        if "whatsapp" in medium:
            return "WhatsApp"
        return "SMS" if medium == "sms" else "WhatsApp / SMS"
    if ctype == "Channel::Api":
        # Phone calls live in the API inbox (handoff_note.is_phone_conversation).
        from chatbot.features.chat.handoff_note import is_phone_conversation  # noqa: PLC0415

        return "Phone" if is_phone_conversation(data) else "API"
    return _CHANNELS.get(ctype)


def customer_name(conv: dict[str, Any] | None) -> str | None:
    sender = _as_dict(_as_dict(_as_dict(conv).get("meta")).get("sender"))
    name = str(sender.get("name") or "").strip()
    return name or None


def link_problem(  # noqa: PLR0911 - one return per rule
    *,
    child_id: int,
    child: dict[str, Any],
    master_id: int,
    master: dict[str, Any],
    child_has_children: int,
) -> tuple[int, str] | None:
    """Why ``child_id`` may not be linked under ``master_id``, as
    ``(http_status, reason)``, or None when it may. The caller has already
    returned early when the child is already under this same master (an
    idempotent repeat is not a problem)."""
    if child_id == master_id:
        return 422, "A case cannot be its own master."
    current = master_of(child)
    if current is not None:
        return 409, (
            f"Case #{child_id} is already handled under master case #{current}. Unlink it first."
        )
    if status_of(child) == RESOLVED:
        return 409, f"Case #{child_id} is resolved, so it cannot be linked."
    if child_has_children:
        noun = "case" if child_has_children == 1 else "cases"
        return 409, (
            f"Case #{child_id} is a master case with {child_has_children} child {noun}, "
            "so it cannot become a child."
        )
    grand = master_of(master)
    if grand is not None:
        return 409, (
            f"Case #{master_id} is itself handled under master case #{grand}. "
            f"Link to case #{grand} instead."
        )
    if status_of(master) == RESOLVED:
        return 409, f"Case #{master_id} is resolved, so it cannot be a master case."
    return None


def _rows(data: Any) -> list[dict[str, Any]]:
    payload = data.get("payload") if isinstance(data, dict) else data
    return (
        [row for row in payload or [] if isinstance(row, dict)] if isinstance(payload, list) else []
    )


async def find_children(
    request: _CWRequest, master_id: int, *, max_pages: int = FILTER_MAX_PAGES
) -> list[dict[str, Any]] | None:
    """Every conversation whose ``master_case_id`` is ``master_id``, oldest
    first. None when Chatwoot could not answer (no attribute definition yet
    is a 4xx, which ``_request`` turns into None): callers decide whether
    "unknown" may pass. Each row is re-checked, so a filter that ever matched
    loosely cannot make a stranger a child."""
    body = {
        "payload": [
            {
                "attribute_key": MASTER_ATTR,
                "filter_operator": "equal_to",
                "values": [master_id],
                "query_operator": None,
            }
        ]
    }
    found: dict[int, dict[str, Any]] = {}
    for page in range(1, max_pages + 1):
        try:
            data = await request("POST", f"/conversations/filter?page={page}", body)
        except Exception as exc:
            _log.warning("master_child_filter_failed", master_id=master_id, error=str(exc))
            data = None
        if data is None:
            return None if page == 1 else _sorted(found)
        rows = _rows(data)
        for row in rows:
            row_id = case_id(row.get("id"))
            if row_id is not None and row_id != master_id and master_of(row) == master_id:
                found[row_id] = row
        if len(rows) < _FILTER_PAGE_SIZE:
            break
    return _sorted(found)


def _sorted(found: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    return [found[key] for key in sorted(found)]


# One successful check per process is enough: definitions are never deleted
# by this code, and an operator deleting it by hand is fixed by a restart.
_definition_ready = False

_DEFINITION = {
    "attribute_display_name": "Master case",
    "attribute_key": MASTER_ATTR,
    "attribute_display_type": "number",
    "attribute_model": "conversation_attribute",
    "attribute_description": (
        "Set by Link to master case. This case is handled under the master case "
        "with this number. Use the Link / Unlink actions rather than editing it here."
    ),
}


async def ensure_attribute_definition(request: _CWRequest) -> bool:  # noqa: PLR0911
    """Create the ``master_case_id`` conversation attribute definition if the
    account has none. Idempotent; returns whether it exists afterwards.
    Chatwoot refuses a filter on an attribute it has no definition for, so
    without this a master would never find its children."""
    global _definition_ready  # noqa: PLW0603 - a per-process memo, see above
    if _definition_ready:
        return True
    try:
        data = await request(
            "GET", "/custom_attribute_definitions?attribute_model=conversation_attribute"
        )
    except Exception as exc:
        _log.warning("master_child_definition_read_failed", error=str(exc))
        return False
    if data is None:
        return False
    rows = data if isinstance(data, list) else _rows(data)
    if any(row.get("attribute_key") == MASTER_ATTR for row in rows):
        _definition_ready = True
        return True
    try:
        # Wrapped: the controller requires the custom_attribute_definition key.
        created = await request(
            "POST",
            "/custom_attribute_definitions",
            {"custom_attribute_definition": dict(_DEFINITION)},
        )
    except Exception as exc:
        _log.warning("master_child_definition_create_failed", error=str(exc))
        return False
    if created is None:
        return False
    _log.info("master_child_definition_created", attribute_key=MASTER_ATTR)
    _definition_ready = True
    return True


def reset_definition_memo() -> None:
    """Tests only: forget that the definition was seen."""
    global _definition_ready  # noqa: PLW0603
    _definition_ready = False
