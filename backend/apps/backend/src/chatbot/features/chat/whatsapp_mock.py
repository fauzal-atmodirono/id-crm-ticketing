"""Mock sender for STAFF WhatsApp alerts (MOM 11 Dec #12, #13).

Why: staff alert templates must be registered under Proton's own Meta Business
account, which is not connected yet. Until it is, the CRM shows Proton every
alert it WOULD send, as a private note on the case, and sends nothing.

The seam: every staff WhatsApp site (PIC alert from the AI and the human
escalation path, the PIC leg and ladder reminders via escalation_whatsapp, SLA
alerts, the agent-unavailable alert) takes a sender with Twilio's
``send_template`` / ``send_template_checked`` / ``send_message`` surface.
``build_staff_whatsapp_sender`` returns the real adapter, or this mock when
``whatsapp_alerts_mock_enabled`` is on. Call sites hold no ``if mock`` checks.

Customer-facing WhatsApp (chat replies, lifecycle, CSAT) is wired to the real
adapter in main.py and never sees this class.

Privacy: the note carries the role and the last 3 digits of the number only; the
rendered text is the template's own variables (no customer name or phone).
Fail-open: a failed note is logged, never raised.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from chatbot.features.chat import whatsapp_templates

_log = structlog.get_logger(__name__)

MOCK_HEADER = "📱 WhatsApp alert — MOCK, not sent (waiting for Proton's Meta approval)"

_ROLES = {
    "pic_alert": "PIC",
    "dealer_alert": "Dealer",
    "sla_alert": "SLA watcher",
    "agent_unavailable_alert": "Admin",
    "ladder_reminder": "Escalation contact",
}

NotePoster = Callable[[str, str], Awaitable[Any]]


def mask_number(raw: str) -> str:
    """'+•••••••123' style: a plus sign, then dots, then only the last 3 digits.

    The country code is hidden too. No digits at all gives '•••'.
    """
    digits = "".join(c for c in raw.removeprefix("whatsapp:") if c.isdigit())
    if not digits:
        return "•••"
    return "+" + "•" * max(len(digits) - 3, 0) + digits[-3:]


class WhatsAppAlertMock:
    # Read by send_escalation_whatsapp: a mocked send is reported "mock", not "sent",
    # so no audit row calls it delivered.
    mocked = True

    def __init__(self, note_poster: NotePoster | None) -> None:
        self._post = note_poster

    async def _record(self, to: str, key: str, conv_id: str, text: str, role: str) -> None:
        if not any(c.isdigit() for c in to):
            _log.info("whatsapp_alert_mock_skipped_no_number", template=key, role=role)
            return
        masked = mask_number(to)
        if not conv_id or self._post is None:
            _log.info(
                "whatsapp_alert_mock_no_case",
                template=key,
                role=role,
                to=masked,
            )
            return
        note = f"{MOCK_HEADER}\nTo: {role} {masked}\nTemplate: {key}\n{text}"
        try:
            await self._post(conv_id, note)
        except Exception as exc:  # a mock note must never break an alert path
            _log.warning(
                "whatsapp_alert_mock_note_failed", template=key, conv_id=conv_id,
                error=type(exc).__name__,
            )

    async def send_template_checked(
        self, to: str, template: whatsapp_templates.TemplateMessage
    ) -> bool:
        key = template.key or "unknown"
        await self._record(
            to,
            key,
            template.conv_id,
            whatsapp_templates.render(key, template.variables),
            _ROLES.get(key, "Staff"),
        )
        return True

    async def send_template(self, to: str, template: whatsapp_templates.TemplateMessage) -> None:
        await self.send_template_checked(to, template)

    async def send_message(
        self, conversation_id: str, text: str, media_url: str | None = None
    ) -> None:
        # Free-text staff fallback: it carries no case, so one log line only.
        del media_url  # staff alerts never carry media
        await self._record(conversation_id, "free_text", "", text, "Staff")


def build_staff_whatsapp_sender(
    settings: Any, twilio_adapter: Any, *, note_poster: NotePoster | None = None
) -> Any:
    """The sender for staff alerts: the mock when the flag is on, else `twilio_adapter`."""
    if getattr(settings, "whatsapp_alerts_mock_enabled", False) is True:
        _log.info("whatsapp_alerts_mock_enabled")
        return WhatsAppAlertMock(note_poster)
    return twilio_adapter
