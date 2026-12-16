"""Task 32 (RFP 4.70, 4.56-7): complaint-only ranking, complaint peak hours
and complaint-only root cause.

The audit found the complaint ranking and the peak hours counting every case
type, with no date to period-filter on, and the AI root cause (a week-over-week
volume proxy) counting every case type too. These are the replacements.

BigQuery is never reached: the SQL is asserted structurally (decision D2) and a
recording fake client returns canned rows, the same harness
`test_csat_by_agent_endpoint.py` uses. Scope enforcement over the real RBAC
dependency lives in `authz/test_scope_enforcement.py`.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import (
    COMPLAINT_CASE_TYPE_PREFIX,
    COMPLAINT_ROOT_CAUSE_BASIS,
    view_ddls,
    view_ddls_for_settings,
)
from chatbot.features.metrics.filter_query import MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery, _case_type_prefixes
from chatbot.features.metrics.query_port import (
    BlockScope,
    ComplaintPeakHourRow,
    ComplaintRankingMetrics,
    ComplaintRankingRow,
    EmptyMetricsQuery,
    MockMetricsQuery,
)
from chatbot.platform.config import Settings

PROJECT, DATASET = "proj", "ds"
_PERIOD = PeriodRange(date(2026, 12, 1), date(2026, 12, 31), "month")
_COMPLAINT = "STARTS_WITH(LOWER(TRIM(COALESCE(case_type, ''))), 'complain')"
_NEW_VIEWS = {
    "v_complaint_ranking",
    "v_complaint_peak_hours",
    "v_complaint_root_cause",
    "v_response_attainment",
}


def _ddls(**kwargs: Any) -> dict[str, str]:
    return view_ddls(PROJECT, DATASET, **kwargs)


class _Job:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        return self._rows


class _Client:
    """Rows per view (matched on the view's backticked name in the SQL)."""

    def __init__(
        self, by_view: dict[str, list[dict[str, Any]]] | None = None, fail: bool = False
    ) -> None:
        self._by_view = by_view or {}
        self._fail = fail
        self.queries: list[str] = []
        self.configs: list[Any] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        self.queries.append(sql)
        self.configs.append(job_config)
        if self._fail:
            raise RuntimeError("view missing")
        for view, rows in self._by_view.items():
            if f".{view}`" in sql:
                return _Job([dict(r) for r in rows])
        return _Job([])


def _adapter(client: _Client, **settings: Any) -> BigQueryMetricsQuery:
    return BigQueryMetricsQuery(
        Settings(_env_file=None, bigquery_project_id=PROJECT, bigquery_dataset=DATASET, **settings),
        client=client,
    )


def _concern(division: str, category: str, subcategory: str, cases: int) -> dict[str, Any]:
    return {"division": division, "category": category, "subcategory": subcategory, "cases": cases}


def _hour(day_of_week: int, hour_of_day: int, volume: int) -> dict[str, Any]:
    return {"day_of_week": day_of_week, "hour_of_day": hour_of_day, "volume": volume}


# --- the views ------------------------------------------------------------------------


def test_the_new_views_are_absent_while_their_flags_are_off() -> None:
    assert not _NEW_VIEWS & set(_ddls())
    assert not _NEW_VIEWS & set(
        view_ddls_for_settings(
            Settings(_env_file=None, bigquery_project_id=PROJECT, bigquery_dataset=DATASET)
        )
    )


def test_flags_on_leave_every_existing_view_byte_identical() -> None:
    base = _ddls()
    on = _ddls(
        complaint_ranking_enabled=True,
        complaint_root_cause_enabled=True,
        response_attainment_enabled=True,
        sla_ack_minutes_by_channel_json='{"whatsapp": 4}',
    )
    assert {name: on[name] for name in base} == base
    assert set(on) - set(base) == _NEW_VIEWS


def test_the_settings_reach_the_views() -> None:
    ddls = view_ddls_for_settings(
        Settings(
            _env_file=None,
            bigquery_project_id=PROJECT,
            bigquery_dataset=DATASET,
            complaint_ranking_enabled=True,
            complaint_root_cause_enabled=True,
            response_attainment_enabled=True,
        )
    )
    assert set(ddls) >= _NEW_VIEWS


def test_complaint_ranking_counts_only_complaints() -> None:
    ddls = _ddls(complaint_ranking_enabled=True)
    for name in ("v_complaint_ranking", "v_complaint_peak_hours"):
        sql = ddls[name]
        assert f"`{PROJECT}.{DATASET}.{name}`" in sql
        assert f"WHERE created_at IS NOT NULL AND {_COMPLAINT} " in sql, name
    ranking = ddls["v_complaint_ranking"]
    # Ranked by the concern, never by case type: there is only one type here.
    assert "GROUP BY day, channel, dealer, division, category, subcategory" in ranking
    assert "COUNT(*) AS cases" in ranking
    # The same reading of "complaint" as the concern pivot and the escalation
    # ranking's ?case_type= prefix match.
    assert _case_type_prefixes("Complaint") == COMPLAINT_CASE_TYPE_PREFIX


def test_the_complaint_ranking_is_day_grain_in_kl() -> None:
    sql = _ddls(complaint_ranking_enabled=True)["v_complaint_ranking"]
    assert "SELECT DATE(created_at, 'Asia/Kuala_Lumpur') AS day, channel, dealer, " in sql


def _bigquery_dayofweek(moment: datetime) -> int:
    """BigQuery's EXTRACT(DAYOFWEEK ...): Sunday is 1, Saturday is 7."""
    return moment.isoweekday() % 7 + 1


def test_peak_hours_use_kl_time() -> None:
    """Every tenant's REPORTING_TIMEZONE defaults to UTC; these views are KL
    whatever it says, because the client's day and hours are Kuala Lumpur's."""
    sql = _ddls(complaint_ranking_enabled=True)["v_complaint_peak_hours"]
    assert "DATE(created_at, 'Asia/Kuala_Lumpur') AS day" in sql
    assert (
        "EXTRACT(DAYOFWEEK FROM created_at AT TIME ZONE 'Asia/Kuala_Lumpur') AS day_of_week" in sql
    )
    assert "EXTRACT(HOUR FROM created_at AT TIME ZONE 'Asia/Kuala_Lumpur') AS hour_of_day" in sql
    assert "DATE(created_at)" not in sql
    assert "FROM created_at)" not in sql

    # What BigQuery does with those expressions for a case at 23:30 UTC on
    # Tuesday 1 Dec 2026: 07:30 on Wednesday 2 Dec in Kuala Lumpur.
    zones = set(re.findall(r"AT TIME ZONE '([^']+)'", sql)) | set(
        re.findall(r"DATE\(created_at, '([^']+)'\)", sql)
    )
    assert len(zones) == 1
    local = datetime(2026, 12, 1, 23, 30, tzinfo=UTC).astimezone(ZoneInfo(zones.pop()))
    assert local.date() == date(2026, 12, 2)
    assert local.hour == 7
    assert _bigquery_dayofweek(local) == 4  # Wednesday; UTC would say Tuesday (3), 23:00


def test_the_kl_views_stay_kl_under_any_reporting_timezone() -> None:
    for zone in ("UTC", "Asia/Jakarta"):
        ddls = _ddls(
            reporting_timezone=zone,
            complaint_ranking_enabled=True,
            complaint_root_cause_enabled=True,
            response_attainment_enabled=True,
        )
        for name in _NEW_VIEWS:
            assert "Asia/Kuala_Lumpur" in ddls[name], (zone, name)
            assert "Asia/Jakarta" not in ddls[name], (zone, name)


# --- the ranking and peak hours read ----------------------------------------------------


async def test_the_ranking_is_ranked_by_cases_with_shares_of_all_complaints() -> None:
    client = _Client(
        {
            "v_complaint_ranking": [
                _concern("Sales", "Booking", "Delay", 3),
                _concern("After Sales", "Service", "Price", 6),
                _concern("After Sales", "Parts", "Availability", 3),
            ]
        }
    )
    metrics = await _adapter(client).fetch_complaint_ranking(_PERIOD)
    assert [(r.rank, r.subcategory, r.cases) for r in metrics.ranking] == [
        (1, "Price", 6),
        (2, "Availability", 3),  # ties share a rank; names break the order
        (2, "Delay", 3),
    ]
    assert [r.share_pct for r in metrics.ranking] == [0.5, 0.25, 0.25]
    assert metrics.complaints == 12
    assert metrics.timezone == "Asia/Kuala_Lumpur"


async def test_peak_hours_carry_the_day_of_week_and_put_the_peak_first() -> None:
    client = _Client(
        {
            "v_complaint_peak_hours": [
                _hour(2, 9, 3),
                _hour(4, 7, 5),  # Wednesday 07:00 KL
                _hour(1, 23, 1),
            ]
        }
    )
    metrics = await _adapter(client).fetch_complaint_ranking(_PERIOD)
    assert metrics.peak_hours == [
        ComplaintPeakHourRow(4, "Wednesday", 7, 5),
        ComplaintPeakHourRow(2, "Monday", 9, 3),
        ComplaintPeakHourRow(1, "Sunday", 23, 1),
    ]


async def test_the_period_read_is_bounded_and_sums_the_day_grain_views() -> None:
    client = _Client()
    metrics = await _adapter(client).fetch_complaint_ranking(_PERIOD)
    ranking_sql, hours_sql = client.queries
    assert "v_complaint_ranking" in ranking_sql and "v_complaint_peak_hours" in hours_sql
    for sql, config in zip(client.queries, client.configs, strict=True):
        assert "day BETWEEN @start AND @end" in sql
        params = {p.name: p.value for p in config.query_parameters}
        assert (params["start"], params["end"]) == (date(2026, 12, 1), date(2026, 12, 31))
    assert "SUM(cases) AS cases" in ranking_sql
    assert "GROUP BY division, category, subcategory" in ranking_sql
    assert "SUM(cases) AS volume" in hours_sql
    assert "GROUP BY day_of_week, hour_of_day" in hours_sql
    assert metrics.scopes["ranking"].status == "ok"
    assert metrics.scopes["peak_hours"].status == "ok"


async def test_the_all_time_read_is_unfiltered_and_says_so() -> None:
    client = _Client({"v_complaint_ranking": [_concern("D", "C", "S", 1)]})
    metrics = await _adapter(client).fetch_complaint_ranking(None)
    assert all("BETWEEN" not in sql for sql in client.queries)
    assert metrics.scopes["ranking"].status == "unfiltered"
    assert metrics.scopes["peak_hours"].status == "unfiltered"


async def test_channel_and_dealer_filters_are_bound_on_both_blocks() -> None:
    client = _Client()
    await _adapter(client).fetch_complaint_ranking(
        _PERIOD, MetricFilters(channel="WhatsApp", dealer="kl")
    )
    for sql, config in zip(client.queries, client.configs, strict=True):
        assert "channel = @filter_channel" in sql and "dealer = @filter_dealer" in sql
        params = {p.name: p.value for p in config.query_parameters}
        assert params["filter_channel"] == "WhatsApp" and params["filter_dealer"] == "kl"


async def test_a_failed_read_is_unavailable_and_the_total_is_unmeasured() -> None:
    metrics = await _adapter(_Client(fail=True)).fetch_complaint_ranking(_PERIOD)
    assert metrics.ranking == [] and metrics.peak_hours == []
    assert metrics.scopes["ranking"].status == "unavailable"
    assert metrics.scopes["peak_hours"].status == "unavailable"
    # Not 0: nothing was counted.
    assert metrics.complaints is None


async def test_a_quiet_period_is_zero_complaints_not_unmeasured() -> None:
    metrics = await _adapter(_Client()).fetch_complaint_ranking(_PERIOD)
    assert metrics.complaints == 0
    assert metrics.scopes["ranking"].status == "ok"


async def test_the_canned_ports_answer_too() -> None:
    assert (await MockMetricsQuery().fetch_complaint_ranking()).ranking
    empty = await EmptyMetricsQuery().fetch_complaint_ranking()
    assert empty.ranking == [] and empty.peak_hours == []


# --- the call-centre complaint_types block ----------------------------------------------


async def test_callcenter_complaint_types_count_only_complaints_with_the_flag() -> None:
    """The Departments page's existing "Complaint-Type Ranking" reads
    /metrics/callcenter's `complaint_types`, labelled all-time. With the flag
    it is read from the complaint-only view in the same row shape, still
    all-time (the page's badge says so), so the page needs no change."""
    row = {
        "category": "Service",
        "subcategory": "Price",
        "division": "After Sales",
        "cases": 4,
        "share_pct": 1.0,
    }
    client = _Client({"v_complaint_ranking": [row]})
    metrics = await _adapter(client, complaint_ranking_enabled=True).fetch_callcenter(_PERIOD)
    (sql,) = [q for q in client.queries if "v_complaint" in q]
    assert "v_complaint_type_ranking" not in " ".join(client.queries)
    assert "BETWEEN" not in sql
    assert "SAFE_DIVIDE(SUM(cases), SUM(SUM(cases)) OVER ()) AS share_pct" in sql
    assert [(r.subcategory, r.cases, r.share_pct) for r in metrics.complaint_types] == [
        ("Price", 4, 1.0)
    ]
    assert metrics.scopes["complaint_types"].status == "unfiltered"


async def test_callcenter_complaint_types_are_unchanged_without_the_flag() -> None:
    client = _Client()
    await _adapter(client).fetch_callcenter(None)
    assert "SELECT * FROM `proj.ds.v_complaint_type_ranking`" in client.queries
    assert all("v_complaint_ranking" not in q for q in client.queries)


# --- the root cause --------------------------------------------------------------------


def test_root_cause_covers_complaints_only() -> None:
    sql = _ddls(complaint_root_cause_enabled=True)["v_complaint_root_cause"]
    assert f"WHERE created_at IS NOT NULL AND {_COMPLAINT})" in sql
    # Kuala Lumpur weeks, Monday to Sunday, like the AI proxy's week buckets.
    assert "DATE_TRUNC(DATE(created_at, 'Asia/Kuala_Lumpur'), WEEK(MONDAY)) AS day" in sql
    assert "DATE_TRUNC(CURRENT_DATE('Asia/Kuala_Lumpur'), WEEK(MONDAY)) AS week_complete" in sql
    # The detail level of the taxonomy rides on the row, with its coverage.
    assert "NULLIF(TRIM(case_detail), '') AS case_detail" in sql
    assert "COUNTIF(case_detail IS NOT NULL) AS case_detail_recorded" in sql
    assert "ARRAY_AGG(STRUCT(case_detail, cases) ORDER BY cases DESC, case_detail)" in sql
    assert "AS case_details" in sql
    assert "Complaint cases only" in COMPLAINT_ROOT_CAUSE_BASIS
    assert "case_detail" in COMPLAINT_ROOT_CAUSE_BASIS


def test_the_complaint_root_cause_keeps_the_ai_proxy_row_shape() -> None:
    """The Bot report's existing "Recurring Issues" block reads these columns
    and keys a row by category/subcategory, so one row per (week, category,
    subcategory) -- the case detail is nested, never a row of its own."""
    ddls = _ddls(complaint_root_cause_enabled=True)
    sql = ddls["v_complaint_root_cause"]
    for column in (
        "w.day",
        "w.category",
        "w.subcategory",
        "w.cases",
        "w.escalated_cases",
        "AS prev_week_cases",
        "AS wow_change",
        "AS week_complete",
        "AS wow_growth_rate",
        "AS root_cause_basis",
    ):
        assert column in sql, column
    assert "GROUP BY day, category, subcategory)" in sql


async def test_ai_performance_reads_the_complaint_root_cause_with_the_flag() -> None:
    row = {
        "day": date(2026, 11, 30),
        "category": "Service",
        "subcategory": "Price",
        "cases": 3,
        "case_details": [{"case_detail": "Labour charge", "cases": 2}],
    }
    client = _Client({"v_complaint_root_cause": [row]})
    metrics = await _adapter(client, complaint_root_cause_enabled=True).fetch_ai_performance(
        _PERIOD
    )
    assert any("v_complaint_root_cause" in q for q in client.queries)
    assert all("v_ai_root_cause" not in q for q in client.queries)
    (got,) = metrics.blocks["root_cause"]
    assert got["day"] == "2026-11-30"
    assert got["case_details"] == [{"case_detail": "Labour charge", "cases": 2}]
    assert metrics.scopes["root_cause"].status == "ok"


async def test_ai_performance_root_cause_is_unchanged_without_the_flag() -> None:
    client = _Client()
    await _adapter(client).fetch_ai_performance(None)
    assert "SELECT * FROM `proj.ds.v_ai_root_cause`" in client.queries
    assert all("v_complaint_root_cause" not in q for q in client.queries)


async def test_a_failed_complaint_root_cause_read_is_unavailable() -> None:
    class _FailsRootCause(_Client):
        def query(self, sql: str, job_config: Any = None) -> _Job:
            if "v_complaint_root_cause" in sql:
                raise RuntimeError("view missing")
            return super().query(sql, job_config)

    metrics = await _adapter(
        _FailsRootCause(), complaint_root_cause_enabled=True
    ).fetch_ai_performance(_PERIOD)
    assert metrics.blocks["root_cause"] == []
    assert metrics.scopes["root_cause"].status == "unavailable"


# --- the endpoint ----------------------------------------------------------------------

_H = {"x-api-key": "secret"}
_Q = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}
_PATH = "/metrics/complaint-ranking"


