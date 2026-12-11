"""Task 25 backend: C1's 15-row scorecard (month + YTD), the monthly bundle and cron.

No test here sends mail: the email port is always `MockEmailReport`.
"""

from __future__ import annotations

import io
import re
from datetime import date
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook  # type: ignore[import-untyped]

from chatbot.features.metrics.control_items import CONTROL_ITEMS, UNMEASURABLE_ITEMS
from chatbot.features.metrics.control_items_actuals import build_actuals_provider
from chatbot.features.metrics.control_items_router import build_control_items_router
from chatbot.features.metrics.email_port import MockEmailReport
from chatbot.features.metrics.monthly_report import (
    fetch_monthly_report,
    last_full_month,
    render_monthly_xlsx,
)
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_port import MockMetricsQuery
from chatbot.features.metrics.scheduler import run_monthly_report_job
from chatbot.features.metrics.scorecard import build_scorecard, ytd_period
from chatbot.features.metrics.targets_store import Target
from chatbot.platform.config import Settings

HEADERS = {"x-api-key": "secret"}
C1_LABELS = [
    "Total incoming contact",
    "Cases per channel",
    "QA calls against the 85% target",
    "Calls answered within 20 seconds (working hours)",
    "Average queue time (working hours)",
    "Average handling time (AHT)",
    "WhatsApp response within 4 minutes",
    "Complaint resolution (cases in resolution buckets)",
    "Percentage resolved within target",
    "Work in progress (open cases)",
    "Call abandon rate (working hours)",
    "RSA arrival within 60 minutes",
    "RSA average handling time",
    "Social media response within 2 working hours",
    "Email response within 2 working days",
]


class _Settings:
    metrics_api_key = "secret"


class _Targets:
    def __init__(self, targets: dict[str, Target] | None = None) -> None:
        self._t = targets or {}

    async def resolve(self, key: str, scope: str = "") -> Target | None:
        return self._t.get(key)


def _app(provider: Any, targets: dict[str, Target] | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_control_items_router(_Targets(targets), _Settings(), provider))
    return TestClient(app)


def _day(day: str, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "day": day, "wh_offered": 0, "wh_answered": 0, "wh_answered_within_target": 0,
        "wh_abandoned": 0, "wh_avg_queue_seconds": 0.0, "aht_seconds": 0.0, "aht_calls": 0,
        "rsa": {"aht_seconds": 0.0, "aht_calls": 0},
    }
    base.update(kw)
    return base


class _Queue:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[date, date]] = []

    async def daily_stats(self, start: date, end: date, now: Any = None) -> list[dict[str, Any]]:
        self.calls.append((start, end))
        return [r for r in self.rows if start.isoformat() <= r["day"] <= end.isoformat()]


class _Port:
    """Just the three BigQuery reads the provider makes."""

    async def fetch_volume_by_type_division(self, period: Any = None) -> Any:
        return SimpleNamespace(volume=[SimpleNamespace(volume=10), SimpleNamespace(volume=5)])

    async def fetch_sla_buckets(self, period: Any = None, filters: Any = None) -> Any:
        return SimpleNamespace(
            buckets=[
                SimpleNamespace(case_type="complaint", bucket_label="<2h", cases=4),
                SimpleNamespace(case_type="inquiry", bucket_label="<2h", cases=9),
            ]
        )

    async def fetch_case_aging(self, period: Any = None, filters: Any = None) -> Any:
        return SimpleNamespace(
            cases=[SimpleNamespace(status="open"), SimpleNamespace(status="resolved")]
        )


def test_control_items_return_c1s_15_rows_with_month_and_ytd_actuals():
    async def provider(period, scope):  # noqa: ARG001
        # month and ytd get different totals so the two columns are distinguishable
        return {1: 15.0} if period.start.month == 11 else {1: 150.0}

    targets = {"aht": Target("aht", "lte", 300, "seconds")}
    res = _app(provider, targets).get(
        "/metrics/control-items",
        params={"from": "2026-11-01", "to": "2026-11-30", "granularity": "month"},
        headers=HEADERS,
    )
    items = res.json()["items"]
    assert [r["number"] for r in items] == list(range(1, 16))
    assert [r["label"] for r in items] == C1_LABELS
    first = items[0]
    assert first["actual"] == 15.0
    assert first["ytd"]["actual"] == 150.0
    assert set(first["ytd"]) == {"status", "actual", "target", "variance", "unit"}
    aht = items[5]
    assert aht["target"] == 300 and aht["ytd"]["target"] == 300  # same target both columns
    assert aht["status"] == "no_data"  # provider gave nothing: not zero, not missed


def test_unmeasured_rows_carry_the_task_that_will_supply_them():
    assert len(UNMEASURABLE_ITEMS) == 7
    for item in UNMEASURABLE_ITEMS:
        match = re.search(r"Task (\d+)", item.blocking_reason or "")
        assert match, f"row {item.number} names no task"
        assert int(match.group(1)) in {27, 28, 29, 31, 32, 33, 34}
    rows = _app(None).get("/metrics/control-items", headers=HEADERS).json()["items"]
    for r in rows:
        if not r["measurable"]:
            assert r["actual"] is None and r["status"] != "missed"
            assert r["ytd"]["actual"] is None


