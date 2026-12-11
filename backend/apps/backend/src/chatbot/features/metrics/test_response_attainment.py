"""Task 32 (RFP 4.65, C1-S8): per-channel first-response attainment.

`v_sla_achievement` measures RESOLUTION against the case deadline; nothing
measured the first response against a target. This is, of the cases whose
first response is due (answered, or unanswered past the target), the share
answered within the channel's first-response target -- the SLA engine's own
per-channel targets (SLA_ACK_MINUTES_BY_CHANNEL_JSON), never a new one. A
channel with no target has no attainment: null, never 0.

BigQuery is never reached (decision D2): the SQL is asserted structurally and a
recording fake client returns canned rows. Scope enforcement over the real RBAC
dependency lives in `authz/test_scope_enforcement.py`.
"""

from __future__ import annotations

import operator
import re
from datetime import date
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import view_ddls, view_ddls_for_settings
from chatbot.features.metrics.filter_query import MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    BlockScope,
    EmptyMetricsQuery,
    MockMetricsQuery,
    ResponseAttainmentMetrics,
    ResponseAttainmentRow,
)
from chatbot.platform.config import Settings

PROJECT, DATASET = "proj", "ds"
_PERIOD = PeriodRange(date(2026, 12, 1), date(2026, 12, 31), "month")
_VIEW = "v_response_attainment"


def _ddl(**kwargs: Any) -> str:
    return view_ddls(PROJECT, DATASET, response_attainment_enabled=True, **kwargs)[_VIEW]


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


def _adapter(client: _Client, **settings: Any) -> BigQueryMetricsQuery:
    return BigQueryMetricsQuery(
        Settings(_env_file=None, bigquery_project_id=PROJECT, bigquery_dataset=DATASET, **settings),
        client=client,
    )


def _bucket(
    channel: str,
    target: float | None,
    cases: int,
    responded: int,
    met: int | None,
    overdue: int | None = None,
    in_flight: int | None = None,
    closed_unanswered: int | None = None,
) -> dict[str, Any]:
    """A row as the window rollup returns it. The unanswered split defaults to
    what the view gives: 0 where there is a target, NULL where there is none."""

    def _split(value: int | None) -> int | None:
        return value if value is not None or target is None else 0

    return {
        "channel": channel,
        "target_minutes": target,
        "cases": cases,
        "responded": responded,
        "met": met,
        "overdue": _split(overdue),
        "in_flight": _split(in_flight),
        "closed_unanswered": _split(closed_unanswered),
    }


# The view's per-case COUNTIF predicates, read back out of the DDL so a test
# can run the view's OWN conditions over synthetic cases (BigQuery is never
# reached). `responded`'s COUNTIF has one closing paren; the target-gated ones
# have two (the IF around them).
_COUNTIF = re.compile(r"COUNTIF\(([^()]*)\)\)? AS (\w+)")
_OPS = {"<=": operator.le, ">": operator.gt}


def _holds(predicate: str, case: dict[str, Any]) -> bool:
    """One COUNTIF predicate (`a AND b ...`) on one case, with SQL's NULL rule
    for comparisons: a comparison with a NULL side is unknown, not counted.
    Any term shape not understood here is a KeyError -- a loud failure, never
    a silently skipped condition."""
    for term in predicate.split(" AND "):
        if term.endswith(" IS NOT NULL"):
            ok = case[term.removesuffix(" IS NOT NULL")] is not None
        elif term.endswith(" IS NULL"):
            ok = case[term.removesuffix(" IS NULL")] is None
        else:
            left, op, right = term.split(" ")
            a, b = case[left], case[right]
            ok = a is not None and b is not None and _OPS[op](a, b)
        if not ok:
            return False
    return True


def _view_counts(sql: str, cases: list[dict[str, Any]]) -> dict[str, int]:
    predicates = {column: pred for pred, column in _COUNTIF.findall(sql)}
    return {
        column: sum(_holds(pred, case) for case in cases) for column, pred in predicates.items()
    }


def _case(response: float | None, closed: bool, age: float, target: float = 2.0) -> dict[str, Any]:
    return {
        "response_minutes": response,
        "resolved_at": "2026-12-01T10:00:00Z" if closed else None,
        "age_minutes": age,
        "target_minutes": target,
    }


# --- the view ---------------------------------------------------------------------------


