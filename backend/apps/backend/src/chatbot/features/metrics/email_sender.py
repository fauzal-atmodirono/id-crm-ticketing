"""Reusable bare SMTP email sender (Phase 2, item 13).

Splits the transport concern out of SmtpEmailReport so escalation emails
(To + CC + case summary) and scheduled metric reports can both use the same
underlying send path.
"""
from __future__ import annotations

from collections.abc import Callable
from email.message import EmailMessage
from smtplib import SMTP
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

Attachment = tuple[str, bytes, str]  # (filename, content, mimetype)


def blocked_recipients(settings: Settings) -> set[str]:
    """Addresses this service must never send to, whatever the config says.

    A last line of defence, deliberately enforced at the transport rather than
    at each caller: a routing record, an env var, a stale automation rule and a
    hand-typed CC are four different ways to aim mail at a dead address, and
    only the transport sees all four.

    The cost of getting this wrong is not a bounce. Sustained delivery failures
    to a non-existent domain are what gets the sending Gmail account
    rate-limited or suspended, which takes every real escalation down with it.
    """
    raw = getattr(settings, "email_blocked_recipients", "") or ""
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


_blocked = blocked_recipients  # alias kept for existing internal callers


class SmtpEmailSender:
    """Sends a single email (To + CC + optional attachments) via STARTTLS SMTP.

    No-op when ``smtp_host`` is empty or ``to`` is empty — callers must never
    need to guard these conditions themselves.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        smtp_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        self._s = settings
        self._smtp = smtp_factory or SMTP

    def send(
        self,
        to: list[str],
        cc: list[str],
        subject: str,
        body: str,
        attachments: list[Attachment],
        *,
        reply_to: str | None = None,
        in_reply_to: str | None = None,
        html: str | None = None,
    ) -> bool:
        """Send an email synchronously. Never raises; logs errors.

        Returns True only when the SMTP server accepted the message, False when
        there was nothing to send (no recipients, no host, all blocked), the
        message could not be built (a header with CR/LF, a bad attachment --
        this used to raise) or the send raised. Every escalation leg reads it
        (escalation_notifier: a False is a failed leg); the SLA, presence and
        report mailers ignore it.

        ``html`` adds a text/html alternative next to the plain ``body``, so a
        client that cannot render HTML still gets the same facts.

        ``reply_to`` carries the escalation correlation token (see
        escalation_notifier); omitted by default so existing callers produce
        byte-identical mail.

        ``in_reply_to`` is the RFC Message-ID of the mail this one answers.
        Chatwoot keeps it on the inbound message's ``source_id``. Setting it
        (plus ``References``) is what makes the customer acknowledgement land
        inside the customer's own thread instead of arriving as a new one
        from a stranger called "Support". Angle brackets are added when the
        caller's value lacks them, because Chatwoot stores the id bare and an
        unbracketed header is not a valid msg-id.
        """
        if not to or not self._s.smtp_host:
            return False

        blocked = _blocked(self._s)
        if blocked:
            to = [a for a in to if a.strip().lower() not in blocked]
            cc = [a for a in cc if a.strip().lower() not in blocked]
            if not to:
                # Every recipient was blocked: there is no mail to send, and
                # promoting a CC into the To line would defeat the block.
                _log.warning("email_send_blocked", subject=subject)
                return False

        # Construction is inside the guard: a header value with CR/LF (a contact
        # name from Chatwoot, say) makes EmailMessage raise, and send() must not.
        try:
            msg = EmailMessage()
            msg["From"] = self._s.smtp_from
            msg["To"] = ", ".join(to)
            if cc:
                msg["Cc"] = ", ".join(cc)
            if reply_to:
                msg["Reply-To"] = reply_to
            if in_reply_to:
                token = in_reply_to.strip()
                if not token.startswith("<"):
                    token = f"<{token}>"
                msg["In-Reply-To"] = token
                # Gmail and Outlook thread on References; In-Reply-To alone is
                # honoured inconsistently. One id is a valid References chain.
                msg["References"] = token
            msg["Subject"] = subject
            msg.set_content(body)
            if html is not None:
                msg.add_alternative(html, subtype="html")
            for filename, content, mimetype in attachments:
                maintype, _, subtype = mimetype.partition("/")
                msg.add_attachment(
                    content,
                    maintype=maintype or "application",
                    subtype=subtype or "octet-stream",
                    filename=filename,
                )
            with self._smtp(self._s.smtp_host, self._s.smtp_port) as smtp:
                smtp.starttls()
                if self._s.smtp_user:
                    smtp.login(self._s.smtp_user, self._s.smtp_password)
                smtp.send_message(msg)
            _log.info("email_sent", to_count=len(to), cc_count=len(cc), subject=subject)
            return True
        except Exception as exc:
            _log.warning("email_send_failed", subject=subject, error=str(exc))
            return False