async def test_call_centre_rows_come_from_daily_stats():
    queue = _Queue([
        _day("2026-11-03", wh_offered=10, wh_answered=8, wh_answered_within_target=6,
             wh_abandoned=1, wh_avg_queue_seconds=10.0, aht_seconds=200.0, aht_calls=8,
             rsa={"aht_seconds": 500.0, "aht_calls": 2}),
        _day("2026-11-04", wh_offered=10, wh_answered=2, wh_answered_within_target=1,
             wh_abandoned=4, wh_avg_queue_seconds=40.0, aht_seconds=300.0, aht_calls=2,
             rsa={"aht_seconds": 0.0, "aht_calls": 0}),
    ])
    provider = build_actuals_provider(_Port(), lambda: queue)
    actuals = await provider(PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month"), "")
    assert actuals[4] == 35.0  # 7 of 20 offered in working hours
    assert actuals[5] == (8 * 10.0 + 2 * 40.0) / 10  # weighted by wh_answered
    assert actuals[11] == 25.0  # 5 of 20
    assert actuals[13] == 500.0
    assert actuals[1] == 15 and actuals[8] == 4 and actuals[10] == 1


async def test_aht_over_a_month_is_weighted_by_aht_calls_and_a_day_with_no_talk_time_is_ignored():
    queue = _Queue([
        _day("2026-11-03", aht_seconds=100.0, aht_calls=9),
        _day("2026-11-04", aht_seconds=400.0, aht_calls=1),
        _day("2026-11-05", aht_seconds=0.0, aht_calls=0),  # answered, no talk time recorded
    ])
    provider = build_actuals_provider(_Port(), lambda: queue)
    actuals = await provider(PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month"), "")
    assert actuals[6] == 130.0  # (9*100 + 1*400) / 10, not the 166.7 of a plain day mean
    empty = build_actuals_provider(_Port(), lambda: _Queue([_day("2026-11-05")]))
    again = await empty(PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month"), "")
    assert again[6] is None and again[13] is None  # no_data, never 0


async def test_ytd_covers_1_jan_to_the_period_end():
    seen: list[PeriodRange] = []

    async def provider(period, scope):  # noqa: ARG001
        seen.append(period)
        return {}

    period = PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month")
    assert ytd_period(period) == PeriodRange(date(2026, 1, 1), date(2026, 11, 30), "month")
    await build_scorecard(period, "", _Targets(), provider)
    assert [(p.start, p.end) for p in seen] == [
        (date(2026, 11, 1), date(2026, 11, 30)),
        (date(2026, 1, 1), date(2026, 11, 30)),
    ]


async def test_call_queue_missing_leaves_call_rows_no_data():
    provider = build_actuals_provider(_Port(), lambda: None)
    actuals = await provider(PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month"), "")
    assert all(actuals.get(n) is None for n in (4, 5, 6, 11, 13))


def _settings(**kw: Any) -> Settings:
    return Settings(**kw)


async def _scorecard(period: PeriodRange) -> list[dict[str, Any]]:
    return await build_scorecard(period, "", _Targets(), None)


def test_monthly_job_sends_nothing_when_the_flag_is_off():
    email = MockEmailReport()
    run_monthly_report_job(
        _settings(monthly_report_email_enabled=False, monthly_report_recipients="a@x.com"),
        MockMetricsQuery(), email, _scorecard, today=date(2026, 12, 1),
    )
    assert email.sent == []
    run_monthly_report_job(
        _settings(monthly_report_email_enabled=True, monthly_report_recipients=""),
        MockMetricsQuery(), email, _scorecard, today=date(2026, 12, 1),
    )
    assert email.sent == []


def test_monthly_job_emails_the_previous_months_bundle_to_the_configured_recipients():
    email = MockEmailReport()
    run_monthly_report_job(
        _settings(
            monthly_report_email_enabled=True,
            monthly_report_recipients="a@x.com, b@x.com",
        ),
        MockMetricsQuery(), email, _scorecard, today=date(2026, 12, 1),
    )
    [sent] = email.sent
    assert sent["recipients"] == ["a@x.com", "b@x.com"]
    assert "2026-11-01" in sent["subject"] and "2026-11-30" in sent["subject"]
    [(name, data, _mime)] = sent["attachments"]
    assert name == "monthly-report-2026-11.xlsx"
    assert "scorecard" in load_workbook(io.BytesIO(data)).sheetnames


def test_last_full_month_handles_january():
    assert last_full_month(date(2027, 1, 1)) == PeriodRange(
        date(2026, 12, 1), date(2026, 12, 31), "month"
    )


async def test_monthly_bundle_xlsx_has_the_scorecard_sheet():
    period = PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month")
    rows = await _scorecard(period)
    report = await fetch_monthly_report(MockMetricsQuery(), period, rows)
    wb = load_workbook(io.BytesIO(render_monthly_xlsx(report, tz_name="Asia/Kuala_Lumpur")))
    assert wb.sheetnames[0] == "scorecard"
    sheet = wb["scorecard"]
    values = [[c.value for c in r] for r in sheet.iter_rows()]
    header_at = next(i for i, r in enumerate(values) if r and r[0] == "number")
    body = values[header_at + 1:]
    assert len(body) == 15 and body[0][1] == "Total incoming contact"
    assert "summary" in wb.sheetnames
    assert wb["summary"]["A1"].value == "Monthly Report"
    assert len(CONTROL_ITEMS) == 15