def test_the_view_is_absent_while_the_flag_is_off() -> None:
    assert _VIEW not in view_ddls(PROJECT, DATASET)


def test_targets_come_from_the_sla_engines_per_channel_map() -> None:
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 4, "call": 0.333, "email": 960}')
    # The SLA engine's short keys: Phone is "call", every other channel its
    # lower-cased report name.
    assert "CASE IF(channel = 'Phone', 'call', LOWER(channel))" in sql
    assert "WHEN 'whatsapp' THEN 4.0" in sql
    assert "WHEN 'call' THEN 0.333" in sql
    assert "WHEN 'email' THEN 960.0" in sql
    assert "ELSE NULL END AS target_minutes" in sql


def test_no_configured_target_is_a_null_target_never_a_default() -> None:
    """Empty map: the SLA engine falls back to SLA_RESPONSE_HOURS for alerts,
    but that is a code default, not a target anyone set for a channel -- the
    report says "no target" rather than measuring against it."""
    for raw in ("", "not json", "[1, 2]", '{"whatsapp": "fast", "web": -5, "sms": 0}'):
        sql = _ddl(sla_ack_minutes_by_channel_json=raw)
        assert "CAST(NULL AS FLOAT64) AS target_minutes" in sql, raw


def test_a_channel_key_cannot_smuggle_sql_into_the_ddl() -> None:
    """Config is not a trust boundary worth betting a warehouse on: the key is
    a BigQuery string literal, its quote escaped."""
    sql = _ddl(sla_ack_minutes_by_channel_json='{"web\'); DROP TABLE x--": 5}')
    assert "WHEN 'web\\'); DROP TABLE x--' THEN 5.0" in sql


def test_met_is_null_where_there_is_no_target() -> None:
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 4}')
    assert (
        "IF(target_minutes IS NULL, NULL, COUNTIF(response_minutes <= target_minutes)) AS met"
        in sql
    )
    assert "COUNTIF(response_minutes IS NOT NULL) AS responded" in sql
    assert "GROUP BY day, channel, dealer, target_minutes, clock" in sql


_AGE = "TIMESTAMP_DIFF(COALESCE(resolved_at, CURRENT_TIMESTAMP()), created_at, SECOND) / 60.0"
_OVERDUE = (
    "IF(target_minutes IS NULL, NULL, "
    "COUNTIF(response_minutes IS NULL AND age_minutes > target_minutes)) AS overdue"
)


def test_overdue_unanswered_cases_count_as_misses_in_the_view() -> None:
    """An unanswered case older than its target is a miss, open or not: its
    age runs to now while it is open, to its resolution once closed."""
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 2}')
    assert f"{_AGE} AS age_minutes" in sql
    assert _OVERDUE in sql


def test_a_case_closed_without_a_reply_after_its_target_is_a_miss() -> None:
    """The overdue test is on age alone, never on status: a case resolved with
    no reply is aged to its `resolved_at`, so one closed after the target is
    overdue and one closed inside it is not."""
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 2}')
    assert "COALESCE(resolved_at, CURRENT_TIMESTAMP())" in sql
    overdue = sql.split(" AS overdue")[0].rsplit("IF(target_minutes IS NULL", 1)[1]
    assert "status" not in overdue


def test_overdue_is_null_without_a_target() -> None:
    sql = _ddl()  # no targets configured at all
    assert "CAST(NULL AS FLOAT64) AS target_minutes" in sql
    assert _OVERDUE in sql  # IF(target IS NULL, NULL, ...): NULL, never 0


def test_the_age_is_wall_clock_on_both_clocks() -> None:
    """Responses follow the SLA engine's clock; an unanswered case's age is
    always calendar time, so on the working clock it is an upper bound (and
    the basis says so)."""
    for working in (False, True):
        sql = _ddl(response_attainment_working_hours=working)
        assert f"{_AGE} AS age_minutes" in sql, working


_IN_FLIGHT = (
    "IF(target_minutes IS NULL, NULL, COUNTIF(response_minutes IS NULL AND resolved_at IS NULL "
    "AND age_minutes <= target_minutes)) AS in_flight"
)
_CLOSED_UNANSWERED = (
    "IF(target_minutes IS NULL, NULL, COUNTIF(response_minutes IS NULL AND resolved_at IS NOT "
    "NULL AND age_minutes <= target_minutes)) AS closed_unanswered"
)


