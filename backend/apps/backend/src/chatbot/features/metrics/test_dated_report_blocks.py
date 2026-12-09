"""The dated report views and the rows the adapter builds from them.

P4 (e1e43c25, Aug 2026) gave nine report views a `day` column so a period
could filter them, but nothing else moved with it: the no-period path kept
running `SELECT * FROM <view>` and handed `day` to row types that have no
such field, and the period path re-bucketed with `SUM(value_column)`, which
drops every rate/average/quantile column and adds a `bucket` field those row
types also lack. Every one of those blocks therefore failed (fail-open, so
the reports rendered empty) from the day proton first read BigQuery on 9 Nov
2026 until this fix. The unit tests never saw it because their fake client
returns hand-written rows in the pre-P4 shape, which is why these tests pin
the SQL the adapter sends, and why the fix was also run against the live
warehouse before it shipped.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from datetime import date, datetime
from typing import Any

import pytest

from chatbot.features.metrics import sync
from chatbot.features.metrics.bigquery_schema import (
    DATED_AGGREGATE_VIEWS,
    view_ddls,
    windowed_aggregate_sql,
)
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.platform.config import Settings

_WEEK = PeriodRange(date(2026, 11, 30), date(2026, 12, 6), "week")

_VIEW_DATE = {
    "v_resolution_time": "DATE(resolved_at)",
    "v_resolution_sla_buckets": "DATE(resolved_at)",
    "v_dealer_escalation": "DATE(dealer_escalated_at)",
}


def _names(view: str, sql: str) -> bool:
    # `v_dealer_escalation` must not match `v_dealer_escalation_slowest_cases`.
    return re.search(rf"\b{view}\b", sql) is not None


class _Job:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        return self._rows


class _Client:
    """Canned rows by view name, recording every query and its job config."""

    def __init__(self, by_view: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._by_view = by_view or {}
        self.queries: list[str] = []
        self.configs: list[Any] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        self.queries.append(sql)
        self.configs.append(job_config)
        for view, rows in self._by_view.items():
            if _names(view, sql):
                return _Job(rows)
        return _Job([])

    def sql_for(self, view: str) -> str:
        hits = [q for q in self.queries if _names(view, q)]
        assert len(hits) == 1, (view, hits)
        return hits[0]


def _adapter(client: _Client) -> BigQueryMetricsQuery:
    settings = Settings(bigquery_project_id="proj", bigquery_dataset="ds")
    return BigQueryMetricsQuery(settings, client=client)


# --- the derived SQL ----------------------------------------------------------


@pytest.mark.parametrize("view", DATED_AGGREGATE_VIEWS)
def test_all_time_query_is_the_view_without_its_day_grain(view: str) -> None:
    sql = windowed_aggregate_sql(view_ddls("p", "d")[view], window=False)
    assert " AS day" not in sql
    assert "GROUP BY day" not in sql
    assert "@start" not in sql
    assert "CREATE" not in sql
    assert "FROM `p.d.conversations`" in sql


@pytest.mark.parametrize("view", DATED_AGGREGATE_VIEWS)
def test_window_query_filters_on_the_date_the_view_is_keyed_on(view: str) -> None:
    sql = windowed_aggregate_sql(view_ddls("p", "d")[view], window=True)
    expr = _VIEW_DATE.get(view, "DATE(created_at)")
    assert f"{expr} BETWEEN @start AND @end" in sql
    assert " AS day" not in sql


def test_window_is_anded_onto_a_view_that_already_has_a_where() -> None:
    sql = windowed_aggregate_sql(view_ddls("p", "d")["v_resolution_time"], window=True)
    assert "WHERE DATE(resolved_at) BETWEEN @start AND @end AND resolved_at IS NOT NULL" in sql
    assert sql.count(" WHERE ") == 1


def test_window_uses_the_reporting_timezone() -> None:
    ddl = view_ddls("p", "d", reporting_timezone="Asia/Kuala_Lumpur")["v_sla_achievement"]
    sql = windowed_aggregate_sql(ddl, window=True)
    assert "DATE(created_at, 'Asia/Kuala_Lumpur') BETWEEN @start AND @end" in sql


def test_a_ddl_of_an_unexpected_shape_is_refused() -> None:
    with pytest.raises(ValueError):
        windowed_aggregate_sql("CREATE OR REPLACE VIEW `p.d.v_x` AS SELECT 1 AS x", window=False)


def test_ensure_views_and_the_adapter_share_one_settings_mapping() -> None:
    """The adapter derives its queries from `view_ddls_for_settings`; the live
    views must come from the same call, or a time zone could reach one and
    not the other."""
    assert "view_ddls_for_settings(settings)" in inspect.getsource(sync.ensure_views)


def test_every_dated_view_exists() -> None:
    assert set(DATED_AGGREGATE_VIEWS) <= set(view_ddls("p", "d"))


# --- the adapter reads the derived SQL ------------------------------------------

_CALLCENTRE_DATED = (
    "v_sla_achievement",
    "v_tasks_per_agent",
    "v_first_response_by_channel",
    "v_resolution_time",
    "v_nps_by_agent",
)


@pytest.mark.parametrize(
    ("fetch", "views"),
    [
        ("fetch_callcenter", _CALLCENTRE_DATED),
        ("fetch_departments", ("v_dept_pic_performance", "v_reopen_rate")),
        ("fetch_dealer_escalation", ("v_dealer_escalation",)),
        ("fetch_sla_buckets", ("v_resolution_sla_buckets",)),
    ],
)
@pytest.mark.parametrize("period", [None, _WEEK])
def test_dated_blocks_never_select_the_day_grain_view(
    fetch: str, views: tuple[str, ...], period: PeriodRange | None
) -> None:
    client = _Client()
    asyncio.run(getattr(_adapter(client), fetch)(period))
    for view in views:
        sql = client.sql_for(view)
        assert f"`proj.ds.{view}`" not in sql
        assert "FROM `proj.ds.conversations`" in sql
        assert ("BETWEEN @start AND @end" in sql) is (period is not None)


def test_callcenter_with_a_period_returns_every_block() -> None:
    client = _Client(
        {
            "v_sla_achievement": [
                {
                    "channel": "WhatsApp",
                    "division": "Sales",
                    "with_sla": 4,
                    "met": 3,
                    "sla_achievement_rate": 0.75,
                }
            ],
            "v_complaint_type_ranking": [
                {
                    "category": "Billing",
                    "subcategory": "Late",
                    "division": "Finance",
                    "cases": 2,
                    "share_pct": 0.5,
                }
            ],
        }
    )
    result = asyncio.run(_adapter(client).fetch_callcenter(_WEEK))
    assert result.sla[0].sla_achievement_rate == 0.75
    assert result.complaint_types[0].cases == 2
    assert result.scopes["sla"].status == "ok"
    config = client.configs[client.queries.index(client.sql_for("v_sla_achievement"))]
    params = {p.name: (p.type_, p.value) for p in config.query_parameters}
    assert params["start"] == ("DATE", date(2026, 11, 30))
    assert params["end"] == ("DATE", date(2026, 12, 6))


def test_category_by_vehicle_model_sums_away_case_detail() -> None:
    client = _Client(
        {
            "v_category_by_vehicle_model": [
                {
                    "category": "Service",
                    "subcategory": "Booking",
                    "vehicle_model": "X50",
                    "case_type": "Enquiry",
                    "cases": 7,
                }
            ]
        }
    )
    result = asyncio.run(_adapter(client).fetch_departments())
    sql = client.sql_for("v_category_by_vehicle_model")
    assert "SUM(cases) AS cases" in sql
    assert "GROUP BY category, subcategory, vehicle_model, case_type" in sql
    assert result.category_by_vehicle_model[0].cases == 7


def _aging_row(conversation_id: str, day: date) -> dict[str, Any]:
    return {
        "conversation_id": conversation_id,
        "case_type": "Complaint",
        "division": "Aftersales",
        "dealer": "petaling_jaya",
        "pic": "Unassigned",
        "status": "open",
        "case_state": "in_progress",
        "created_at": datetime(day.year, day.month, day.day, 9, 0),
        "day": day,
        "age_days": 3.0,
        "bucket_label": "1-3 days",
    }


def test_case_aging_reads_the_live_view_shape_and_filters_by_day() -> None:
    client = _Client(
        {"v_case_aging": [_aging_row("1", date(2026, 12, 2)), _aging_row("2", date(2026, 11, 1))]}
    )
    all_time = asyncio.run(_adapter(client).fetch_case_aging())
    assert [c.conversation_id for c in all_time.cases] == ["1", "2"]
    assert all_time.cases[0].case_state == "in_progress"
    week = asyncio.run(
        _adapter(_Client({"v_case_aging": client._by_view["v_case_aging"]})).fetch_case_aging(_WEEK)
    )
    assert [c.conversation_id for c in week.cases] == ["1"]


def test_after_hours_all_time_rolls_days_up_to_months() -> None:
    client = _Client(
        {
            "v_volume_after_hours": [
                {
                    "month": "2026-12",
                    "channel": "WhatsApp",
                    "arrival_window": "after_hours",
                    "volume": 9,
                }
            ]
        }
    )
    result = asyncio.run(_adapter(client).fetch_after_hours())
    sql = client.sql_for("v_volume_after_hours")
    assert "SUM(volume) AS volume" in sql
    assert "GROUP BY month, channel, arrival_window" in sql
    assert result.volume[0].volume == 9


def test_by_tag_all_time_rolls_days_up_to_months() -> None:
    client = _Client(
        {
            "v_volume_by_tag": [
                {"month": "2026-12", "tag": "escalate", "channel": "Email", "cases": 2}
            ]
        }
    )
    result = asyncio.run(_adapter(client).fetch_by_tag())
    sql = client.sql_for("v_volume_by_tag")
    assert "FORMAT_DATE('%Y-%m', day) AS month" in sql
    assert "SUM(cases) AS cases" in sql
    assert result.by_tag[0].cases == 2
