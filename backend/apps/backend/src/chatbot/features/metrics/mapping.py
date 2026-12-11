"""Pure ticket/conversation → conversation-row mapping for the metrics sync.

Handles both the legacy Zendesk ticket shape (``map_ticket_to_row``) and the
Chatwoot conversation shape (``map_chatwoot_conversation_to_row``) that PROTON
uses after migrating off Zendesk to Chatwoot.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from chatbot.features.chat.case_fields import InvalidCaseField
from chatbot.features.chat.case_fields import validate as validate_case_field
from chatbot.features.metrics.business_hours import working_minutes_between

_log = structlog.get_logger(__name__)

_CHANNEL_BY_PREFIX = {
    "whatsapp": "WhatsApp",
    "email": "Email",
    "phone": "Phone",
    "sim": "Web",
    "zendesk": "Web",
    "chatwoot": "Web",
}
_AGENT_STATUSES = {"new", "open", "pending", "hold"}
_CSAT_TAG = re.compile(r"^csat_([1-5])$")
_NPS_TAG = re.compile(r"^nps_(10|[0-9])$")
# P8 task 5: the agent id stamped by `nps.record_nps_agent_attribution` AT
# SURVEY-ANSWER TIME. When a row carries an NPS score, this tag -- not the
# conversation's CURRENT assignee -- is the agent the score is attributed
# to, so a reassignment after the survey never silently re-attributes an
# already-recorded score. NPS replaces CSAT for a sampled conversation (see
# nps.py's module docstring), so a row never needs to choose between the
# two attributions.
_NPS_AGENT_TAG = re.compile(r"^nps_agent_(.+)$")

CATEGORY_TO_DIVISION = {
    "apps": "Apps",
    "app": "Apps",
    "sales": "Sales",
    "lead": "Sales",
    "aftersales": "Aftersales",
    "service": "Aftersales",
    "charging": "Charging",
    "charger": "Charging",
    "product": "Product",
    "marketing": "Marketing",
    "others": "Others",
    # Added with RFP 2026_028's "Network" Case Division (case_taxonomy_json's
    # "network" slug) — see test_category_to_division_covers_every_default_
    # taxonomy_slug, which guards every default case_taxonomy_json slug has
    # an entry here.
    "network": "Network",
}
_CATEGORY_TAG = re.compile(r"^category_(.+)$")
_SUBCAT_TAG = re.compile(r"^subcat_(.+)$")
_DIVISION_TAG = re.compile(r"^division_(.+)$")
_DEPT_TAG = re.compile(r"^dept_(.+)$")
_PIC_TAG = re.compile(r"^pic_(.+)$")
_DEALER_TAG = re.compile(r"^dealer_(.+)$")
_SLA_TAG = re.compile(r"^sla_(\d+)$")


@dataclass(frozen=True)
class ConversationRow:
    conversation_id: str
    channel: str
    created_at: str | None
    updated_at: str | None
    status: str
    resolved_by: str
    csat_score: int | None
    nps_score: int | None
    category: str | None = None
    subcategory: str | None = None
    division: str | None = None
    department: str | None = None
    pic: str | None = None
    agent_id: str | None = None
    sla_minutes: int | None = None
    sla_deadline: str | None = None
    first_response_at: str | None = None
    resolved_at: str | None = None
    reopen_count: int | None = None
    dealer: str | None = None  # Phase-3: dealer dimension (dealer_<slug> label)
    dealer_escalated_at: str | None = None  # Task 10: dealer escalation timestamp
    case_type: str | None = None
    vehicle_model: str | None = None
    first_response_working_minutes: int | None = None
    resolution_working_minutes: int | None = None
    # P1: whether this case ARRIVED inside the inbox's business hours, stamped
    # once at intake by the agent service. None means "never stamped" -- every
    # row synced before P1 -- and must stay None: defaulting it to False would
    # reclassify the whole history as after-hours.
    received_in_business_hours: bool | None = None
    received_at_local: str | None = None
    # P3: the columns PRO-NET's report decks print. All optional -- every row
    # synced before P3 has none of them, and absent must stay absent.
    case_detail: str | None = None
    case_state: str | None = None
    escalated_to: str | None = None
    vehicle_plate: str | None = None
    vehicle_chassis: str | None = None
    purchased_from_dealer: str | None = None
    delay_reason: str | None = None
    wip_issue: str | None = None
    wip_action_taken: str | None = None
    wip_next_action: str | None = None
    temp_close_reason: str | None = None
    # P4 task 8: the raw label list, for the tag breakdown. Every dimension
    # derived from labels already has its own column; this is the unreduced
    # source.
    labels: list[str] = field(default_factory=list)
    # Task 28 (RFP 4.59): the escalation facts the response ranking reads. Raw
    # conversation custom attributes written by the escalation flow
    # (escalate_dialog_router / escalation_router stamp notified_at and the
    # targets record; agent/app/services/escalation_replies.py stamps
    # replied_at on the first real, non-auto-reply dealer/PIC answer). All
    # absent for a case never escalated -- and absent stays absent.
    escalation_notified_at: str | None = None
    escalation_replied_at: str | None = None
    # The raw targets record as JSON text ({"dealer:kl": "<iso>", ...}).
    escalation_notified_targets: str | None = None
    # One entry per notified target: target_type ("dealer"|"department"),
    # target (slug), notified_at (ISO), and -- filled by apply_working_hours --
    # reply_working_minutes and replied_on_time. Loaded as a REPEATED RECORD.
    escalation_targets: list[dict[str, Any]] = field(default_factory=list)


def channel_from_external_id(external_id: str | None) -> str:
    if not external_id:
        return "Other"
    prefix = external_id.split("-", 1)[0]
    return _CHANNEL_BY_PREFIX.get(prefix, "Other")


def _resolved_by(status: str) -> str:
    return "agent" if status in _AGENT_STATUSES else "bot"


def _csat_from_tags(tags: list[str]) -> int | None:
    for tag in tags:
        m = _CSAT_TAG.match(tag)
        if m:
            return int(m.group(1))
    return None


def _nps_from_tags(tags: list[str]) -> int | None:
    for tag in tags:
        m = _NPS_TAG.match(tag)
        if m:
            return int(m.group(1))
    return None


def _first_tag(tags: list[str], pattern: re.Pattern[str]) -> str | None:
    for tag in tags:
        m = pattern.match(tag)
        if m:
            return m.group(1)
    return None


def _sla_deadline(created_at: str | None, sla_minutes: int | None) -> str | None:
    if not created_at or sla_minutes is None:
        return None
    try:
        base = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return (base + timedelta(minutes=sla_minutes)).astimezone(UTC).isoformat()
    except ValueError:
        return None


def _timing_from_metric_set(
    metric_set: object, created_at: str | None
) -> tuple[str | None, str | None, int | None]:
    if not isinstance(metric_set, dict):
        return (None, None, None)
    resolved_at = metric_set.get("solved_at")
    reopens = metric_set.get("reopens")
    reopen_count: int | None = None
    if reopens is not None:
        try:
            reopen_count = int(reopens)
        except (ValueError, TypeError):
            reopen_count = None
    first_response_at: str | None = None
    reply = metric_set.get("reply_time_in_minutes")
    if created_at and isinstance(reply, dict) and reply.get("calendar") is not None:
        try:
            base = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            first_response_at = (
                (base + timedelta(minutes=int(reply["calendar"]))).astimezone(UTC).isoformat()
            )
        except (ValueError, TypeError):
            first_response_at = None
    return (
        str(resolved_at) if resolved_at else None,
        first_response_at,
        reopen_count,
    )


def map_ticket_to_row(ticket: dict[str, object]) -> ConversationRow | None:
    """Map one Zendesk ticket to a conversation row, or None to skip it."""
    external_id = ticket.get("external_id")
    external_id_str = str(external_id) if external_id else None
    raw_tags = ticket.get("tags") or []
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    csat = _csat_from_tags(tags)
    nps = _nps_from_tags(tags)
    if external_id_str is None and csat is None and nps is None:
        return None
    status = str(ticket.get("status") or "")
    created = ticket.get("created_at")
    updated = ticket.get("updated_at")

    # Derive dimension fields from tags
    category = _first_tag(tags, _CATEGORY_TAG)
    subcategory = _first_tag(tags, _SUBCAT_TAG)
    department = _first_tag(tags, _DEPT_TAG)
    sla_raw = _first_tag(tags, _SLA_TAG)
    sla_minutes = int(sla_raw) if sla_raw is not None else None
    assignee = ticket.get("assignee_id")
    agent_id = str(assignee) if assignee is not None else None
    pic = _first_tag(tags, _PIC_TAG) or agent_id
    # P8 task 5: an NPS-bearing row is attributed to the agent stamped AT
    # SURVEY-ANSWER TIME (the nps_agent_<id> tag), not the ticket's current
    # assignee -- see _NPS_AGENT_TAG's comment above.
    if nps is not None:
        agent_id = _first_tag(tags, _NPS_AGENT_TAG) or agent_id
    division = CATEGORY_TO_DIVISION.get(category.lower()) if category else None

    resolved_at, first_response_at, reopen_count = _timing_from_metric_set(
        ticket.get("metric_set"), str(created) if created else None
    )

    return ConversationRow(
        conversation_id=str(ticket.get("id")),
        channel=channel_from_external_id(external_id_str),
        created_at=str(created) if created else None,
        updated_at=str(updated) if updated else None,
        status=status,
        resolved_by=_resolved_by(status),
        csat_score=csat,
        nps_score=nps,
        category=category,
        subcategory=subcategory,
        division=division,
        department=department,
        pic=pic,
        agent_id=agent_id,
        sla_minutes=sla_minutes,
        sla_deadline=_sla_deadline(str(created) if created else None, sla_minutes),
        first_response_at=first_response_at,
        resolved_at=resolved_at,
        reopen_count=reopen_count,
    )


# --- Chatwoot conversation -> conversation-row mapping ---------------------------
# A Chatwoot *conversation* is the unit of work (there is no ticket object). The
# AI classification is written back onto it as LABELS by ChatwootAdapter using the
# same tag-name convention parsed above (``category_*``, ``subcat_*``,
# ``division_*``, ``dept_*``, ``sla_<int>``). Timestamps are unix epoch seconds.
# A Chatwoot status of ``resolved`` means the AI/agent closed it; ``open`` /
# ``pending`` / ``snoozed`` mean a human is still handling it.
_CHATWOOT_AGENT_STATUSES = {"open", "pending", "snoozed"}


def _epoch_to_iso(value: object) -> str | None:
    """Convert a Chatwoot unix-epoch-seconds timestamp to an ISO-8601 string."""
    if value is None or not isinstance(value, (int, float, str)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    except (ValueError, TypeError, OSError):
        return None


def _chatwoot_source_id(conv: dict[str, object]) -> str | None:
    """Best-effort recover the source_id (== session_id) for channel inference.

    Chatwoot exposes it under a few shapes depending on the API surface; try the
    common ones. Falls back to None (→ channel "Other") when unavailable.
    """
    for key in ("source_id",):
        v = conv.get(key)
        if v:
            return str(v)
    meta = conv.get("meta")
    if isinstance(meta, dict):
        sender = meta.get("sender")
        if isinstance(sender, dict):
            ident = sender.get("identifier")
            if ident:
                return str(ident)
    add = conv.get("additional_attributes")
    if isinstance(add, dict):
        v = add.get("source_id") or add.get("session_id")
        if v:
            return str(v)
    return None


# Chatwoot channel types -> report channel. Used only when the sender
# identifier carries no session-id prefix (`channel_from_external_id` ==
# "Other"): proton's Twilio-WhatsApp and Email inboxes never set
# `meta.sender.identifier`, so every one of their rows used to read "Other".
# `Channel::Api` is deliberately absent -- an API inbox can front any medium,
# and its identifier prefix is the only signal of which.
_CHANNEL_BY_CHATWOOT_TYPE = {
    "Channel::Whatsapp": "WhatsApp",
    "Channel::Email": "Email",
    "Channel::WebWidget": "Web",
    "Channel::FacebookPage": "Facebook",
    "Channel::Instagram": "Instagram",
    "Channel::Telegram": "Telegram",
    "Channel::Line": "Line",
    "Channel::Sms": "SMS",
}


def _chatwoot_channel_type(conv: dict[str, object]) -> str | None:
    meta = conv.get("meta")
    if isinstance(meta, dict) and meta.get("channel"):
        return str(meta["channel"])
    return None


def _chatwoot_channel(
    conv: dict[str, object], source_id: str | None, inbox: dict[str, object] | None
) -> str:
    """Report channel for a Chatwoot conversation.

    The identifier prefix wins (it is how the API inbox distinguishes the
    media it fronts). Otherwise the Chatwoot channel type decides -- from the
    conversation's ``meta.channel``, else the inbox's ``channel_type``. A
    ``Channel::TwilioSms`` inbox is WhatsApp or SMS depending on the inbox's
    ``medium``, which only the inbox payload carries; without it, "SMS".
    """
    by_prefix = channel_from_external_id(source_id)
    if by_prefix != "Other":
        return by_prefix
    inbox = inbox if isinstance(inbox, dict) else {}
    ctype = _chatwoot_channel_type(conv) or (
        str(inbox["channel_type"]) if inbox.get("channel_type") else None
    )
    if ctype == "Channel::TwilioSms":
        return "WhatsApp" if str(inbox.get("medium") or "").lower() == "whatsapp" else "SMS"
    return _CHANNEL_BY_CHATWOOT_TYPE.get(ctype or "", "Other")


def _first_reply_iso(value: object, created_iso: str | None) -> str | None:
    """``first_reply_created_at`` as ISO, or None when there is no reply.

    Chatwoot serialises "no first reply yet" as ``0``, not null. Mapped
    naively that is 1970-01-01, and every unanswered case contributed about
    -29 million minutes to the first-response averages. A reply that predates
    the conversation is equally impossible and is dropped the same way.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if float(value) <= 0:  # type: ignore[arg-type]
            return None
    except (TypeError, ValueError):
        return None
    iso = _epoch_to_iso(value)
    if iso and created_iso and iso < created_iso:
        return None
    return iso


