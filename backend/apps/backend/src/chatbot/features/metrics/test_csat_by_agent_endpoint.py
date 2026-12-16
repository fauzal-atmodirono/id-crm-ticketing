"""GET /metrics/csat-by-agent (Task 31, RFP 4.63/4.72): `v_csat_by_agent` served.

BigQuery is never reached: a recording fake client returns canned rows, the
same harness `test_escalation_response.py` uses. Scope enforcement over the
real RBAC dependency lives in `authz/test_scope_enforcement.py`.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.filter_query import MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    BlockScope,
    CsatByAgentMetrics,
    CsatByAgentRow,
    EmptyMetricsQuery,
    MockMetricsQuery,
)
from chatbot.platform.config import Settings

_PERIOD = PeriodRange(date(2026, 12, 1), date(2026, 12, 31), "month")
_VIEW = "v_csat_by_agent"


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


def _bucket(
    agent_id: str,
    responses: int,
    score_sum: float | None,
    satisfied: int,
    cases: int = 0,
    channel: str = "Phone",
) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "channel": channel,
        "cases": cases or responses,
        "respondents": responses,
        "satisfied": satisfied,
        "score_sum": score_sum,
    }


def _adapter(client: _Client, **settings: Any) -> BigQueryMetricsQuery:
    return BigQueryMetricsQuery(
        Settings(_env_file=None, bigquery_project_id="proj", bigquery_dataset="ds", **settings),
        client=client,
    )


# --- the adapter ---------------------------------------------------------------------


async def test_rows_carry_responses_and_a_weighted_average() -> None:
    client = _Client([_bucket("29", 12, 54.0, 10, cases=20)])
    (row,) = (await _adapter(client).fetch_csat_by_agent(_PERIOD)).rows
    assert row.agent_id == "29" and row.channel == "Phone"
    assert (row.cases, row.responses, row.satisfied) == (20, 12, 10)
    assert row.avg_score == 4.5
    assert row.satisfied_rate == 10 / 12


async def test_the_period_read_is_bounded_and_re_aggregates_the_day_grain_view() -> None:
    client = _Client()
    metrics = await _adapter(client).fetch_csat_by_agent(_PERIOD)
    sql = client.queries[0]
    assert _VIEW in sql
    assert "day BETWEEN @start AND @end" in sql
    # The daily average is re-weighted by its respondents, never averaged.
    assert "SUM(avg_score * respondents)" in sql
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert params["start"] == date(2026, 12, 1) and params["end"] == date(2026, 12, 31)
    assert metrics.scopes["rows"].status == "ok"


async def test_the_all_time_read_is_unfiltered_and_says_so() -> None:
    client = _Client([_bucket("29", 1, 5.0, 1)])
    metrics = await _adapter(client).fetch_csat_by_agent(None)
    assert "BETWEEN" not in client.queries[0]
    assert metrics.scopes["rows"].status == "unfiltered"


async def test_ranking_needs_the_minimum_sample_and_is_per_channel() -> None:
    client = _Client(
        [
            _bucket("lucky", 1, 5.0, 1),  # 5.0 over 1: shown, never ranked
            _bucket("steady", 40, 176.0, 36),  # 4.4 over 40
            _bucket("solid", 20, 90.0, 18),  # 4.5 over 20 -> first
            _bucket("wa", 15, 60.0, 9, channel="WhatsApp"),  # its own channel
        ]
    )
    metrics = await _adapter(client).fetch_csat_by_agent(_PERIOD)
    got = {r.agent_id: (r.rank_in_channel, r.is_rankable) for r in metrics.rows}
    assert got == {
        "solid": (1, True),
        "steady": (2, True),
        "lucky": (None, False),
        "wa": (1, True),
    }
    assert metrics.ranking_min_samples == 10
    assert [r.agent_id for r in metrics.rows if r.channel == "Phone"] == [
        "solid",
        "steady",
        "lucky",
    ]


async def test_the_minimum_sample_comes_from_settings() -> None:
    client = _Client([_bucket("lucky", 1, 5.0, 1)])
    metrics = await _adapter(client, csat_ranking_min_samples=1).fetch_csat_by_agent(_PERIOD)
    assert metrics.rows[0].rank_in_channel == 1
    assert metrics.ranking_min_samples == 1


async def test_no_ratings_is_a_null_average_never_zero() -> None:
    client = _Client([_bucket("quiet", 0, None, 0, cases=7)])
    (row,) = (await _adapter(client).fetch_csat_by_agent(_PERIOD)).rows
    assert (row.cases, row.responses) == (7, 0)
    assert row.avg_score is None and row.satisfied_rate is None
    assert row.rank_in_channel is None


async def test_agent_and_channel_filters_are_bound() -> None:
    client = _Client()
    await _adapter(client).fetch_csat_by_agent(
        _PERIOD, MetricFilters(agent_id="29", channel="Phone")
    )
    sql = client.queries[0]
    assert "agent_id = @filter_agent_id" in sql and "channel = @filter_channel" in sql
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert params["filter_agent_id"] == "29" and params["filter_channel"] == "Phone"


async def test_a_failed_bigquery_read_is_unavailable_not_an_empty_ok() -> None:
    metrics = await _adapter(_Client(fail=True)).fetch_csat_by_agent(_PERIOD)
    assert metrics.rows == []
    assert metrics.scopes["rows"].status == "unavailable"


async def test_the_canned_ports_answer_too() -> None:
    assert (await MockMetricsQuery().fetch_csat_by_agent()).rows
    empty = await EmptyMetricsQuery().fetch_csat_by_agent()
    assert empty.rows == []


# --- the endpoint ------------------------------------------------------------------------

_H = {"x-api-key": "secret"}
_Q = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}


class _S:
    metrics_api_key = "secret"
    csat_by_agent_enabled = True


def _app(port: Any, settings: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, settings or _S()))
    return TestClient(app)


def test_the_endpoint_needs_the_key() -> None:
    assert _app(MockMetricsQuery()).get("/metrics/csat-by-agent", params=_Q).status_code == 401


def test_the_endpoint_is_off_while_the_view_is_off() -> None:
    class _Off(_S):
        csat_by_agent_enabled = False

    r = _app(MockMetricsQuery(), _Off()).get("/metrics/csat-by-agent", headers=_H, params=_Q)
    assert r.status_code == 404


def test_an_unsupported_filter_is_a_400() -> None:
    for name in ("dealer", "department", "team"):
        r = _app(_adapter(_Client())).get(
            "/metrics/csat-by-agent", headers=_H, params={**_Q, name: "kl"}
        )
        assert r.status_code == 400, name
        assert name in r.json()["detail"]


def test_a_bad_period_is_a_400() -> None:
    r = _app(MockMetricsQuery()).get(
        "/metrics/csat-by-agent", headers=_H, params={"from": "2026-12-31", "to": "2026-12-01"}
    )
    assert r.status_code == 400


class _FailedPort(MockMetricsQuery):
    async def fetch_csat_by_agent(self, period=None, filters=None):  # type: ignore[no-untyped-def]
        metrics = CsatByAgentMetrics(rows=[], ranking_min_samples=10)
        metrics.attach_scopes(
            {"rows": BlockScope(status="unavailable", period=period, supported_granularity=None)}
        )
        return metrics


def test_a_failed_read_reports_an_unavailable_scope() -> None:
    r = _app(_FailedPort()).get("/metrics/csat-by-agent", headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


def test_the_endpoint_serialises_the_pinned_shape() -> None:
    class _Port(MockMetricsQuery):
        seen: Any = None

        async def fetch_csat_by_agent(self, period=None, filters=None):  # type: ignore[no-untyped-def]
            self.seen = (period, filters.active if filters is not None else None)
            metrics = CsatByAgentMetrics(
                rows=[CsatByAgentRow("29", "Phone", 20, 12, 4.5, 10, 10 / 12, True, 1)],
                ranking_min_samples=10,
            )
            metrics.attach_scopes(
                {"rows": BlockScope(status="ok", period=period, supported_granularity=None)}
            )
            return metrics

    port = _Port()
    r = _app(port).get("/metrics/csat-by-agent", headers=_H, params={**_Q, "channel": "Phone"})
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [
        {
            "agent_id": "29",
            "channel": "Phone",
            "cases": 20,
            "responses": 12,
            "avg_score": 4.5,
            "satisfied": 10,
            "satisfied_rate": 10 / 12,
            "is_rankable": True,
            "rank_in_channel": 1,
        }
    ]
    assert body["ranking_min_samples"] == 10
    assert body["scopes"]["rows"]["status"] == "ok"
    assert port.seen[0] == _PERIOD
    assert port.seen[1] == {"channel": "Phone"}
