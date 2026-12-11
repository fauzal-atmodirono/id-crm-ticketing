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
from chatbot.features.chat.csat import UNATTRIBUTED_AGENT
from chatbot.features.chat.escalation_targets import notified_targets, parse_targets
from chatbot.features.metrics.bigquery_schema import AI_DRAFT_OUTCOMES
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
# Task 31: the CSAT sibling, `csat.record_csat_agent_attribution`. The survey
# after a human-handled phone call stamps the agent who ANSWERED the call, who
# need not be the assignee; a CSAT-bearing row is attributed to it the same
# way. Nothing else writes it, so every other row is unchanged. Both agent
# tags may carry `csat.UNATTRIBUTED_AGENT` (see `_rated_agent`).
_CSAT_AGENT_TAG = re.compile(r"^csat_agent_(.+)$")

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
    # Task 28 fix 1: which notified target answered, as JSON text
    # ({"dealer:kl": "<iso>"}), written by agent/app/services/escalation_replies.py
    # on every real reply from a sender who belongs to exactly one notified
    # target. Absent on a case nobody has answered since that agent shipped.
    escalation_replied_targets: str | None = None
    # Task 33 (RFP 4.56-4): the AI's own handoff, stamped once by the agent
    # service (agent/app/services/ai_handoff_reason.py) as a short code. None
    # on a case the AI never handed off -- including every human escalation.
    ai_handoff_reason: str | None = None
    ai_handoff_at: str | None = None
    # Task 33 (RFP 4.56-5): what happened to the latest suggest-mode AI draft
    # (agent/app/services/ai_draft_outcome.py): as_is / edited / discarded,
    # and the word-level similarity of the human reply (None for a draft
    # discarded at resolve). None on a case with no judged draft.
    ai_draft_outcome: str | None = None
    ai_draft_similarity: float | None = None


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


def _rated_agent(tags: list[str], pattern: re.Pattern[str], assignee: str | None) -> str | None:
    """The agent a rating is attributed to: its attribution tag when there is
    one, else the assignee. Task 31 fix 1: the `unattributed` stamp means the
    survey could not tell who answered, so the row gets NO agent (Unassigned
    in the views) rather than falling back to an assignee who need not have
    taken the call."""
    tagged = _first_tag(tags, pattern)
    if tagged is None:
        return assignee
    return None if tagged == UNATTRIBUTED_AGENT else tagged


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
        agent_id = _rated_agent(tags, _NPS_AGENT_TAG, agent_id)
    elif csat is not None:
        agent_id = _rated_agent(tags, _CSAT_AGENT_TAG, agent_id)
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
_KEY_KIND = {"department": "dept", "dealer": "dealer"}


