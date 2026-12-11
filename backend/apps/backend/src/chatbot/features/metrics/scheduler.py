"""In-app scheduler that periodically runs the Chatwoot -> BigQuery metrics sync."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import structlog
from apscheduler.schedulers.background import BackgroundScheduler

from chatbot.features.metrics.anomaly import flag_anomalies
from chatbot.features.metrics.anomaly_thresholds_store import (
    GRAIN_DAILY,
    build_anomaly_thresholds_store,
)
from chatbot.features.metrics.export import render_pdf, render_xlsx
from chatbot.features.metrics.freshness import record_sync_completed
from chatbot.features.metrics.monthly_report import (
    fetch_monthly_report,
    last_full_month,
    render_monthly_xlsx,
)
from chatbot.features.metrics.sync import ensure_views, run_sync
from chatbot.features.metrics.weekly_report import (
    fetch_weekly_report,
    last_full_week,
    local_today,
    render_weekly_pdf,
    render_weekly_xlsx,
)

if TYPE_CHECKING:
    from chatbot.features.metrics.email_port import EmailReportPort
    from chatbot.features.metrics.period import PeriodRange
    from chatbot.features.metrics.query_port import MetricsQueryPort
    from chatbot.platform.config import Settings

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

_log = structlog.get_logger(__name__)


def start_metrics_scheduler(
    settings: Settings,
    *,
    scheduler: Any | None = None,
    job: Callable[[], object] | None = None,
) -> Any | None:
    """Start the in-app Chatwoot->BQ sync scheduler when enabled; else return None."""
    if not settings.metrics_sync_enabled:
        return None
    sched = scheduler or BackgroundScheduler()
    run = job or (lambda: run_sync_job(settings))
    sched.add_job(
        run,
        trigger="interval",
        hours=settings.metrics_sync_interval_hours,
        id="chatwoot_metrics_sync",
        next_run_time=datetime.now(UTC),  # first run shortly after startup
        replace_existing=True,
    )
    sched.start()
    _log.info(
        "metrics_sync_scheduler_started",
        interval_hours=settings.metrics_sync_interval_hours,
    )
    return sched


def run_sync_job(
    settings: Settings,
    *,
    sync: Callable[[Settings], dict[str, int]] | None = None,
    ensure: Callable[[Settings], None] | None = None,
) -> dict[str, int]:
    """Run the Chatwoot->BQ sync + refresh views. Best-effort: never raises.

    P9 task 5: a successful run stamps the freshness clock, which is what makes
    every BigQuery-backed response's `as_of` a real measurement rather than the
    request time. It is recorded AFTER both the load and the view refresh and
    only on the success path -- moving `as_of` forward for a run that failed
    would make the data older and the stamp newer at the same time, which is the
    exact misrepresentation the freshness contract exists to remove.
    """
    try:
        result = (sync or run_sync)(settings)
        (ensure or ensure_views)(settings)
        record_sync_completed()
        _log.info("metrics_sync_job_done", **result)
        return result
    except Exception as e:  # a failed scheduled run must never crash the app
        _log.error("metrics_sync_job_failed", error=str(e))
        return {}


def _daily_email_thresholds(settings: Settings) -> tuple[float, int]:
    """The daily anomaly email's (k, floor) -- the SAME values the dashboard's
    `/metrics/anomalies` uses (Task 35 fix round 1), so the page and the email
    cannot disagree. Flag off: env, and the store is never built or read. Flag
    on: the admin-edited daily thresholds, falling back to env exactly as the
    store does (unset, invalid, or a Firestore outage all resolve to env)."""
    if not settings.anomaly_thresholds_admin_enabled:
        return settings.anomaly_zscore_k, settings.anomaly_min_baseline
    resolved = asyncio.run(build_anomaly_thresholds_store(settings).resolve(GRAIN_DAILY))
    return resolved.zscore_k, resolved.min_baseline


def run_report_job(
    settings: Settings,
    query_port: MetricsQueryPort,
    email_port: EmailReportPort,
) -> None:
    """Render + email the metrics report and any anomaly alert. Never raises."""
    try:
        recipients = settings.report_recipient_list()
        metrics = asyncio.run(query_port.fetch_dashboard())
        if recipients:
            email_port.send_report(
                recipients,
                "Bot Metrics Report",
                "Attached: the latest bot metrics (xlsx + pdf).",
                [
                    ("bot-metrics.xlsx", render_xlsx(metrics), _XLSX_MIME),
                    ("bot-metrics.pdf", render_pdf(metrics), "application/pdf"),
                ],
            )
        rows = asyncio.run(query_port.fetch_anomalies())
        zscore_k, min_baseline = _daily_email_thresholds(settings)
        flagged = flag_anomalies(rows, zscore_k, min_baseline)
        if flagged and recipients:
            lines = "\n".join(
                f"- {a.channel}: {a.current_volume} (baseline {a.baseline_mean:.0f}, z={a.z_score:.1f})"
                for a in flagged
            )
            email_port.send_report(
                recipients, "⚠️ Channel anomaly detected", f"Anomalies:\n{lines}", []
            )
    except Exception as e:  # a scheduled report must never crash the app
        _log.error("metrics_report_job_failed", error=str(e))


def start_report_scheduler(
    settings: Settings,
    query_port: MetricsQueryPort,
    email_port: EmailReportPort,
    *,
    scheduler: Any | None = None,
    job: Callable[[], object] | None = None,
) -> Any | None:
    """Start the report scheduler when enabled; else return None."""
    if not settings.report_enabled:
        return None
    sched = scheduler or BackgroundScheduler()
    run = job or (lambda: run_report_job(settings, query_port, email_port))
    sched.add_job(
        run,
        trigger="interval",
        hours=settings.report_interval_hours,
        id="metrics_report",
        replace_existing=True,
    )
    sched.start()
    _log.info("metrics_report_scheduler_started", interval_hours=settings.report_interval_hours)
    return sched


def run_weekly_report_job(
    settings: Settings,
    query_port: MetricsQueryPort,
    email_port: EmailReportPort,
    *,
    today: date | None = None,
) -> None:
    """Email last week's full report (PDF + XLSX) to the configured list. Never raises.

    Recipients come from `weekly_report_email_recipients`, deliberately NOT the
    older `report_recipients`: that list also receives anomaly alerts, and the
    two audiences (management vs. on-call) differ. No recipients -> no mail,
    and the queries are not even run.
    """
    try:
        recipients = settings.weekly_report_recipient_list()
        if not recipients:
            _log.info("weekly_report_skipped_no_recipients")
            return
        period = last_full_week(today or local_today(settings.reporting_timezone))
        report = asyncio.run(fetch_weekly_report(query_port, period))
        stem = f"weekly-report-{period.start.isoformat()}_{period.end.isoformat()}"
        candidates = [
            (f"{stem}.pdf", render_weekly_pdf(report), "application/pdf"),
            (
                f"{stem}.xlsx",
                render_weekly_xlsx(report, tz_name=settings.reporting_timezone),
                _XLSX_MIME,
            ),
        ]
        attachments = [a for a in candidates if len(a[1]) <= _MAX_ATTACHMENT_BYTES]
        body = "Attached: the weekly report (PDF and Excel) for the week above."
        for name, data, _m in candidates:
            if len(data) > _MAX_ATTACHMENT_BYTES:
                # Mail servers bounce oversize messages, which would lose the
                # whole report; send what fits and say what was left out.
                body += (
                    f"\n\nNot attached: {name} is {len(data) // (1024 * 1024)} MB, "
                    "over the 20 MB limit. Download it from the Weekly Report page."
                )
        email_port.send_report(
            recipients,
            f"Weekly Report {period.start.isoformat()} to {period.end.isoformat()}",
            body,
            attachments,
        )
    except Exception as e:  # a scheduled report must never crash the app
        _log.error("weekly_report_job_failed", error=str(e))


def start_weekly_report_scheduler(
    settings: Settings,
    query_port: MetricsQueryPort,
    email_port: EmailReportPort,
    *,
    scheduler: Any | None = None,
) -> Any | None:
    """Start the weekly cron email when `weekly_report_email_enabled`; else None."""
    if not settings.weekly_report_email_enabled:
        return None
    try:
        sched = scheduler or BackgroundScheduler(timezone=settings.reporting_timezone)
        sched.add_job(
            lambda: run_weekly_report_job(settings, query_port, email_port),
            trigger="cron",
            day_of_week=settings.weekly_report_email_day,
            hour=settings.weekly_report_email_hour,
            minute=0,
            id="weekly_report_email",
            replace_existing=True,
        )
        sched.start()
    except Exception as e:  # a bad schedule must never crash-loop the backend
        _log.warning(
            "weekly_report_scheduler_not_started",
            error=str(e),
            day=settings.weekly_report_email_day,
            hour=settings.weekly_report_email_hour,
            timezone=settings.reporting_timezone,
        )
        return None
    _log.info(
        "weekly_report_scheduler_started",
        day=settings.weekly_report_email_day,
        hour=settings.weekly_report_email_hour,
    )
    return sched


_MONTHLY_TZ = "Asia/Kuala_Lumpur"  # the 1st at 08:00 here, whatever REPORTING_TIMEZONE is


def run_monthly_report_job(
    settings: Settings,
    query_port: MetricsQueryPort,
    email_port: EmailReportPort,
    scorecard: Callable[[PeriodRange], Awaitable[list[dict[str, Any]]]],
    *,
    today: date | None = None,
) -> None:
    """Email the previous calendar month's bundle (XLSX). Never raises.

    Sends only when `monthly_report_email_enabled` AND recipients are set; with
    either missing nothing is queried and nothing is sent. `scorecard(period)`
    returns the C1 rows (month + YTD); a failing scorecard degrades to no rows
    in the sheet rather than losing the whole report.
    """
    try:
        recipients = settings.monthly_report_recipient_list()
        if not settings.monthly_report_email_enabled or not recipients:
            _log.info("monthly_report_skipped", enabled=settings.monthly_report_email_enabled)
            return
        period = last_full_month(today or local_today(_MONTHLY_TZ))

        async def _build() -> Any:
            try:
                rows = await scorecard(period)
            except Exception as exc:
                _log.warning("monthly_report_scorecard_failed", error=str(exc))
                rows = []
            return await fetch_monthly_report(query_port, period, rows)

        report = asyncio.run(_build())
        name = f"monthly-report-{period.start:%Y-%m}.xlsx"
        data = render_monthly_xlsx(report, tz_name=settings.reporting_timezone)
        body = "Attached: the monthly report (scorecard with month and year-to-date, then the report sections)."
        attachments = [(name, data, _XLSX_MIME)]
        if len(data) > _MAX_ATTACHMENT_BYTES:
            attachments = []
            body += (
                f"\n\nNot attached: {name} is over the 20 MB limit. "
                "Download it from the Monthly Report page."
            )
        email_port.send_report(
            recipients,
            f"Monthly Report {period.start.isoformat()} to {period.end.isoformat()}",
            body,
            attachments,
        )
    except Exception as e:  # a scheduled report must never crash the app
        _log.error("monthly_report_job_failed", error=str(e))


def start_monthly_report_scheduler(
    settings: Settings,
    query_port: MetricsQueryPort,
    email_port: EmailReportPort,
    scorecard: Callable[[PeriodRange], Awaitable[list[dict[str, Any]]]],
    *,
    scheduler: Any | None = None,
) -> Any | None:
    """Start the monthly cron (1st, 08:00 Asia/Kuala_Lumpur) when enabled; else None."""
    if not settings.monthly_report_email_enabled:
        return None
    recipients = settings.monthly_report_recipient_list()
    if recipients and not settings.smtp_host:
        # Enabled and addressed but no mail server: it would run and send nothing.
        _log.warning("monthly_report_smtp_host_missing", recipients=len(recipients))
    try:
        sched = scheduler or BackgroundScheduler(timezone=_MONTHLY_TZ)
        sched.add_job(
            lambda: run_monthly_report_job(settings, query_port, email_port, scorecard),
            trigger="cron",
            day=1,
            hour=8,
            minute=0,
            id="monthly_report_email",
            replace_existing=True,
        )
        sched.start()
    except Exception as e:  # a bad schedule must never crash-loop the backend
        _log.warning("monthly_report_scheduler_not_started", error=str(e))
        return None
    _log.info("monthly_report_scheduler_started")
    return sched