def test_a_case_closed_without_a_reply_inside_its_target_is_not_in_flight() -> None:
    """Spam, a duplicate, a temporary close: resolved with no reply before the
    target passed. Frozen at `resolved_at`, it will never be judged -- not in
    flight, not overdue, but closed_unanswered."""
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 2}')
    assert _IN_FLIGHT in sql
    assert _CLOSED_UNANSWERED in sql
    counts = _view_counts(sql, [_case(None, closed=True, age=1.0)])
    assert (counts["in_flight"], counts["closed_unanswered"], counts["overdue"]) == (0, 1, 0)


def test_in_flight_counts_only_open_cases_inside_their_target() -> None:
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 2}')
    counts = _view_counts(
        sql,
        [
            _case(None, closed=False, age=1.0),  # open, inside: in flight
            _case(None, closed=False, age=2.0),  # open, exactly at the target: in flight
            _case(None, closed=False, age=3.0),  # open, past it: overdue
            _case(None, closed=True, age=1.0),  # closed inside it: closed_unanswered
            _case(1.0, closed=False, age=1.0),  # answered: responded
        ],
    )
    assert counts["in_flight"] == 2
    assert counts["overdue"] == 1
    assert counts["closed_unanswered"] == 1
    assert counts["responded"] == 1


def test_unanswered_is_overdue_plus_in_flight_plus_closed_unanswered() -> None:
    """On a target row the three split every unanswered case exactly once,
    across open/closed, inside/at/past the target, answered or not."""
    sql = _ddl(sla_ack_minutes_by_channel_json='{"whatsapp": 2}')
    grid = [
        _case(response, closed, age)
        for response in (None, 1.0, 5.0)
        for closed in (False, True)
        for age in (1.0, 2.0, 3.0)
    ]
    split = ("overdue", "in_flight", "closed_unanswered")
    for case in grid:
        counts = _view_counts(sql, [case])
        landed = sum(counts[name] for name in split)
        assert landed == (1 if case["response_minutes"] is None else 0), case
    totals = _view_counts(sql, grid)
    unanswered = len(grid) - totals["responded"]
    assert unanswered == sum(totals[name] for name in split) == 6


def test_the_unanswered_split_is_null_without_a_target() -> None:
    sql = _ddl()  # no targets configured at all
    assert _IN_FLIGHT in sql
    assert _CLOSED_UNANSWERED in sql


def test_the_clock_follows_the_sla_engines_working_hours_switch() -> None:
    calendar = _ddl()
    assert "TIMESTAMP_DIFF(first_response_at, created_at, SECOND) / 60.0 AS response_minutes" in (
        calendar
    )
    assert "'calendar' AS clock" in calendar
    working = _ddl(response_attainment_working_hours=True)
    assert "first_response_working_minutes AS response_minutes" in working
    assert "'working' AS clock" in working


def test_the_view_is_day_grain_in_kl() -> None:
    assert "SELECT DATE(created_at, 'Asia/Kuala_Lumpur') AS day, channel, dealer" in _ddl()


def test_the_settings_reach_the_view() -> None:
    sql = view_ddls_for_settings(
        Settings(
            _env_file=None,
            bigquery_project_id=PROJECT,
            bigquery_dataset=DATASET,
            response_attainment_enabled=True,
            sla_ack_minutes_by_channel_json='{"whatsapp": 4}',
            sla_working_hours_enabled=True,
        )
    )[_VIEW]
    assert "WHEN 'whatsapp' THEN 4.0" in sql
    assert "'working' AS clock" in sql


# --- the read ---------------------------------------------------------------------------


async def test_attainment_is_null_where_a_channel_has_no_target() -> None:
    client = _Client(
        [
            _bucket("WhatsApp", 4.0, cases=12, responded=10, met=8, in_flight=2),
            _bucket("Web", None, cases=5, responded=5, met=None),
        ]
    )
    metrics = await _adapter(client).fetch_response_attainment(_PERIOD)
    by_channel = {r.channel: r for r in metrics.rows}
    web = by_channel["Web"]
    assert web.target_minutes is None
    assert web.met is None
    assert (web.overdue, web.in_flight, web.closed_unanswered) == (None, None, None)
    assert web.attainment is None  # not 0: there is nothing to attain
    assert (web.cases, web.responded, web.unanswered) == (5, 5, 0)
    whatsapp = by_channel["WhatsApp"]
    assert whatsapp.attainment == 0.8
    assert (whatsapp.met, whatsapp.unanswered) == (8, 2)


