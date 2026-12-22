"""Task 25 backend: C1's 14-row scorecard (month + YTD), the monthly bundle and cron.

No test here sends mail: the email port is always `MockEmailReport`.
"""

from __future__ import annotations

import io
from datetime import date
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook  # type: ignore[import-untyped]

from chatbot.features.chat.phone.call_queue import build_call_queue_store
from chatbot.features.metrics.control_items import CONTROL_ITEMS, UNMEASURABLE_ITEMS
from chatbot.features.metrics.control_items_actuals import build_actuals_provider
from chatbot.features.metrics.control_items_router import build_control_items_router
from chatbot.features.metrics.email_port import MockEmailReport
from chatbot.features.metrics.export_router import build_metrics_export_router
from chatbot.features.metrics.monthly_report import (
    fetch_monthly_report,
    last_full_month,
    render_monthly_xlsx,
)
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_port import EmptyMetricsQuery, MockMetricsQuery
from chatbot.features.metrics.scheduler import (
    run_monthly_report_job,
    start_monthly_report_scheduler,
)
from chatbot.features.metrics.scorecard import build_scorecard, ytd_period
from chatbot.features.metrics.targets_store import Target
from chatbot.platform.config import Settings

HEADERS = {"x-api-key": "secret"}
C1_LABELS = [
    "Total incoming contact",
    "Total incoming cases from each channel",
    "QA performance (Calls)",
    "Response time (call) - (Exclude misdial data)",
    "AHT call (Exclude misdial data)",
    "Response time (WhatsApp)",
    "Complaint Resolution Time / (No. of Cases)",
    "Case Resolution",
    "Number of WIP cases (as of report date)",
    "Abandon call during working hour",
    "RSA arrival time <60 min",
    "RSA AHT call <10mins",
    "Social Media response time <2WH",
    "Email response time <2WD",
]
UNMEASURED = (11, 13)
OK = SimpleNamespace(status="ok")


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
        "day": day, "careline_offered": 0, "careline_answered": 0,
        "careline_answered_within_20s": 0, "careline_abandoned": 0,
        "careline_avg_queue_seconds": 0.0, "careline_aht_seconds": 0.0, "careline_aht_calls": 0,
        "rsa": {"aht_calls": 0, "within_10min": 0},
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


def _with_scopes(obj: Any, **scopes: Any) -> Any:
    obj.scopes = scopes
    return obj


class _Port:
    """Just the three BigQuery reads the provider makes, every block scoped ok."""

    async def fetch_volume_by_type_division(self, period: Any = None) -> Any:
        rows = [
            SimpleNamespace(channel="WhatsApp", volume=10),
            SimpleNamespace(channel="Call", volume=3),
            SimpleNamespace(channel="WhatsApp", volume=2),
        ]
        return _with_scopes(SimpleNamespace(volume=rows), volume=OK)

    async def fetch_sla_buckets(self, period: Any = None, filters: Any = None) -> Any:
        buckets = [
            SimpleNamespace(case_type="complaint", bucket_label="<24wh", cases=4),
            SimpleNamespace(case_type="complaint", bucket_label=">72wh", cases=1),
            SimpleNamespace(case_type="inquiry", bucket_label="<8wh", cases=9),
        ]
        return _with_scopes(SimpleNamespace(buckets=buckets), buckets=OK)

    async def fetch_case_aging(self, period: Any = None, filters: Any = None) -> Any:
        cases = [SimpleNamespace(status="open"), SimpleNamespace(status="resolved")]
        return _with_scopes(SimpleNamespace(cases=cases), cases=OK)


class _FailingPort:
    async def fetch_volume_by_type_division(self, period: Any = None) -> Any:
        raise RuntimeError("bigquery down")

    fetch_sla_buckets = fetch_case_aging = fetch_volume_by_type_division  # type: ignore[assignment]


PERIOD = PeriodRange(date(2026, 11, 1), date(2026, 11, 30), "month")


def test_control_items_return_c1s_14_rows_with_month_and_ytd_actuals():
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
    assert [r["number"] for r in items] == list(range(1, 15))
    assert [r["label"] for r in items] == C1_LABELS
    first = items[0]
    assert first["actual"] == 15.0
    assert first["ytd"]["actual"] == 150.0
    assert set(first["ytd"]) == {"status", "actual", "target", "variance", "unit"}
    aht = items[4]
    assert aht["target"] == 300 and aht["ytd"]["target"] == 300  # same target both columns
    assert aht["status"] == "no_data"  # provider gave nothing: not zero, not missed


