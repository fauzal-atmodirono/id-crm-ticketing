"""Monthly report bundle (Task 25, Appendix C1): the scorecard plus the sections.

The sections are exactly the Weekly Report's (`fetch_weekly_report` is
period-generic and already isolates a failing section), fetched for a calendar
month. This module adds the month arithmetic and the C1 scorecard as the first
sheet. XLSX only: the existing renderer is reused, and no PDF library is added.
"""

from __future__ import annotations

import io
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from openpyxl import load_workbook  # type: ignore[import-untyped]

from chatbot.features.metrics.export import spreadsheet_safe
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.weekly_report import (
    WeeklyReport,
    fetch_weekly_report,
    render_weekly_xlsx,
)

if TYPE_CHECKING:
    from chatbot.features.metrics.query_port import MetricsQueryPort

_SCORE_COLUMNS = ["number", "label", "measurable", "status", "actual", "target", "unit"]


@dataclass
class MonthlyReport:
    period: PeriodRange
    scorecard: list[dict[str, Any]]
    sections: WeeklyReport


def month_period(year: int, month: int) -> PeriodRange:
    return PeriodRange(date(year, month, 1), date(year, month, monthrange(year, month)[1]), "month")


def last_full_month(today: date) -> PeriodRange:
    """The calendar month before the one containing `today`."""
    if today.month == 1:
        return month_period(today.year - 1, 12)
    return month_period(today.year, today.month - 1)


async def fetch_monthly_report(
    port: MetricsQueryPort, period: PeriodRange, scorecard: list[dict[str, Any]]
) -> MonthlyReport:
    return MonthlyReport(period, scorecard, await fetch_weekly_report(port, period))


def render_monthly_xlsx(report: MonthlyReport, *, tz_name: str = "UTC") -> bytes:
    """The Weekly workbook for the month, plus a leading `scorecard` sheet
    (month and YTD per C1 row). Unmeasured rows show their reason, not 0."""
    wb = load_workbook(io.BytesIO(render_weekly_xlsx(report.sections, tz_name=tz_name)))
    summary = wb["summary"]
    summary["A1"] = "Monthly Report"
    ws = wb.create_sheet("scorecard", 0)
    ws.append(["Monthly scorecard", f"{report.period.start} to {report.period.end}"])
    ws.append(
        [*_SCORE_COLUMNS, "ytd_status", "ytd_actual", "ytd_target", "blocking_reason"]
    )
    for r in report.scorecard:
        ytd = r.get("ytd") or {}
        ws.append(
            [spreadsheet_safe(r.get(c)) for c in _SCORE_COLUMNS]
            + [
                ytd.get("status"),
                ytd.get("actual"),
                ytd.get("target"),
                spreadsheet_safe(r.get("blocking_reason")),
            ]
        )
        # One sub-line per channel / bucket (rows 2 and 7), month then YTD.
        ytd_detail = ytd.get("breakdown") or {}
        for key, value in (r.get("breakdown") or {}).items():
            ws.append(["", f"  {spreadsheet_safe(key)}", "", "", value, "", "", "", ytd_detail.get(key)])
        for key in r.get("breakdown_unmeasured") or []:
            ws.append(["", f"  {spreadsheet_safe(key)}", "", "not measured"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