def _chatwoot_labels(conv: dict[str, object]) -> list[str]:
    raw = conv.get("labels")
    if isinstance(raw, list):
        return [str(t) for t in raw]
    return []


def _chatwoot_agent_id(conv: dict[str, object]) -> str | None:
    meta = conv.get("meta")
    if not isinstance(meta, dict):
        return None
    assignee = meta.get("assignee")
    if isinstance(assignee, dict) and assignee.get("id") is not None:
        return str(assignee["id"])
    return None


def _chatwoot_sla_minutes(conv: dict[str, object], labels: list[str]) -> int | None:
    """Prefer the sla_<int> label; fall back to the custom_attributes value."""
    sla_raw = _first_tag(labels, _SLA_TAG)
    if sla_raw is not None:
        return int(sla_raw)
    ca = conv.get("custom_attributes")
    if isinstance(ca, dict) and ca.get("sla_minutes") is not None:
        try:
            return int(ca["sla_minutes"])
        except (ValueError, TypeError):
            return None
    return None


def _case_field(custom_attrs: dict, name: str) -> str | None:
    """One new case attribute, normalised, or None.

    A value the validator rejects maps to None rather than raising. The sync
    loads thousands of rows per run; letting one malformed attribute abort the
    row would drop every conversation after it in the batch, which is a far
    worse outcome than one missing cell.
    """
    raw = custom_attrs.get(name)
    if raw is None:
        return None
    try:
        return validate_case_field(name, raw)
    except InvalidCaseField as exc:
        _log.info("case_field_dropped", field=name, error=str(exc))
        return None