def test_unmeasured_rows_carry_a_true_reason():
    assert [i.number for i in UNMEASURABLE_ITEMS] == list(UNMEASURED)
    by_number = {i.number: i.blocking_reason for i in UNMEASURABLE_ITEMS}
    assert "RSA arrival timestamps" in by_number[11]
    assert "not connected" in by_number[13]
    rows = _app(None).get("/metrics/control-items", headers=HEADERS).json()["items"]
    for r in rows:
        if not r["measurable"]:
            assert r["actual"] is None and r["status"] != "missed"
            assert r["ytd"]["actual"] is None


async def test_rows_3_6_8_14_populate_from_bigquery_views():
    class _FullPort(_Port):
        async def fetch_call_qa(self, period: Any = None) -> Any:
            rows = [SimpleNamespace(calls_reviewed=5, calls_scored=5, avg_call_qa_percentage=92.0)]
            return _with_scopes(SimpleNamespace(rows=rows), rows=OK)

        async def fetch_callcenter(self, period: Any = None, filters: Any = None) -> Any:
            fr = [SimpleNamespace(channel="WhatsApp", avg_first_response_min=1.5, with_first_response=12)]
            sla = [SimpleNamespace(channel="WhatsApp", division="Sales", with_sla=20, met=18, sla_achievement_rate=0.9)]
            return _with_scopes(
                SimpleNamespace(first_response=fr, sla=sla),
                first_response=OK,
                sla=OK,
            )

        async def fetch_response_attainment(self, period: Any = None, filters: Any = None) -> Any:
            rows = [SimpleNamespace(channel="Email", attainment=0.875)]
            return _with_scopes(SimpleNamespace(rows=rows), rows=OK)

    actuals = await build_actuals_provider(_FullPort(), lambda: None)(PERIOD, "")
    assert actuals[3] == 92.0
    assert actuals[6] == 1.5
    assert actuals[8] == 90.0
    assert actuals[14] == 87.5


def test_percentage_rows_carry_a_percent_unit():
    rows = _app(None).get("/metrics/control-items", headers=HEADERS).json()["items"]
    by = {r["number"]: r for r in rows}
    assert by[10]["unit"] == "%" and by[10]["ytd"]["unit"] == "%"
    assert by[12]["unit"] == "%"


async def test_call_centre_rows_come_from_daily_stats_careline_keys():
    queue = _Queue([
        _day("2026-11-03", careline_offered=10, careline_answered=8, careline_abandoned=1,
             careline_avg_queue_seconds=10.0, careline_aht_seconds=200.0,
             careline_aht_calls=8, rsa={"aht_calls": 2, "within_10min": 2}),
        _day("2026-11-04", careline_offered=10, careline_answered=2, careline_abandoned=4,
             careline_avg_queue_seconds=40.0, careline_aht_seconds=300.0,
             careline_aht_calls=2, rsa={"aht_calls": 2, "within_10min": 1}),
    ])
    provider = build_actuals_provider(_Port(), lambda: queue)
    actuals = await provider(PERIOD, "")
    assert actuals[4] == (8 * 10.0 + 2 * 40.0) / 10  # weighted by careline_answered
    assert actuals[5] == (8 * 200.0 + 2 * 300.0) / 10  # weighted by careline_aht_calls
    assert actuals[10] == 25.0  # 5 abandoned of 20 offered
    assert actuals[12] == 75.0  # 3 of 4 RSA calls under 10 min (summed counts)
    assert actuals[1] == 15 and actuals[9] == 1 and actuals[7] == 5


async def test_channel_and_bucket_breakdowns_ride_along():
    provider = build_actuals_provider(_Port(), lambda: None)
    actuals = await provider(PERIOD, "")
    assert actuals[2] == 15.0
    assert actuals["breakdown:2"] == {"WhatsApp": 12.0, "Call": 3.0}
    assert actuals["breakdown:7"] == {"<24wh": 4.0, ">72wh": 1.0}
    rows = await build_scorecard(PERIOD, "", _Targets(), provider)
    assert rows[1]["breakdown"] == {"WhatsApp": 12.0, "Call": 3.0}
    assert rows[1]["ytd"]["breakdown"] == {"WhatsApp": 12.0, "Call": 3.0}