class _S:
    metrics_api_key = "secret"
    complaint_ranking_enabled = True


def _app(port: Any, settings: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, settings or _S()))
    return TestClient(app)


def test_the_endpoint_needs_the_key() -> None:
    assert _app(MockMetricsQuery()).get(_PATH, params=_Q).status_code == 401


def test_flag_off_returns_404() -> None:
    class _Off(_S):
        complaint_ranking_enabled = False

    r = _app(MockMetricsQuery(), _Off()).get(_PATH, headers=_H, params=_Q)
    assert r.status_code == 404


def test_an_unsupported_filter_is_a_400() -> None:
    for name in ("agent_id", "department", "team"):
        r = _app(_adapter(_Client())).get(_PATH, headers=_H, params={**_Q, name: "x"})
        assert r.status_code == 400, name
        assert name in r.json()["detail"]


def test_an_unsupported_filter_is_a_400_whatever_the_port() -> None:
    r = _app(MockMetricsQuery()).get(_PATH, headers=_H, params={**_Q, "agent_id": "7"})
    assert r.status_code == 400


def test_a_bad_period_is_a_400() -> None:
    r = _app(MockMetricsQuery()).get(
        _PATH, headers=_H, params={"from": "2026-12-31", "to": "2026-12-01"}
    )
    assert r.status_code == 400