async def test_nothing_due_is_a_null_attainment() -> None:
    """No case answered and none overdue (all still inside the target): there
    is nothing to attain yet."""
    client = _Client([_bucket("Email", 960.0, cases=3, responded=0, met=0, overdue=0, in_flight=3)])
    (row,) = (await _adapter(client).fetch_response_attainment(_PERIOD)).rows
    assert row.attainment is None
    assert (row.unanswered, row.overdue, row.in_flight, row.closed_unanswered) == (3, 0, 3, 0)


async def test_overdue_unanswered_cases_count_as_misses() -> None:
    """One case answered in time, one open past its target with no reply, one
    open inside its target: 1 of the 2 that are due, 50%. The in-flight case
    is not judged yet."""
    client = _Client(
        [_bucket("WhatsApp", 2.0, cases=3, responded=1, met=1, overdue=1, in_flight=1)]
    )
    (row,) = (await _adapter(client).fetch_response_attainment(_PERIOD)).rows
    assert row.attainment == 0.5
    assert (row.responded, row.met, row.unanswered, row.overdue, row.in_flight) == (
        1,
        1,
        2,
        1,
        1,
    )


async def test_closed_unanswered_cases_are_reported_outside_the_denominator() -> None:
    """A case closed with no reply inside its target is never judged: it is
    reported as closed_unanswered, not in flight, and the rate is unchanged.
    On a target row unanswered = overdue + in_flight + closed_unanswered."""
    client = _Client(
        [
            _bucket(
                "WhatsApp",
                2.0,
                cases=4,
                responded=1,
                met=1,
                overdue=1,
                in_flight=1,
                closed_unanswered=1,
            )
        ]
    )
    (row,) = (await _adapter(client).fetch_response_attainment(_PERIOD)).rows
    assert row.attainment == 0.5
    assert (row.in_flight, row.closed_unanswered) == (1, 1)
    assert row.unanswered == row.overdue + row.in_flight + row.closed_unanswered == 3


async def test_a_channel_that_ignores_overdue_cases_cannot_show_full_marks() -> None:
    """Every answered case in time, as many left unanswered past the target:
    50%, not the 100% an answered-only denominator would print."""
    client = _Client([_bucket("Email", 240.0, cases=4, responded=2, met=2, overdue=2)])
    (row,) = (await _adapter(client).fetch_response_attainment(_PERIOD)).rows
    assert row.attainment == 0.5


async def test_a_target_less_row_is_null_whatever_counts_it_carries() -> None:
    """Reviewer minor 7: even a target-less row that arrives with met=0 and
    overdue=0 (rather than the view's NULLs) has no attainment, no met and no
    overdue -- never 0%."""
    client = _Client(
        [
            _bucket(
                "Web",
                None,
                cases=4,
                responded=2,
                met=0,
                overdue=0,
                in_flight=0,
                closed_unanswered=0,
            )
        ]
    )
    (row,) = (await _adapter(client).fetch_response_attainment(_PERIOD)).rows
    assert row.target_minutes is None
    assert (row.met, row.overdue, row.in_flight, row.closed_unanswered, row.attainment) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert row.unanswered == 2


async def test_the_period_read_is_bounded_and_sums_the_day_grain_view() -> None:
    client = _Client()
    metrics = await _adapter(client).fetch_response_attainment(_PERIOD)
    sql = client.queries[0]
    assert _VIEW in sql
    assert "day BETWEEN @start AND @end" in sql
    assert "MAX(target_minutes) AS target_minutes" in sql
    assert "SUM(met) AS met" in sql
    assert "SUM(overdue) AS overdue" in sql
    assert "SUM(in_flight) AS in_flight" in sql
    assert "SUM(closed_unanswered) AS closed_unanswered" in sql
    assert "GROUP BY channel" in sql
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert (params["start"], params["end"]) == (date(2026, 12, 1), date(2026, 12, 31))
    assert metrics.scopes["rows"].status == "ok"


async def test_the_all_time_read_is_unfiltered_and_says_so() -> None:
    metrics = await _adapter(_Client()).fetch_response_attainment(None)
    assert metrics.scopes["rows"].status == "unfiltered"