async def test_row_2_names_the_channel_it_cannot_measure():
    actuals = await build_actuals_provider(_Port(), lambda: None)(PERIOD, "")
    rows = await build_scorecard(PERIOD, "", _Targets(), build_actuals_provider(_Port(), lambda: None))
    assert actuals["breakdown_unmeasured:2"] == ["HQ"]
    assert rows[1]["breakdown_unmeasured"] == ["HQ"]
    assert "breakdown_unmeasured" not in rows[0]


async def test_a_null_channel_or_bucket_is_unspecified_not_a_none_key():
    class _Nulls(_Port):
        async def fetch_volume_by_type_division(self, period: Any = None) -> Any:
            rows = [SimpleNamespace(channel=None, volume=4), SimpleNamespace(channel="Call", volume=1)]
            return _with_scopes(SimpleNamespace(volume=rows), volume=OK)

        async def fetch_sla_buckets(self, period: Any = None, filters: Any = None) -> Any:
            b = [SimpleNamespace(case_type="complaint", bucket_label=None, cases=2)]
            return _with_scopes(SimpleNamespace(buckets=b), buckets=OK)

    actuals = await build_actuals_provider(_Nulls(), lambda: None)(PERIOD, "")
    assert actuals["breakdown:2"] == {"Unspecified": 4.0, "Call": 1.0}
    assert actuals["breakdown:7"] == {"Unspecified": 2.0}


async def test_the_emailed_scorecard_lists_breakdown_sub_lines_for_rows_2_and_7():
    rows = await build_scorecard(
        PERIOD, "", _Targets(), build_actuals_provider(_Port(), lambda: None)
    )
    report = await fetch_monthly_report(MockMetricsQuery(), PERIOD, rows)
    wb = load_workbook(io.BytesIO(render_monthly_xlsx(report)))
    values = [[c.value for c in r] for r in wb["scorecard"].iter_rows()]
    labels = [str(r[1]) for r in values if len(r) > 1 and r[1] is not None]
    assert any(label.strip() == "WhatsApp" for label in labels)
    assert any(label.strip() == "<24wh" for label in labels)
    whatsapp = next(r for r in values if str(r[1]).strip() == "WhatsApp")
    assert whatsapp[4] == 12.0  # the month actual, one sub-line per key
    assert any(str(r[1]).strip() == "HQ" and r[3] == "not measured" for r in values)


async def test_aht_over_a_month_is_weighted_by_aht_calls_and_a_day_with_no_talk_time_is_ignored():
    queue = _Queue([
        _day("2026-11-03", careline_aht_seconds=100.0, careline_aht_calls=9),
        _day("2026-11-04", careline_aht_seconds=400.0, careline_aht_calls=1),
        _day("2026-11-05", careline_aht_seconds=0.0, careline_aht_calls=0),
    ])
    provider = build_actuals_provider(_Port(), lambda: queue)
    actuals = await provider(PERIOD, "")
    assert actuals[5] == 130.0  # (9*100 + 1*400) / 10, not the 166.7 of a plain day mean
    empty = build_actuals_provider(_Port(), lambda: _Queue([_day("2026-11-05")]))
    again = await empty(PERIOD, "")
    assert again[5] is None and again[12] is None  # no_data, never 0


async def test_a_failed_call_queue_read_leaves_the_call_rows_no_data_and_the_rest_intact():
    """Task 35 D: the real store's `daily_stats` now RAISES on a failed read
    instead of returning `[]`. The scorecard must still fail open: rows 4, 5,
    10 and 12 stay unmeasured (`no_data`), the BigQuery rows are unaffected,
    and nothing propagates to the monthly page or the cron."""
    broken = build_call_queue_store("sqlite:////nonexistent_dir_xyz/q.db", "UTC")
    actuals = await build_actuals_provider(_Port(), lambda: broken)(PERIOD, "")
    for row in (4, 5, 10, 12):
        assert actuals.get(row) is None
    assert actuals[1] == 15 and actuals[7] == 5 and actuals[9] == 1


