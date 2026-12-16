"""Concern x vehicle-model pivot (Task 27, C1-6/7, C2-3/8).

BigQuery is never reached: a recording fake client returns canned rows, and the
tests pin both the rows the adapter builds and the SQL/parameters it sends.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import view_ddls
from chatbot.features.metrics.filter_query import MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    BlockScope,
    ConcernPivotMetrics,
    ConcernPivotRow,
    MockMetricsQuery,
)
from chatbot.platform.config import Settings

_PERIOD = PeriodRange(date(2026, 11, 30), date(2026, 12, 6), "week")
_VIEW = "v_concern_model_pivot"


class _Job:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        return self._rows


class _Client:
    def __init__(self, rows: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self._rows = rows or []
        self._fail = fail
        self.queries: list[str] = []
        self.configs: list[Any] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        self.queries.append(sql)
        self.configs.append(job_config)
        if self._fail:
            raise RuntimeError("view missing")
        return _Job([dict(r) for r in self._rows])


def _row(case_type, division, category, subcategory, model, count, month="2026-W49"):
    return {
        "month": month,
        "case_type": case_type,
        "division": division,
        "category": category,
        "subcategory": subcategory,
        "vehicle_model": model,
        "count": count,
    }


def _adapter(client: _Client) -> BigQueryMetricsQuery:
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


async def test_pivot_groups_by_division_category_and_model():
    client = _Client(
        [
            _row("Inquiry", "Sales", "Pricing", "Quote", "X70", 4),
            _row("Inquiry", "Sales", "Pricing", "Quote", "Saga", 2),
            _row("Complaint", "After Sales", "Service", "Delay", "X70", 3),
        ]
    )
    metrics = await _adapter(client).fetch_concern_pivot(_PERIOD)
    got = {(r.division, r.category, r.subcategory, r.vehicle_model): r.count for r in metrics.rows}
    assert got == {
        ("Sales", "Pricing", "Quote", "X70"): 4,
        ("Sales", "Pricing", "Quote", "Saga"): 2,
        ("After Sales", "Service", "Delay", "X70"): 3,
    }
    assert metrics.scopes["rows"].status == "ok"
    assert _VIEW in client.queries[0]


async def test_case_type_filter_returns_complaints_only():
    client = _Client(
        [
            _row("Inquiry", "Sales", "Pricing", "Quote", "X70", 4),
            _row("Complaint", "After Sales", "Service", "Delay", "X70", 3),
            _row("Compliment & Feedback", "Sales", "Praise", "Staff", "X70", 9),
        ]
    )
    adapter = _adapter(client)
    complaints = await adapter.fetch_concern_pivot(_PERIOD, case_type="Complaint")
    assert [(r.division, r.count) for r in complaints.rows] == [("After Sales", 3)]
    inquiries = await adapter.fetch_concern_pivot(_PERIOD, case_type="inquiry")
    assert [(r.division, r.count) for r in inquiries.rows] == [("Sales", 4)]


async def test_pivot_rows_sum_across_days_in_the_period():
    # Month granularity over a range returns one row per bucket; the pivot is
    # one row per cell for the whole period.
    client = _Client(
        [
            _row("Inquiry", "Sales", "Pricing", "Quote", "X70", 4, month="2026-11"),
            _row("Inquiry", "Sales", "Pricing", "Quote", "X70", 5, month="2026-12"),
            _row("Inquiry", "Sales", None, None, None, 1, month="2026-12"),
        ]
    )
    metrics = await _adapter(client).fetch_concern_pivot(_PERIOD)
    got = {(r.category, r.vehicle_model): r.count for r in metrics.rows}
    assert got == {("Pricing", "X70"): 9, (None, None): 1}


async def test_channel_and_dealer_filters_apply():
    client = _Client()
    await _adapter(client).fetch_concern_pivot(
        _PERIOD, MetricFilters(channel="WhatsApp", dealer="dealer-kl")
    )
    sql = client.queries[0]
    assert "channel = @filter_channel" in sql
    assert "dealer = @filter_dealer" in sql
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert params["filter_channel"] == "WhatsApp"
    assert params["filter_dealer"] == "dealer-kl"
    assert "WhatsApp" not in sql  # bound, never interpolated


def test_an_unsupported_filter_is_a_400():
    r = _app(_adapter(_Client())).get(
        "/metrics/concern-pivot", headers=_H, params={**_Q, "agent_id": "7"}
    )
    assert r.status_code == 400
    assert "agent_id" in r.json()["detail"]


class _FailedPort(MockMetricsQuery):
    async def fetch_concern_pivot(self, period=None, filters=None, case_type=None):
        metrics = ConcernPivotMetrics(rows=[])
        metrics.attach_scopes(
            {"rows": BlockScope(status="unavailable", period=period, supported_granularity=None)}
        )
        return metrics


def test_a_failed_read_reports_an_unavailable_scope():
    r = _app(_FailedPort()).get("/metrics/concern-pivot", headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


async def test_a_failed_bigquery_read_is_unavailable_not_an_empty_ok():
    metrics = await _adapter(_Client(fail=True)).fetch_concern_pivot(_PERIOD)
    assert metrics.rows == []
    assert metrics.scopes["rows"].status == "unavailable"


def test_endpoint_needs_the_key_and_serialises_the_pinned_shape():
    class _Port(MockMetricsQuery):
        seen: Any = None

        async def fetch_concern_pivot(self, period=None, filters=None, case_type=None):
            self.seen = case_type
            metrics = ConcernPivotMetrics(
                rows=[ConcernPivotRow("Sales", "Pricing", "Quote", "X70", 4)]
            )
            metrics.attach_scopes(
                {"rows": BlockScope(status="ok", period=period, supported_granularity=None)}
            )
            return metrics

    port = _Port()
    client = _app(port)
    assert client.get("/metrics/concern-pivot", params=_Q).status_code == 401
    r = client.get("/metrics/concern-pivot", headers=_H, params={**_Q, "case_type": "Complaint"})
    assert r.status_code == 200
    assert r.json()["rows"] == [
        {
            "division": "Sales",
            "category": "Pricing",
            "subcategory": "Quote",
            "vehicle_model": "X70",
            "count": 4,
        }
    ]
    assert r.json()["scopes"]["rows"]["status"] == "ok"
    assert port.seen == "Complaint"


def test_view_is_day_grain_and_carries_channel_and_dealer():
    sql = view_ddls("p", "d")[_VIEW]
    assert " AS day" in sql
    for col in (
        "case_type",
        "channel",
        "dealer",
        "division",
        "category",
        "subcategory",
        "vehicle_model",
    ):
        assert col in sql
    assert "COUNT(*) AS count" in sql
    assert "GROUP BY day," in sql
