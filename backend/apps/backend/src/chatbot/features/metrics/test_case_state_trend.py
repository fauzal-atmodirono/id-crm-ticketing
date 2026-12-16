"""Task 29 (RFP 4.77, C1-8/C1-12) -- the case-state trend endpoint.

BigQuery is never reached: a recording fake client returns canned rows. The
view is day-grain and carries `division`, so a state trend keeps every
division (the fork's chart overwrote them, see the report for 0020).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import view_ddls
from chatbot.features.metrics.filter_query import VIEW_COLUMNS, MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    BlockScope,
    CaseStateTrendMetrics,
    CaseStateTrendRow,
    MockMetricsQuery,
)
from chatbot.platform.config import Settings

_PERIOD = PeriodRange(date(2026, 11, 30), date(2026, 12, 6), "week")
_VIEW = "v_case_state_trend"


class _Job:
    def __init__(self, rows):
        self._rows = rows

    def result(self):
        return self._rows


class _Client:
    def __init__(self, rows=None, fail=False):
        self._rows = rows or []
        self._fail = fail
        self.queries: list[str] = []
        self.configs: list[Any] = []

    def query(self, sql, job_config=None):
        self.queries.append(sql)
        self.configs.append(job_config)
        if self._fail:
            raise RuntimeError("view missing")
        return _Job([dict(r) for r in self._rows])


def _r(state, esc, division, cases, month="2026-W49"):
    return {
        "month": month,
        "case_state": state,
        "escalated_to": esc,
        "division": division,
        "cases": cases,
    }


def _adapter(client):
    settings = Settings(bigquery_project_id="proj", bigquery_dataset="ds")
    return BigQueryMetricsQuery(settings, client=client)


def _app(port) -> TestClient:
    class S:
        metrics_api_key = "secret"

    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, S()))
    return TestClient(app)


_H = {"x-api-key": "secret"}
_Q = {"from": "2026-11-30", "to": "2026-12-06", "granularity": "week"}


async def test_state_trend_keeps_every_division():
    client = _Client(
        [
            _r("wip", "none", "Sales", 3),
            _r("wip", "none", "After Sales", 5),
            _r("temp_closed", "hq", "After Sales", 2),
        ]
    )
    metrics = await _adapter(client).fetch_case_state_trend(_PERIOD)
    got = {(r.bucket, r.case_state, r.division): r.cases for r in metrics.rows}
    assert got == {
        ("2026-W49", "wip", "Sales"): 3,
        ("2026-W49", "wip", "After Sales"): 5,
        ("2026-W49", "temp_closed", "After Sales"): 2,
    }
    assert metrics.scopes["rows"].status == "ok"
    assert _VIEW in client.queries[0]


def test_the_view_carries_temp_closed_hq_and_division():
    sql = view_ddls("p", "d")[_VIEW]
    assert "'temp_closed'" in sql
    assert " AS day" in sql
    for col in ("division", "channel", "dealer", "escalated_to"):
        assert col in sql


def test_case_state_trend_view_still_exposes_month():
    """Proton's Power BI Trend page reads this view directly; the day-grain
    widening is additive, `month` stays."""
    sql = view_ddls("p", "d")[_VIEW]
    assert "AS month" in sql
    assert "GROUP BY month" in sql or "month," in sql


async def test_the_all_time_read_rolls_up_by_month_and_keeps_every_division():
    client = _Client(
        [
            _r("wip", "none", "Sales", 3, month="2026-11"),
            _r("wip", "none", "After Sales", 5, month="2026-11"),
        ]
    )
    metrics = await _adapter(client).fetch_case_state_trend(None)
    assert {(r.month, r.division): r.cases for r in metrics.rows} == {
        ("2026-11", "Sales"): 3,
        ("2026-11", "After Sales"): 5,
    }
    assert "SUM(cases)" in client.queries[0] and "FORMAT_DATE" in client.queries[0]
    assert metrics.scopes["rows"].status == "unfiltered"


async def test_channel_and_dealer_filters_apply():
    client = _Client()
    await _adapter(client).fetch_case_state_trend(
        _PERIOD, MetricFilters(channel="WhatsApp", dealer="dealer-kl")
    )
    sql = client.queries[0]
    assert "channel = @filter_channel" in sql and "dealer = @filter_dealer" in sql
    assert VIEW_COLUMNS[_VIEW] == frozenset({"channel", "dealer"})


def test_an_unsupported_filter_is_a_400():
    r = _app(_adapter(_Client())).get(
        "/metrics/case-state-trend", headers=_H, params={**_Q, "agent_id": "7"}
    )
    assert r.status_code == 400
    assert "agent_id" in r.json()["detail"]


class _FailedPort(MockMetricsQuery):
    async def fetch_case_state_trend(self, period=None, filters=None):
        metrics = CaseStateTrendMetrics(rows=[])
        metrics.attach_scopes(
            {"rows": BlockScope(status="unavailable", period=period, supported_granularity=None)}
        )
        return metrics


def test_a_failed_read_reports_an_unavailable_scope():
    r = _app(_FailedPort()).get("/metrics/case-state-trend", headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


async def test_a_failed_bigquery_read_is_unavailable_not_an_empty_ok():
    metrics = await _adapter(_Client(fail=True)).fetch_case_state_trend(_PERIOD)
    assert metrics.rows == []
    assert metrics.scopes["rows"].status == "unavailable"


def test_endpoint_needs_the_key_and_serialises_the_pinned_shape():
    class _Port(MockMetricsQuery):
        async def fetch_case_state_trend(self, period=None, filters=None):
            metrics = CaseStateTrendMetrics(
                rows=[CaseStateTrendRow("2026-W49", "temp_closed", "hq", "Sales", 2, "2026-W49")]
            )
            metrics.attach_scopes(
                {"rows": BlockScope(status="ok", period=period, supported_granularity=None)}
            )
            return metrics

    client = _app(_Port())
    assert client.get("/metrics/case-state-trend", params=_Q).status_code == 401
    r = client.get("/metrics/case-state-trend", headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == [
        {
            "month": "2026-W49",
            "case_state": "temp_closed",
            "escalated_to": "hq",
            "division": "Sales",
            "cases": 2,
            "bucket": "2026-W49",
        }
    ]


def test_the_client_facing_ai_definitions_say_they_exclude_hq_escalations():
    from chatbot.features.metrics.bigquery_schema import (
        AI_DEFLECTION_DEFINITION,
        AI_RESOLUTION_BASIS,
    )

    for text in (AI_DEFLECTION_DEFINITION, AI_RESOLUTION_BASIS):
        assert "HQ" in text and "dealer" in text