def _optional_bool(value: object) -> bool | None:
    """Coerce a Chatwoot custom-attribute value to bool, preserving absence.

    Chatwoot round-trips custom attributes as strings often enough that
    trusting the JSON type drops the flag on real tenants -- but `bool("false")`
    is True, so the string forms have to be read explicitly. Anything
    unrecognised returns None ("not stamped") rather than guessing, because the
    caller's whole nullability contract rests on absent staying absent.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def _chatwoot_reopen_count(conv: dict[str, object]) -> int | None:
    """Read reopen_count from the Chatwoot conversation.

    The agent service writes it to ``custom_attributes`` (``sync.py``
    ``record_conversation_status``), so that is preferred. Older rows, and any
    external write-back integration, used ``additional_attributes``; that stays
    as a fallback so past counts are not lost.

    Returns None when neither holds a valid integer -- never raises.
    """
    for key in ("custom_attributes", "additional_attributes"):
        attrs = conv.get(key)
        if not isinstance(attrs, dict):
            continue
        raw = attrs.get("reopen_count")
        if raw is None:
            continue
        try:
            return int(raw)
        except (ValueError, TypeError):
            continue
    return None


# RFP 4.59: a dealer or department must answer an escalation within 2 working
# hours. Measured with the same inbox working-hours calendar as the first
# response / resolution working minutes (business_hours.working_minutes_between).
ESCALATION_ON_TIME_WORKING_MINUTES = 120


def _iso_attr(value: object) -> str | None:
    """A normalised ISO-8601 UTC string, or None for anything unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


