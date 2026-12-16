"""EmailReportPort: send the metrics report as an email with attachments."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from chatbot.features.metrics.email_sender import Attachment, SmtpEmailSender

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)


class EmailReportPort(Protocol):
    def send_report(
        self, recipients: list[str], subject: str, body: str, attachments: list[Attachment]
    ) -> None: ...


class MockEmailReport:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_report(
        self, recipients: list[str], subject: str, body: str, attachments: list[Attachment]
    ) -> None:
        self.sent.append(
            {"recipients": recipients, "subject": subject, "body": body, "attachments": attachments}
        )


class SmtpEmailReport:
    def __init__(
        self, settings: Settings, *, smtp_factory: Callable[[str, int], Any] | None = None
    ) -> None:
        self._s = settings
        self._sender = SmtpEmailSender(settings, smtp_factory=smtp_factory)

    def send_report(
        self, recipients: list[str], subject: str, body: str, attachments: list[Attachment]
    ) -> None:
        self._sender.send(to=recipients, cc=[], subject=subject, body=body, attachments=attachments)
        _log.info("metrics_report_email_sent", recipients=len(recipients))


def build_email_report_port(settings: Settings) -> EmailReportPort:
    if settings.report_enabled and settings.smtp_host:
        return SmtpEmailReport(settings)
    return MockEmailReport()


def build_monthly_email_port(settings: Settings) -> EmailReportPort:
    """Port for the monthly report: same SMTP host/credentials; mock unless enabled."""
    if settings.monthly_report_email_enabled and settings.smtp_host:
        return SmtpEmailReport(settings)
    return MockEmailReport()


def build_weekly_email_port(settings: Settings) -> EmailReportPort:
    """Port for the weekly report: same SMTP host/credentials, optional From override."""
    if settings.weekly_report_email_enabled and settings.smtp_host:
        if settings.weekly_report_smtp_from:
            settings = settings.model_copy(update={"smtp_from": settings.weekly_report_smtp_from})
        return SmtpEmailReport(settings)
    return MockEmailReport()
