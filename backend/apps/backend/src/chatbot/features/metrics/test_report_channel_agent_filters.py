"""Task 24b (RFP 4.51): channel and agent filters on the report views.

BigQuery is never reached. A recording fake client returns canned rows; the
tests pin the SQL and bound parameters the adapter sends, and -- for every view
that gained `channel`/`agent_id` -- that a request WITHOUT those filters sends
exactly the SQL it sent before this task (the unfiltered-unchanged guard, which
is why the endpoints strip the new dimensions rather than read the finer grain).
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import (
    EXTRA_DIMENSION_VIEWS,
    view_ddls,
    windowed_aggregate_sql,
)
from chatbot.features.metrics.filter_query import FILTER_COLUMNS, VIEW_COLUMNS, MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.platform.config import Settings

_WEEK = PeriodRange(date(2026, 11, 30), date(2026, 12, 6), "week")

# The derived all-time SQL of each view as it was at 8991db19 (before 24b),
# captured from the code at that commit. A request with no channel/agent filter
# must still send exactly this.
_BEFORE = {
    "v_dept_pic_performance": (
        "SELECT COALESCE(department, 'Unknown') AS department, "
        "COALESCE(pic, 'Unassigned') AS pic, COUNT(*) AS cases, "
        "AVG(TIMESTAMP_DIFF(first_response_at, created_at, MINUTE)) AS avg_first_response_min, "
        "AVG(TIMESTAMP_DIFF(resolved_at, created_at, MINUTE)) AS avg_resolution_min, "
        "SAFE_DIVIDE(COUNTIF(resolved_at IS NOT NULL), COUNT(*)) AS resolution_rate "
        "FROM `p.d.conversations` GROUP BY department, pic ORDER BY cases DESC"
    ),
    "v_reopen_rate": (
        "SELECT COALESCE(dealer, 'Unknown') AS dealer, "
        "COALESCE(department, 'Unknown') AS department, "
        "COALESCE(pic, 'Unassigned') AS pic, COUNT(*) AS cases, "
        "COUNTIF(reopen_count > 0) AS reopened, "
        "SAFE_DIVIDE(COUNTIF(reopen_count > 0), COUNT(*)) AS reopen_rate "
        "FROM `p.d.conversations` GROUP BY dealer, department, pic"
    ),
}


class _Job:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        return self._rows


class _Client:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self._rows = rows or []
        self.queries: list[str] = []
        self.configs: list[Any] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        self.queries.append(sql)
        self.configs.append(job_config)
        return _Job([dict(r) for r in self._rows])

    def params(self, i: int = 0) -> dict[str, Any]:
        cfg = self.configs[i]
        return {p.name: p.value for p in (getattr(cfg, "query_parameters", None) or [])}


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

_AGING_ROW = {
    "conversation_id": "1",
    "case_type": "Complaint",
    "division": "Sales",
    "dealer": "kl",
    "pic": "p",
    "status": "open",
    "channel": "WhatsApp",
    "agent_id": "7",
    "case_state": "wip",
    "created_at": None,
    "day": date(2026, 12, 1),
    "age_days": 2.0,
    "bucket_label": "1-3 days",
}


# --- the brief's three tests -------------------------------------------------


async def test_case_aging_filters_by_channel():
    client = _Client([_AGING_ROW])
    metrics = await _adapter(client).fetch_case_aging(None, MetricFilters(channel="WhatsApp"))
    assert "channel = @filter_channel" in client.queries[0]
    assert client.params()["filter_channel"] == "WhatsApp"
    assert "WhatsApp" not in client.queries[0]  # bound, never interpolated
    assert len(metrics.cases) == 1


async def test_department_performance_filters_by_agent():
    client = _Client(
        [
            {
                "department": "Sales",
                "pic": "p",
                "cases": 3,
                "avg_first_response_min": 1.0,
                "avg_resolution_min": 2.0,
                "resolution_rate": 0.5,
            }
        ]
    )
    # The departments endpoint reads two filtered views; both must accept it.
    metrics = await _adapter(client).fetch_departments(_WEEK, MetricFilters(agent_id="7"))
    filtered = [q for q in client.queries if "@filter_agent_id" in q]
    assert len(filtered) == 2
    assert all("COALESCE(agent_id, 'Unassigned') AS agent_id" in q for q in filtered)
    assert client.params()["filter_agent_id"] == "7"
    assert metrics.dept_pic[0].department == "Sales"


def test_an_endpoint_without_the_column_still_answers_400():
    client = _app(_adapter(_Client()))
    # dealer escalation has no department column
    r = client.get("/metrics/dealer-escalation", headers=_H, params={**_Q, "department": "x"})
    assert r.status_code == 400
    assert "department" in r.json()["detail"]
    # the concern pivot has no agent_id column
    r = client.get("/metrics/concern-pivot", headers=_H, params={**_Q, "agent_id": "7"})
    assert r.status_code == 400
    assert "agent_id" in r.json()["detail"]
    # the department view has no dealer column
    r = client.get("/metrics/departments", headers=_H, params={**_Q, "dealer": "kl"})
    assert r.status_code == 400


# --- unfiltered response unchanged after adding channel ------------------------


@pytest.mark.parametrize("view", EXTRA_DIMENSION_VIEWS)
@pytest.mark.parametrize("window", [False, True])
def test_unfiltered_response_unchanged_after_adding_channel(view: str, window: bool):
    """The derived aggregate for a request with no channel/agent filter is the
    same SQL as before the view gained the dimensions."""
    ddl = view_ddls("p", "d")[view]
    now = windowed_aggregate_sql(ddl, window=window, strip=("channel", "agent_id"))
    assert "channel" not in now
    assert "agent_id" not in now
    if not window and view in _BEFORE:
        assert now == _BEFORE[view]
    if window:
        assert " BETWEEN @start AND @end" in now


def test_unfiltered_sla_buckets_and_dealer_escalation_sql_match_the_old_aggregate():
    d = view_ddls("p", "d")
    sla = windowed_aggregate_sql(
        d["v_resolution_sla_buckets"], window=False, strip=("channel", "agent_id")
    )
    assert sla.startswith("SELECT COALESCE(case_type, 'Unknown') AS case_type, ")
    assert sla.endswith(
        "FROM `p.d.conversations` WHERE resolution_working_minutes IS NOT NULL "
        "GROUP BY case_type, bucket_label"
    )
    esc = windowed_aggregate_sql(
        d["v_dealer_escalation"], window=False, strip=("channel", "agent_id")
    )
    assert esc.startswith(
        "SELECT COALESCE(dealer, 'Unknown') AS dealer, COUNT(*) AS cases_escalated"
    )
    assert esc.endswith("WHERE dealer_escalated_at IS NOT NULL GROUP BY dealer")


@pytest.mark.parametrize("call", ["departments", "dealer_escalation", "sla_buckets"])
@pytest.mark.parametrize("period", [None, _WEEK])
async def test_unfiltered_request_sends_no_channel_or_agent_column(call: str, period):
    client = _Client()
    await getattr(_adapter(client), f"fetch_{call}")(period, MetricFilters())
    assert client.queries
    for sql in client.queries:
        assert "channel" not in sql, sql
        assert "agent_id" not in sql, sql


async def test_unfiltered_case_aging_rows_keep_their_pre_24b_shape():
    client = _Client([_AGING_ROW])
    metrics = await _adapter(client).fetch_case_aging(None, None)
    row = metrics.cases[0].__dict__
    assert "channel" not in row and "agent_id" not in row
    assert client.queries[0].startswith("SELECT * FROM")
    assert " WHERE " not in client.queries[0]


# --- filtered: the dimension is kept in the grain, filtered, not leaked --------


async def test_channel_filter_on_an_aggregate_keeps_channel_in_the_grain_then_drops_it():
    client = _Client(
        [{"channel": "Email", "case_type": "Complaint", "bucket_label": "<=1d", "cases": 4}]
    )
    metrics = await _adapter(client).fetch_sla_buckets(_WEEK, MetricFilters(channel="Email"))
    sql = client.queries[0]
    assert "GROUP BY channel, case_type, bucket_label" in sql
    assert "channel = @filter_channel" in sql
    assert client.params()["filter_channel"] == "Email"
    assert [r.cases for r in metrics.buckets] == [4]  # row type took no `channel`


async def test_both_filters_compose_on_dealer_escalation():
    client = _Client()
    await _adapter(client).fetch_dealer_escalation(
        None, MetricFilters(channel="Email", agent_id="7", dealer="kl")
    )
    sql = client.queries[0]
    for needle in (
        "channel = @filter_channel",
        "agent_id = @filter_agent_id",
        "dealer = @filter_dealer",
    ):
        assert needle in sql
    assert "GROUP BY channel, agent_id, dealer" in sql


async def test_agent_filter_only_keeps_agent_not_channel():
    client = _Client()
    await _adapter(client).fetch_sla_buckets(None, MetricFilters(agent_id="7"))
    sql = client.queries[0]
    assert "GROUP BY agent_id, case_type, bucket_label" in sql
    assert "channel" not in sql


def test_new_columns_are_registered_where_the_views_carry_them():
    for view in (*EXTRA_DIMENSION_VIEWS, "v_case_aging"):
        assert {"channel", "agent_id"} <= VIEW_COLUMNS[view], view
    assert VIEW_COLUMNS["v_concern_model_pivot"] == frozenset({"channel", "dealer"})


def test_concern_pivot_no_longer_registers_an_unreachable_division():
    assert "division" not in FILTER_COLUMNS
    # every registered column of the pivot is reachable by some request param
    assert VIEW_COLUMNS["v_concern_model_pivot"] <= set(FILTER_COLUMNS.values())