class _FailedPort(MockMetricsQuery):
    async def fetch_complaint_ranking(self, period=None, filters=None):  # type: ignore[no-untyped-def]
        metrics = ComplaintRankingMetrics(
            ranking=[], peak_hours=[], complaints=None, timezone="Asia/Kuala_Lumpur"
        )
        down = BlockScope(status="unavailable", period=period, supported_granularity=None)
        metrics.attach_scopes({"ranking": down, "peak_hours": down})
        return metrics


def test_a_failed_read_reports_an_unavailable_scope() -> None:
    r = _app(_FailedPort()).get(_PATH, headers=_H, params=_Q)
    assert r.status_code == 200
    body = r.json()
    assert body["ranking"] == [] and body["complaints"] is None
    assert body["scopes"]["ranking"]["status"] == "unavailable"
    assert body["scopes"]["peak_hours"]["status"] == "unavailable"


def test_the_endpoint_serialises_the_pinned_shape() -> None:
    class _Port(MockMetricsQuery):
        seen: Any = None

        async def fetch_complaint_ranking(self, period=None, filters=None):  # type: ignore[no-untyped-def]
            self.seen = (period, filters.active if filters is not None else None)
            metrics = ComplaintRankingMetrics(
                ranking=[ComplaintRankingRow(1, "After Sales", "Service", "Price", 6, 0.5)],
                peak_hours=[ComplaintPeakHourRow(4, "Wednesday", 7, 5)],
                complaints=12,
                timezone="Asia/Kuala_Lumpur",
            )
            ok = BlockScope(status="ok", period=period, supported_granularity=None)
            metrics.attach_scopes({"ranking": ok, "peak_hours": ok})
            return metrics

    port = _Port()
    r = _app(port).get(_PATH, headers=_H, params={**_Q, "channel": "WhatsApp"})
    assert r.status_code == 200
    body = r.json()
    assert body["ranking"] == [
        {
            "rank": 1,
            "division": "After Sales",
            "category": "Service",
            "subcategory": "Price",
            "cases": 6,
            "share_pct": 0.5,
        }
    ]
    assert body["peak_hours"] == [
        {"day_of_week": 4, "day_name": "Wednesday", "hour_of_day": 7, "volume": 5}
    ]
    assert body["complaints"] == 12
    assert body["timezone"] == "Asia/Kuala_Lumpur"
    assert body["scopes"]["ranking"]["status"] == "ok"
    assert port.seen == (_PERIOD, {"channel": "WhatsApp"})