async def test_the_clock_and_basis_travel_with_the_rows() -> None:
    metrics = await _adapter(_Client(), sla_working_hours_enabled=True).fetch_response_attainment(
        _PERIOD
    )
    assert metrics.clock == "working"
    assert metrics.timezone == "Asia/Kuala_Lumpur"
    assert "bot" in metrics.basis  # first_reply_created_at is also set by a bot reply
    calendar = await _adapter(_Client()).fetch_response_attainment(_PERIOD)
    assert calendar.clock == "calendar"


async def test_channel_and_dealer_filters_are_bound() -> None:
    client = _Client()
    await _adapter(client).fetch_response_attainment(
        _PERIOD, MetricFilters(channel="WhatsApp", dealer="kl")
    )
    sql = client.queries[0]
    assert "channel = @filter_channel" in sql and "dealer = @filter_dealer" in sql


async def test_a_failed_bigquery_read_is_unavailable_not_an_empty_ok() -> None:
    metrics = await _adapter(_Client(fail=True)).fetch_response_attainment(_PERIOD)
    assert metrics.rows == []
    assert metrics.scopes["rows"].status == "unavailable"


async def test_the_canned_ports_answer_too() -> None:
    assert (await MockMetricsQuery().fetch_response_attainment()).rows
    assert (await EmptyMetricsQuery().fetch_response_attainment()).rows == []


# --- the endpoint ----------------------------------------------------------------------

_H = {"x-api-key": "secret"}
_Q = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}
_PATH = "/metrics/response-attainment"


class _S:
    metrics_api_key = "secret"
    response_attainment_enabled = True


def _app(port: Any, settings: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, settings or _S()))
    return TestClient(app)


def test_the_endpoint_needs_the_key() -> None:
    assert _app(MockMetricsQuery()).get(_PATH, params=_Q).status_code == 401


def test_flag_off_returns_404() -> None:
    class _Off(_S):
        response_attainment_enabled = False

    assert _app(MockMetricsQuery(), _Off()).get(_PATH, headers=_H, params=_Q).status_code == 404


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
    async def fetch_response_attainment(self, period=None, filters=None):  # type: ignore[no-untyped-def]
        metrics = ResponseAttainmentMetrics(
            rows=[], clock="calendar", timezone="Asia/Kuala_Lumpur", basis="b"
        )
        metrics.attach_scopes(
            {"rows": BlockScope(status="unavailable", period=period, supported_granularity=None)}
        )
        return metrics


def test_a_failed_read_reports_an_unavailable_scope() -> None:
    r = _app(_FailedPort()).get(_PATH, headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


def test_the_endpoint_serialises_the_pinned_shape() -> None:
    class _Port(MockMetricsQuery):
        seen: Any = None

        async def fetch_response_attainment(self, period=None, filters=None):  # type: ignore[no-untyped-def]
            self.seen = (period, filters.active if filters is not None else None)
            metrics = ResponseAttainmentMetrics(
                rows=[
                    ResponseAttainmentRow("WhatsApp", 4.0, 12, 10, 2, 2, 0, 0, 9, 0.75),
                    ResponseAttainmentRow("Web", None, 5, 5, 0, None, None, None, None, None),
                ],
                clock="calendar",
                timezone="Asia/Kuala_Lumpur",
                basis="b",
            )
            metrics.attach_scopes(
                {"rows": BlockScope(status="ok", period=period, supported_granularity=None)}
            )
            return metrics

    port = _Port()
    r = _app(port).get(_PATH, headers=_H, params={**_Q, "dealer": "kl"})
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [
        {
            "channel": "WhatsApp",
            "target_minutes": 4.0,
            "cases": 12,
            "responded": 10,
            "unanswered": 2,
            "overdue": 2,
            "in_flight": 0,
            "closed_unanswered": 0,
            "met": 9,
            "attainment": 0.75,
        },
        {
            "channel": "Web",
            "target_minutes": None,
            "cases": 5,
            "responded": 5,
            "unanswered": 0,
            "overdue": None,
            "in_flight": None,
            "closed_unanswered": None,
            "met": None,
            "attainment": None,
        },
    ]
    assert (body["clock"], body["timezone"], body["basis"]) == (
        "calendar",
        "Asia/Kuala_Lumpur",
        "b",
    )
    assert body["scopes"]["rows"]["status"] == "ok"
    assert port.seen == (_PERIOD, {"dealer": "kl"})