_TARGET_KINDS = {"dept": "department", "dealer": "dealer"}


def _escalation_targets(
    raw_targets: object, notified_at: str | None, labels: list[str]
) -> list[dict[str, Any]]:
    """The targets notified for a case, each with its own notified-at.

    Source order: the `escalation_notified_targets` record; else, for a case
    escalated before the record existed, its `dealer_`/`dept_` labels stamped
    with the case-level `escalation_notified_at` (the same legacy rule
    escalation_targets.notified_targets applies). A case with neither has no
    targets -- nothing is invented.
    """
    found: dict[tuple[str, str], str | None] = {}
    if isinstance(raw_targets, dict):
        for key, stamp in raw_targets.items():
            kind, _, slug = str(key).partition(":")
            slug = slug.strip().lower()
            if kind in _TARGET_KINDS and slug:
                found[(_TARGET_KINDS[kind], slug)] = _iso_attr(stamp) or notified_at
    elif notified_at:
        for label in labels:
            for prefix, kind in (("dealer_", "dealer"), ("dept_", "department")):
                slug = label[len(prefix) :].strip().lower() if label.startswith(prefix) else ""
                if slug:
                    found[(kind, slug)] = notified_at
    return [
        {
            "target_type": kind,
            "target": slug,
            "notified_at": stamp,
            "reply_working_minutes": None,
            "replied_on_time": None,
        }
        for (kind, slug), stamp in sorted(found.items())
        if stamp
    ]


