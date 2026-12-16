"""One guarded sender for escalation WhatsApp templates (E1).

Every safety rule lives here so the ladder sweep and ``notify_targets`` cannot
drift apart: flag, dry run, template-only (never free text, Twilio 63016
outside the 24-hour window), never the customer's own number, and fail-open
(a WhatsApp problem never raises into the email leg).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog

from chatbot.features.chat.whatsapp_numbers import (
    invalid_numbers,
    normalize_e164,
    split_numbers,
    valid_numbers,
)
from chatbot.features.chat.whatsapp_templates import TemplateMessage
from chatbot.features.privacy.pii import mask_recipient

_log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class WhatsAppResult:
    # "disabled" | "no_recipients" | "dry_run" | "no_template" | "no_twilio" | "sent"
    # | "mock" (the mock sender took it: nothing was sent, never audit it as delivered)
    status: str
    numbers: list[str]  # E.164 numbers sent to, or that would be in a dry run
    dropped: int  # invalid entries + the customer's own number


async def send_escalation_whatsapp(
    settings: Any,
    twilio: Any,
    *,
    conv_id: str,
    leg: str,
    numbers: list[str],
    template: TemplateMessage | None,
    customer_phone: str | None,
    dry_run: bool,
) -> WhatsAppResult:
    """Send *template* to each usable number. Never raises, never sends free text."""
    if not getattr(settings, "escalation_whatsapp_enabled", False):
        return WhatsAppResult("disabled", [], 0)

    try:
        raw = split_numbers(list(numbers))
        valid = valid_numbers(raw)
        customer = normalize_e164(customer_phone) if customer_phone else None
        targets = [n for n in valid if n != customer]
        dropped = len(invalid_numbers(raw)) + (len(valid) - len(targets))
    except Exception:
        _log.warning("escalation_whatsapp_bad_input", conv_id=conv_id, leg=leg)
        return WhatsAppResult("no_recipients", [], 0)

    if not targets:
        _log.info("escalation_whatsapp_no_recipients", conv_id=conv_id, leg=leg, dropped=dropped)
        return WhatsAppResult("no_recipients", [], dropped)

    if dry_run:
        _log.info(
            "escalation_whatsapp_dry_run",
            conv_id=conv_id,
            leg=leg,
            to=[mask_recipient(n) for n in targets],
            has_template=template is not None,
        )
        return WhatsAppResult("dry_run", targets, dropped)

    if template is None:
        _log.info("escalation_whatsapp_no_template", conv_id=conv_id, leg=leg)
        return WhatsAppResult("no_template", [], dropped)

    if twilio is None:
        _log.info("escalation_whatsapp_no_twilio", conv_id=conv_id, leg=leg)
        return WhatsAppResult("no_twilio", [], dropped)

    sent: list[str] = []
    for number in targets:
        try:
            # The checked send reports Twilio's verdict: only a 2xx counts as sent,
            # so a rejected template is never audited as delivered.
            if await twilio.send_template_checked("whatsapp:" + number, template):
                sent.append(number)
            else:
                _log.warning(
                    "escalation_whatsapp_send_failed",
                    conv_id=conv_id,
                    leg=leg,
                    to=mask_recipient(number),
                    error="rejected",
                )
        except Exception as exc:
            _log.warning(
                "escalation_whatsapp_send_failed",
                conv_id=conv_id,
                leg=leg,
                to=mask_recipient(number),
                error=type(exc).__name__,
            )
    if getattr(twilio, "mocked", False) is True:
        return WhatsAppResult("mock", sent, dropped)
    return WhatsAppResult("sent", sent, dropped)
