"""Approved WhatsApp templates for the system's own alerts (RFP 3.2.2, 4.33).

Why: WhatsApp rejects free text outside the recipient's 24-hour window (Twilio
error 63016), and a PIC, dealer or manager rarely writes to the Proton number,
so an alert sent as free text would not arrive in production. A template
message (Twilio ``ContentSid``) is delivered at any time.

Contract with the call sites:
  * ``whatsapp_template_sids_json`` maps a key in ``TEMPLATE_KEYS`` to a Twilio
    content SID. Empty (the default) means no key resolves, so every alert keeps
    going out as free text, byte-identical to before.
  * When a key resolves the caller sends the template ONLY. A failed template
    send is never retried as free text: outside the window free text fails
    anyway, inside it the template would have been delivered.
  * A malformed config (bad JSON, not an object, non-string values) means every
    key "doesn't resolve". It is logged once per distinct value and never raises.

Privacy: PIC and dealer variables carry the case number, category, dealer and
CRM link only -- never the customer's phone or name. Variable values are never
logged.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import structlog

from chatbot.features.chat.crm_links import crm_case_link as _crm_case_link

_log = structlog.get_logger(__name__)

# dealer_alert is RESERVED: it has a builder but no send site yet (the planned
# dealer WhatsApp reminders will use it). Do not register it with Meta until then.
TEMPLATE_KEYS = frozenset(
    {"pic_alert", "dealer_alert", "sla_alert", "agent_unavailable_alert", "ladder_reminder"}
)

# WhatsApp rejects a template variable over 1,024 characters or containing a
# line break (or tab / 4+ consecutive spaces).
VARIABLE_LIMIT = 1024

# Distinct raw config values already reported as malformed (log once, not per send).
_reported_bad_config: set[str] = set()


@dataclass(frozen=True)
class TemplateMessage:
    content_sid: str
    variables: dict[str, str] = field(default_factory=dict)
    # Which alert this is and which case it is about. Real sends ignore both; the
    # mock sender (whatsapp_mock.py) uses them to render the draft body and to pick
    # the case that gets the private note. Empty conv_id = an account-wide alert.
    key: str = ""
    conv_id: str = ""


# Draft bodies, one per key, for the mock sender and for the Meta submission once
# Proton's account is connected. pic_alert and ladder_reminder are the approved
# wording; the others are drafts. Variables are {{1}}.. in the order each builder
# below documents.
DRAFT_BODIES: dict[str, str] = {
    "pic_alert": (
        "Proton CRM: case #{{1}} ({{2}}) has been escalated to you. Dealer: {{3}}. "
        "Open the case here: {{4}} and reply to the escalation email when done."
    ),
    "dealer_alert": (
        "Proton CRM: case #{{1}} ({{2}}) has been escalated to you. Dealer: {{3}}. "
        "Open the case here: {{4}} and reply to the escalation email when done."
    ),
    "sla_alert": "Proton CRM: SLA alert on case #{{1}}. State: {{2}}. {{3}}",
    "agent_unavailable_alert": "Proton CRM: {{1}}",
    "ladder_reminder": (
        "Proton CRM reminder, stage {{1}}: case #{{2}} (dealer {{3}}) has been waiting "
        "{{4}} working hours for a reply. Open it here: {{5}} and reply to the escalation email."
    ),
}


def render(key: str, variables: dict[str, str]) -> str:
    """The draft body for `key` with {{n}} replaced from `variables`."""
    text = DRAFT_BODIES.get(key, "")
    for name, value in variables.items():
        text = text.replace("{{" + name + "}}", value)
    return text


def clean_variable(value: object) -> str:
    """One WhatsApp-safe template variable: single line, at most 1,024 chars."""
    text = "" if value is None else str(value)
    text = " ".join(text.replace("\t", " ").split())  # drops \r \n and runs of spaces
    # WhatsApp rejects an empty variable, so blank becomes a dash.
    return text[:VARIABLE_LIMIT] or "-"


def _parse_sids(raw: str) -> dict[str, str] | None:
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        data: Any = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        return data
    if raw not in _reported_bad_config:
        _reported_bad_config.add(raw)
        _log.error("whatsapp_template_sids_invalid")
    return None


def resolve(settings: Any, key: str) -> str | None:
    """The content SID for `key`, or None when unconfigured or config is bad."""
    if getattr(settings, "whatsapp_alerts_mock_enabled", False) is True and key in TEMPLATE_KEYS:
        # Mock mode needs no Twilio SID: the sender never calls Twilio.
        return f"MOCK_{key}"
    sids = _parse_sids(getattr(settings, "whatsapp_template_sids_json", "") or "")
    if not sids:
        return None
    sid = sids.get(key, "").strip()
    return sid or None


def build(
    settings: Any, key: str, values: list[object], conv_id: str = ""
) -> TemplateMessage | None:
    """A TemplateMessage for `key` with `values` as {{1}}, {{2}}, ... or None.

    None means "send today's free text instead"; the miss is logged (key only).
    """
    sid = resolve(settings, key)
    if sid is None:
        _log.info("whatsapp_template_missing", key=key)
        return None
    return TemplateMessage(
        content_sid=sid,
        variables={str(i): clean_variable(v) for i, v in enumerate(values, start=1)},
        key=key,
        conv_id=conv_id,
    )


def crm_case_link(settings: Any, conv_id: str) -> str:
    """Public CRM link to the case, or "-" when crm_public_url is unset.

    Thin wrapper over crm_links.crm_case_link (which returns None): the
    template variable must never be empty, so a missing link renders "-".
    """
    return _crm_case_link(settings, conv_id) or "-"


def pic_alert(
    settings: Any, *, conv_id: str, category: str | None, dealer: str | None
) -> TemplateMessage | None:
    """{{1}} case, {{2}} category, {{3}} dealer, {{4}} CRM link. No customer data."""
    return build(
        settings,
        "pic_alert",
        [conv_id, category or "-", dealer or "-", crm_case_link(settings, conv_id)],
        conv_id=conv_id,
    )


def dealer_alert(
    settings: Any, *, conv_id: str, category: str | None, dealer: str | None
) -> TemplateMessage | None:
    """Same shape and privacy rule as pic_alert, for the dealer recipient."""
    return build(
        settings,
        "dealer_alert",
        [conv_id, category or "-", dealer or "-", crm_case_link(settings, conv_id)],
        conv_id=conv_id,
    )


def sla_alert(settings: Any, *, conv_id: str, state: str, remark: str) -> TemplateMessage | None:
    """{{1}} case, {{2}} SLA state, {{3}} remark."""
    return build(settings, "sla_alert", [conv_id, state, remark], conv_id=conv_id)


def agent_unavailable_alert(settings: Any, *, text: str) -> TemplateMessage | None:
    """{{1}} the one-line unavailability summary."""
    return build(settings, "agent_unavailable_alert", [text])


def ladder_reminder(
    settings: Any, *, conv_id: str, label: str, dealer: str | None, elapsed_working_hours: float
) -> TemplateMessage | None:
    """{{1}} stage, {{2}} case, {{3}} dealer, {{4}} working hours, {{5}} CRM link.

    No customer data. Without a ``ladder_reminder`` SID this is None and the
    caller skips: a ladder reminder is never sent as free text.
    """
    return build(
        settings,
        "ladder_reminder",
        [
            label or "ESCALATION",
            conv_id,
            dealer or "-",
            f"{elapsed_working_hours:.1f}",
            crm_case_link(settings, conv_id),
        ],
        conv_id=conv_id,
    )