def _escalated_to(dealer: str | None, targets: list[dict[str, Any]]) -> str:
    """`dealer` when a dealer was involved, `hq` when only an internal
    department was notified (Task 29), else `none`.

    A bare `dept_` label is NOT an escalation (routing stamps it too); only a
    notified department target -- the escalation record, or labels plus the
    case-level notified-at stamp -- counts.
    """
    if dealer or any(t["target_type"] == "dealer" for t in targets):
        return "dealer"
    if any(t["target_type"] == "department" for t in targets):
        return "hq"
    return "none"


def map_chatwoot_conversation_to_row(
    conv: dict[str, object], inbox: dict[str, object] | None = None
) -> ConversationRow | None:
    """Map one Chatwoot conversation to a conversation row, or None to skip it.

    ``inbox`` (the inbox detail payload, optional) only refines the channel --
    see ``_chatwoot_channel``. A conversation is skipped only when nothing at
    all identifies it as a real channel conversation (no identifier, no
    labels, no CSAT/NPS, no ``meta.channel``); every item the Chatwoot list
    API returns carries ``meta.channel``, so in practice nothing is skipped.

    Reads the AI-classification LABELS (not Zendesk tags), ``meta.assignee.id``
    (not ``assignee_id``), and unix-epoch timestamps. Output schema is identical
    to ``map_ticket_to_row`` so ``bigquery_schema.CONVERSATIONS_SCHEMA`` fits.
    """
    labels = _chatwoot_labels(conv)
    csat = _csat_from_tags(labels)
    nps = _nps_from_tags(labels)
    source_id = _chatwoot_source_id(conv)
    if (
        source_id is None
        and csat is None
        and nps is None
        and not labels
        and _chatwoot_channel_type(conv) is None
    ):
        return None

    status = str(conv.get("status") or "")
    created_iso = _epoch_to_iso(conv.get("created_at"))
    updated_iso = _epoch_to_iso(conv.get("last_activity_at") or conv.get("updated_at"))

    custom_attrs = conv.get("custom_attributes")
    custom_attrs = custom_attrs if isinstance(custom_attrs, dict) else {}
    category = custom_attrs.get("case_category")
    subcategory = custom_attrs.get("case_subcategory")
    case_type = custom_attrs.get("case_type")
    vehicle_model = custom_attrs.get("vehicle_model")
    department = _first_tag(labels, _DEPT_TAG)
    # Prefer an explicit division_* label; else derive it from the category.
    division = _first_tag(labels, _DIVISION_TAG) or (
        CATEGORY_TO_DIVISION.get(category.lower()) if category else None
    )
    sla_minutes = _chatwoot_sla_minutes(conv, labels)

    agent_id = _chatwoot_agent_id(conv)
    pic = _first_tag(labels, _PIC_TAG) or agent_id
    # P8 task 5: an NPS-bearing row is attributed to the agent stamped AT
    # SURVEY-ANSWER TIME (the nps_agent_<id> label), not the conversation's
    # current assignee -- see _NPS_AGENT_TAG's comment above.
    if nps is not None:
        agent_id = _first_tag(labels, _NPS_AGENT_TAG) or agent_id
    dealer = _first_tag(labels, _DEALER_TAG)
    dealer_escalated_at = custom_attrs.get("dealer_escalated_at")
    reopen_count = _chatwoot_reopen_count(conv)
    esc_notified = _iso_attr(custom_attrs.get("escalation_notified_at"))
    esc_replied = _iso_attr(custom_attrs.get("escalation_replied_at"))
    raw_targets = custom_attrs.get("escalation_notified_targets")
    esc_targets = _escalation_targets(raw_targets, esc_notified, labels)

    # Timings we can derive from the Chatwoot conversation itself:
    #  - resolved_at  ← last_activity_at when the conversation is resolved
    #  - first_response_at ← first agent reply, when Chatwoot surfaces it
    # TODO(chatwoot-timing): the exact Zendesk-style metric_set (reply/resolution
    # calendar minutes, reopen count) has no direct Chatwoot equivalent; these
    # fields stay best-effort until a richer source is wired up.
    resolved_at = updated_iso if status == "resolved" else None
    first_response_at = _first_reply_iso(conv.get("first_reply_created_at"), created_iso)

    return ConversationRow(
        conversation_id=str(conv.get("id")),
        channel=_chatwoot_channel(conv, source_id, inbox),
        created_at=created_iso,
        updated_at=updated_iso,
        status=status,
        resolved_by="agent" if status in _CHATWOOT_AGENT_STATUSES else "bot",
        csat_score=csat,
        nps_score=nps,
        category=category,
        subcategory=subcategory,
        division=division,
        department=department,
        pic=pic,
        agent_id=agent_id,
        sla_minutes=sla_minutes,
        sla_deadline=_sla_deadline(created_iso, sla_minutes),
        first_response_at=first_response_at,
        resolved_at=resolved_at,
        reopen_count=reopen_count,
        dealer=dealer,
        dealer_escalated_at=dealer_escalated_at,
        case_type=case_type,
        vehicle_model=vehicle_model,
        received_in_business_hours=_optional_bool(custom_attrs.get("received_in_business_hours")),
        received_at_local=(
            str(custom_attrs["received_at_local"])
            if custom_attrs.get("received_at_local")
            else None
        ),
        case_detail=_case_field(custom_attrs, "case_detail"),
        case_state=_case_field(custom_attrs, "case_state"),
        # Derived from the label, not read from an attribute: the dealer label
        # is what actually routed the escalation, so it cannot disagree with
        # itself. "hq" is unreachable by construction until Q5 is answered.
        escalated_to=_escalated_to(dealer, esc_targets),
        vehicle_plate=_case_field(custom_attrs, "vehicle_plate"),
        vehicle_chassis=_case_field(custom_attrs, "vehicle_chassis"),
        purchased_from_dealer=_case_field(custom_attrs, "purchased_from_dealer"),
        delay_reason=_case_field(custom_attrs, "delay_reason"),
        wip_issue=_case_field(custom_attrs, "wip_issue"),
        wip_action_taken=_case_field(custom_attrs, "wip_action_taken"),
        wip_next_action=_case_field(custom_attrs, "wip_next_action"),
        temp_close_reason=_case_field(custom_attrs, "temp_close_reason"),
        labels=list(labels),
        escalation_notified_at=esc_notified,
        escalation_replied_at=esc_replied,
        escalation_notified_targets=(
            json.dumps(raw_targets, sort_keys=True) if isinstance(raw_targets, dict) else None
        ),
        escalation_targets=esc_targets,
    )