def _loads(raw: object) -> object:
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _replied_targets(raw: object) -> dict[str, str]:
    """`escalation_replied_targets` as {key: normalised ISO}; malformed -> {}."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, stamp in raw.items():
        kind, _, slug = str(key).strip().lower().partition(":")
        iso = _iso_attr(stamp)
        if kind in _TARGET_KINDS and slug.strip() and iso:
            out[f"{kind}:{slug.strip()}"] = iso
    return out


def _escalation_targets(
    attrs: dict[str, Any], notified_at: str | None, labels: list[str]
) -> list[dict[str, Any]]:
    """The targets notified for a case, each with its own notified-at.

    Reuses `escalation_targets.notified_targets` (the one definition of "who
    counts as notified": the per-target record, else the `dept_`/`dealer_`
    labels of a case that carries the stamp or the `escalate` label), so the
    keys are normalised and an empty `{}` record reads exactly as it does in the
    escalation flow. A target without any notified time is dropped: nothing is
    invented. Whether a target came from the record or only from a label is not
    kept here -- `apply_working_hours` re-derives it from the raw record, and a
    label-only target is never measured.
    """
    out: list[dict[str, Any]] = []
    for key, stamp in sorted(notified_targets(attrs, labels).items()):
        kind, _, slug = key.partition(":")
        notified = _iso_attr(stamp) or notified_at
        if kind in _TARGET_KINDS and slug and notified:
            out.append(
                {
                    "target_type": _TARGET_KINDS[kind],
                    "target": slug,
                    "notified_at": notified,
                    "replied_at": None,
                    "reply_working_minutes": None,
                    "replied_on_time": None,
                }
            )
    return out


def _escalated_to(dealer: str | None, targets: list[dict[str, Any]]) -> str:
    """`dealer` when a dealer was involved, `hq` when only an internal
    department was notified (Task 29), else `none`.

    A bare `dept_` label is NOT an escalation (routing stamps it too); only a
    notified department target -- the escalation record, or labels plus the
    case-level notified-at stamp -- counts.

    Intended widening (Task 29): a dealer TARGET with no `dealer_` label now
    also counts as `dealer` (before, only the label did), so a case notified
    to a dealer through the record alone is not reported as `hq`.
    """
    if dealer or any(t["target_type"] == "dealer" for t in targets):
        return "dealer"
    if any(t["target_type"] == "department" for t in targets):
        return "hq"
    return "none"


_AI_REASON_CODE = re.compile(r"[^a-z0-9]+")


def _ai_handoff_reason(value: object) -> str | None:
    """The stamped AI handoff reason as a short snake_case code (<= 64 chars).

    The agent service writes one of a closed set of codes; an operator who
    edits the attribute by hand may not. Normalising here keeps a hand-written
    value groupable instead of one row per spelling. Empty reads as absent.
    """
    if value is None or isinstance(value, (dict, list)):
        return None
    code = _AI_REASON_CODE.sub("_", str(value).strip().lower()).strip("_")[:64]
    return code or None


def _ai_draft_outcome(value: object) -> str | None:
    code = str(value or "").strip().lower()
    return code if code in AI_DRAFT_OUTCOMES else None


def _ai_draft_similarity(value: object) -> float | None:
    """A 0..1 similarity, or None: anything else is a bad write, not a score."""
    if value is None or isinstance(value, bool):
        return None
    try:
        score = float(str(value).strip())
    except ValueError:
        return None
    return round(score, 4) if 0.0 <= score <= 1.0 else None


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
        agent_id = _rated_agent(labels, _NPS_AGENT_TAG, agent_id)
    elif csat is not None:
        agent_id = _rated_agent(labels, _CSAT_AGENT_TAG, agent_id)
    dealer = _first_tag(labels, _DEALER_TAG)
    dealer_escalated_at = custom_attrs.get("dealer_escalated_at")
    reopen_count = _chatwoot_reopen_count(conv)
    esc_notified = _iso_attr(custom_attrs.get("escalation_notified_at"))
    esc_replied = _iso_attr(custom_attrs.get("escalation_replied_at"))
    raw_targets = custom_attrs.get("escalation_notified_targets")
    raw_replied = custom_attrs.get("escalation_replied_targets")
    esc_targets = _escalation_targets(custom_attrs, esc_notified, labels)
    replied_targets = _replied_targets(raw_replied)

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
        # Derived from the escalation record, never read from the attribute:
        # what was actually notified cannot disagree with itself, and a
        # hand-set `escalated_to` (the fields PATCH accepts `hq`) is ignored.
        # `hq` = a department target and no dealer (see _escalated_to).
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
        # An empty dict is kept ("{}"): the attribute's PRESENCE marks a post-fix
        # case (the agent writes it on the first linked reply), see
        # `_measure_escalation_targets`. Only a non-dict value reads as absent.
        escalation_replied_targets=json.dumps(replied_targets, sort_keys=True)
        if isinstance(raw_replied, dict)
        else None,
        ai_handoff_reason=_ai_handoff_reason(custom_attrs.get("ai_handoff_reason")),
        ai_handoff_at=_iso_attr(custom_attrs.get("ai_handoff_at")),
        ai_draft_outcome=_ai_draft_outcome(custom_attrs.get("ai_draft_outcome")),
        ai_draft_similarity=_ai_draft_similarity(custom_attrs.get("ai_draft_similarity")),
    )


def _measure_escalation_targets(
    row: ConversationRow,
    minutes: Any,
    reply_tracking: bool,
    now: datetime | None,
) -> list[dict[str, Any]]:
    """Decide `replied_on_time` per notified target (Task 28, RFP 4.59).

    True/False only when the outcome is KNOWN; otherwise None, and None is not
    counted in the ranking's denominator (`reply_measured`):

    * the target has its own reply stamp (`escalation_replied_targets`): on time
      iff the working minutes from ITS notified time to ITS reply are <= 120. A
      stamp from before the target was notified is ignored (None);
    * the attribute `escalation_replied_targets` is PRESENT on the case (even
      empty) -> post-fix: only per-target stamps and the window decide, never the
      case-level stamp (a staff reply-all must not credit the dealer);
    * no stamp and the 120 working minutes since it was notified have passed
      (measured to sync time): a miss, False -- but only when the case has a
      per-target record and reply tracking is on (the agent that stamps replies
      is enabled by ESCALATION_REPLY_LINKING_ENABLED, so without it a missing
      stamp says nothing);
    * no stamp and the window is still open: None, not a miss;
    * a case with no per-target record, whose targets are only its labels:
      None (a label is not proof anyone was emailed);
    * a case answered before per-target stamps existed (a case-level
      `escalation_replied_at`, the attribute ABSENT): the stamp is
      credited only when exactly ONE target had been notified by then; with
      several, nobody can be credited and all are None.
    """
    if not row.escalation_targets:
        return []
    record = parse_targets(_loads(row.escalation_notified_targets))
    if not reply_tracking or not record:
        return list(row.escalation_targets)

    sync_time = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    loaded = _loads(row.escalation_replied_targets)
    # The attribute present (even `{}`) means the agent that attributes replies
    # handled this case: a missing stamp is then "did not answer", measured by
    # window. Absent means the case was answered before that agent shipped.
    post_fix = isinstance(loaded, dict)
    per_target = _replied_targets(loaded)
    case_stamp = row.escalation_replied_at
    case_stamp_dt = datetime.fromisoformat(case_stamp) if case_stamp else None

    def _key(t: dict[str, Any]) -> str:
        return f"{_KEY_KIND[t['target_type']]}:{t['target']}"

    legacy_pick: str | None = None
    if not post_fix and case_stamp_dt is not None:
        before = [
            _key(t)
            for t in row.escalation_targets
            if datetime.fromisoformat(t["notified_at"]) <= case_stamp_dt
        ]
        legacy_pick = before[0] if len(before) == 1 else None

    out: list[dict[str, Any]] = []
    for t in row.escalation_targets:
        key = _key(t)
        notified_dt = datetime.fromisoformat(t["notified_at"])
        replied_at: str | None = None
        if key in per_target:
            replied_at = per_target[key]
        elif legacy_pick == key:
            replied_at = case_stamp
        if replied_at is not None:
            if datetime.fromisoformat(replied_at) < notified_dt:
                out.append(dict(t))  # a stamp from before it was notified: unmeasurable
                continue
            mins = minutes(t["notified_at"], replied_at)
            out.append(
                {
                    **t,
                    "replied_at": replied_at,
                    "reply_working_minutes": mins,
                    "replied_on_time": mins is not None
                    and mins <= ESCALATION_ON_TIME_WORKING_MINUTES,
                }
            )
            continue
        if not post_fix and case_stamp_dt is not None:
            out.append(dict(t))  # legacy case with several candidates: unmeasurable
            continue
        waited = minutes(t["notified_at"], sync_time)
        closed = waited is not None and waited >= ESCALATION_ON_TIME_WORKING_MINUTES
        out.append({**t, "replied_on_time": False if closed else None})
    return out


def apply_working_hours(
    row: ConversationRow,
    inbox: dict[str, object] | None,
    *,
    reply_tracking: bool = False,
    now: datetime | None = None,
) -> ConversationRow:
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

    targets = _measure_escalation_targets(row, _minutes, reply_tracking, now)

    return replace(
        row,
        first_response_working_minutes=_minutes(row.created_at, row.first_response_at),
        resolution_working_minutes=_minutes(row.created_at, row.resolved_at),
        escalation_targets=targets,
    )