async def test_the_abandon_row_is_none_when_no_calls_were_offered():
    queue = _Queue([_day("2026-11-05", careline_offered=0, careline_abandoned=0)])
    actuals = await build_actuals_provider(_Port(), lambda: queue)(PERIOD, "")
    assert actuals[10] is None  # not 0%: nothing was offered
    rows = await build_scorecard(
        PERIOD, "", _Targets({"abandon_rate_wh": Target("abandon_rate_wh", "lte", 5, "percent")}),
        build_actuals_provider(_Port(), lambda: queue),
    )
    assert rows[9]["status"] == "no_data" and rows[9]["actual"] is None


async def test_a_failed_or_missing_read_is_no_data_never_zero():
    for port in (_FailingPort(), MockMetricsQuery(degraded=True), EmptyMetricsQuery()):
        actuals = await build_actuals_provider(port, lambda: None)(PERIOD, "")
        for number in (1, 2, 7, 9):
            assert actuals.get(number) is None, (type(port).__name__, number)
        rows = await build_scorecard(
            PERIOD, "", _Targets(), build_actuals_provider(port, lambda: None)
        )
        for number in (1, 2, 7, 9):
            assert rows[number - 1]["actual"] is None
            assert rows[number - 1]["ytd"]["actual"] is None


async def test_an_ok_empty_block_is_a_true_zero():
    class _Quiet(_Port):
        async def fetch_case_aging(self, period: Any = None, filters: Any = None) -> Any:
            return _with_scopes(SimpleNamespace(cases=[]), cases=OK)

    actuals = await build_actuals_provider(_Quiet(), lambda: None)(PERIOD, "")
    assert actuals[9] == 0.0  # the query ran and found no open cases


async def test_ytd_covers_1_jan_to_the_period_end():
    seen: list[PeriodRange] = []

    async def provider(period, scope):  # noqa: ARG001
        seen.append(period)
        return {}

    assert ytd_period(PERIOD) == PeriodRange(date(2026, 1, 1), date(2026, 11, 30), "month")
    await build_scorecard(PERIOD, "", _Targets(), provider)
    assert [(p.start, p.end) for p in seen] == [
        (date(2026, 11, 1), date(2026, 11, 30)),
        (date(2026, 1, 1), date(2026, 11, 30)),
    ]


async def test_call_queue_missing_leaves_call_rows_no_data():
    actuals = await build_actuals_provider(_Port(), lambda: None)(PERIOD, "")
    assert all(actuals.get(n) is None for n in (4, 5, 10, 12))


def test_the_monthly_export_is_key_gated_and_rejects_a_bad_month():
    app = FastAPI()
    app.include_router(build_metrics_export_router(MockMetricsQuery(), _Settings(), _scorecard))
    client = TestClient(app)
    assert client.get("/metrics/monthly-report/export?month=2026-11").status_code == 401
    bad = client.get("/metrics/monthly-report/export?month=2026-13", headers=HEADERS)
    assert bad.status_code == 400
    assert client.get("/metrics/monthly-report/export?month=nope", headers=HEADERS).status_code == 400
    ok = client.get("/metrics/monthly-report/export?month=2026-11", headers=HEADERS)
    assert ok.status_code == 200 and ok.content[:2] == b"PK"


def test_enabled_with_recipients_but_no_smtp_host_logs_one_warning_with_a_count_only():
    from structlog.testing import capture_logs

    class _Sched:
        def add_job(self, *a: Any, **k: Any) -> None: ...
        def start(self) -> None: ...

    with capture_logs() as logs:
        start_monthly_report_scheduler(
            _settings(
                monthly_report_email_enabled=True,
                monthly_report_recipients="a@x.com,b@x.com",
                smtp_host="",
            ),
            MockMetricsQuery(), MockEmailReport(), _scorecard, scheduler=_Sched(),
        )
    warnings = [e for e in logs if e["event"] == "monthly_report_smtp_host_missing"]
    assert len(warnings) == 1
    assert warnings[0]["recipients"] == 2
    assert "a@x.com" not in str(warnings[0])


def test_the_monthly_scheduler_does_not_start_when_the_flag_is_off():
    assert (
        start_monthly_report_scheduler(
            _settings(monthly_report_email_enabled=False),
            MockMetricsQuery(), MockEmailReport(), _scorecard,
        )
        is None
    )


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
    assert len(body) == 14 and body[0][1] == "Total incoming contact"
    assert "summary" in wb.sheetnames
    assert wb["summary"]["A1"].value == "Monthly Report"
    assert len(CONTROL_ITEMS) == 14