def apply_working_hours(row: ConversationRow, inbox: dict[str, object] | None) -> ConversationRow:
    """Return a copy of row with first_response_working_minutes/
    resolution_working_minutes computed. inbox=None (hours fetch failed or
    inbox has no hours configured) -> plain calendar-time minutes, per this
    plan's fallback rule (never leaves these fields silently None when the
    underlying timestamps exist)."""

    def _minutes(start_iso: str | None, end_iso: str | None) -> int | None:
        if not start_iso or not end_iso:
            return None
        start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        end = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        if inbox is None:
            return max(0, int((end - start).total_seconds() // 60))
        return working_minutes_between(start, end, inbox)

    # Task 28: the reply clock runs from when THAT target was notified. The
    # reply stamp is case-level (the first real answer from any dealer/PIC), so
    # it counts for a target only if it came after the target was notified.
    targets: list[dict[str, Any]] = []
    for target in row.escalation_targets:
        minutes: int | None = None
        if row.escalation_replied_at and datetime.fromisoformat(
            row.escalation_replied_at
        ) >= datetime.fromisoformat(target["notified_at"]):
            minutes = _minutes(target["notified_at"], row.escalation_replied_at)
        targets.append(
            {
                **target,
                "reply_working_minutes": minutes,
                "replied_on_time": minutes is not None
                and minutes <= ESCALATION_ON_TIME_WORKING_MINUTES,
            }
        )

    return replace(
        row,
        first_response_working_minutes=_minutes(row.created_at, row.first_response_at),
        resolution_working_minutes=_minutes(row.created_at, row.resolved_at),
        escalation_targets=targets,
    )
