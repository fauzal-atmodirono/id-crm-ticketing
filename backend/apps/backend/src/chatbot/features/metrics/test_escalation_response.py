"""Dealer and department response ranking (Task 28, RFP 4.59, C1-9/10).

BigQuery is never reached: a recording fake client returns canned rows. The
"within 2 working hours" rule is decided at mapping time, in Python, against
the inbox's own working hours (business_hours.working_minutes_between), so the
first test group pins that rule and the rest pin the view, the adapter and the
endpoint.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import CONVERSATIONS_SCHEMA, view_ddls
from chatbot.features.metrics.filter_query import MetricFilters
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.mapping import (
    apply_working_hours,
    map_chatwoot_conversation_to_row,
)
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    BlockScope,
    DealerSlowCaseRow,
    EscalationResponseMetrics,
    EscalationResponseRow,
    MockMetricsQuery,
)
from chatbot.platform.config import Settings

_PERIOD = PeriodRange(date(2026, 12, 1), date(2026, 12, 31), "month")
_VIEW = "v_escalation_response"

# Mon-Fri 09:00-18:00 UTC (day_of_week Sunday=0).
_INBOX = {
    "working_hours_enabled": True,
    "timezone": "UTC",
    "working_hours": [
        {
            "day_of_week": d,
            "open_hour": 9,
            "open_minutes": 0,
            "close_hour": 18,
            "close_minutes": 0,
            "open_all_day": False,
            "closed_all_day": False,
        }
        for d in (1, 2, 3, 4, 5)
    ]
    + [{"day_of_week": d, "closed_all_day": True} for d in (0, 6)],
}


def _conv(labels=None, **custom: Any) -> dict[str, Any]:
    return {
        "id": 7,
        "status": "open",
        "created_at": 1_780_000_000,
        "labels": labels or [],
        "meta": {"channel": "Channel::Api"},
        "custom_attributes": custom,
    }


def _targets(row) -> dict[str, dict[str, Any]]:
    return {f"{t['target_type']}:{t['target']}": t for t in row.escalation_targets}


def _iso(*args: int) -> str:
    return datetime(*args, tzinfo=UTC).isoformat()


# --- the 2 working hour rule ---------------------------------------------------

# Tuesday 8 Dec 12:00 UTC: the sync time the windows are measured against.
_NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _mapped(inbox, labels=None, *, tracking=True, now=_NOW, **custom):
    row = map_chatwoot_conversation_to_row(_conv(labels, **custom))
    assert row is not None
    return apply_working_hours(row, inbox, reply_tracking=tracking, now=now)


def test_reply_within_2_working_hours_counts_as_on_time():
    # Friday 16:30 notified: 90 working minutes left that day (close 18:00), the
    # weekend adds nothing, Monday opens 09:00.
    notified = _iso(2026, 12, 4, 16, 30)
    on_time = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
        escalation_replied_targets={"dealer:kl": _iso(2026, 12, 7, 9, 30)},  # 90 + 30 = 120
    )
    t = _targets(on_time)["dealer:kl"]
    assert t["reply_working_minutes"] == 120
    assert t["replied_on_time"] is True

    late = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
        escalation_replied_targets={"dealer:kl": _iso(2026, 12, 7, 9, 31)},
    )
    t = _targets(late)["dealer:kl"]
    assert t["reply_working_minutes"] == 121
    assert t["replied_on_time"] is False


def test_a_department_reply_does_not_credit_the_dealer():
    notified = _iso(2026, 12, 7, 10, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified, "dept:fakedept": notified},
        escalation_replied_at=_iso(2026, 12, 7, 10, 20),  # the case-level first reply
        escalation_replied_targets={"dept:fakedept": _iso(2026, 12, 7, 10, 20)},
    )
    got = _targets(row)
    assert got["department:fakedept"]["replied_on_time"] is True
    # The dealer never answered and its window closed (Mon 10:00 -> Tue 12:00).
    assert got["dealer:kl"]["replied_on_time"] is False
    assert got["dealer:kl"]["reply_working_minutes"] is None


def test_a_target_added_after_the_first_reply_is_measured_on_its_own_reply():
    first = _iso(2026, 12, 7, 10, 0)
    second = _iso(2026, 12, 7, 15, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=first,
        escalation_notified_targets={"dealer:kl": first, "dept:fakedept": second},
        escalation_replied_at=_iso(2026, 12, 7, 10, 30),
        escalation_replied_targets={
            "dealer:kl": _iso(2026, 12, 7, 10, 30),
            "dept:fakedept": _iso(2026, 12, 7, 16, 0),
        },
    )
    got = _targets(row)
    assert got["dealer:kl"]["replied_on_time"] is True
    assert got["department:fakedept"]["replied_on_time"] is True
    assert got["department:fakedept"]["reply_working_minutes"] == 60


def test_an_open_window_is_not_a_miss():
    notified = _iso(2026, 12, 8, 11, 0)  # an hour before the sync
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dept:fakedept": notified},
    )
    t = _targets(row)["department:fakedept"]
    assert t["replied_on_time"] is None
    assert t["reply_working_minutes"] is None


def test_a_closed_window_with_no_reply_is_a_miss_and_nothing_is_invented():
    notified = _iso(2026, 12, 7, 10, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dept:fakedept": notified},
    )
    t = _targets(row)["department:fakedept"]
    assert t["replied_on_time"] is False
    assert t["reply_working_minutes"] is None
    assert row.escalation_replied_at is None


def test_reply_tracking_off_gives_a_null_rate():
    # Without ESCALATION_REPLY_LINKING_ENABLED nothing is ever stamped, so an
    # unanswered-looking target says nothing about the dealer.
    notified = _iso(2026, 12, 7, 10, 0)
    row = _mapped(
        _INBOX,
        tracking=False,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
    )
    assert _targets(row)["dealer:kl"]["replied_on_time"] is None


def test_label_fallback_targets_are_not_measured():
    row = _mapped(
        _INBOX,
        labels=["escalate", "dealer_kl", "dept_fakedept", "category_sales"],
        escalation_notified_at=_iso(2026, 12, 7, 10, 0),
    )
    got = _targets(row)
    assert set(got) == {"dealer:kl", "department:fakedept"}
    assert all(t["replied_on_time"] is None for t in got.values())


def test_legacy_stamp_attributed_only_with_a_single_prior_target():
    first = _iso(2026, 12, 7, 10, 0)
    later = _iso(2026, 12, 7, 15, 0)
    stamp = _iso(2026, 12, 7, 10, 30)
    # One target notified before the stamp: it answered.
    one = _mapped(
        _INBOX,
        escalation_notified_at=first,
        escalation_notified_targets={"dealer:kl": first, "dept:fakedept": later},
        escalation_replied_at=stamp,
    )
    got = _targets(one)
    assert got["dealer:kl"]["replied_on_time"] is True
    assert got["department:fakedept"]["replied_on_time"] is None
    # Two targets notified before the stamp: nobody can be credited.
    two = _mapped(
        _INBOX,
        escalation_notified_at=first,
        escalation_notified_targets={"dealer:kl": first, "dept:fakedept": first},
        escalation_replied_at=stamp,
    )
    assert all(t["replied_on_time"] is None for t in _targets(two).values())


def test_a_staff_reply_on_a_new_single_target_case_does_not_credit_the_dealer():
    # The agent could not attribute the first linked reply (staff reply-all), so
    # it wrote an empty record: the attribute's presence marks the case post-fix
    # and the single-target legacy rule must NOT run.
    notified = _iso(2026, 12, 7, 10, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
        escalation_replied_at=_iso(2026, 12, 7, 10, 20),
        escalation_replied_targets={},
    )
    t = _targets(row)["dealer:kl"]
    assert t["replied_on_time"] is False  # nobody credited, window closed
    assert t["reply_working_minutes"] is None


def test_a_post_fix_case_with_an_empty_record_measures_by_window():
    first = _iso(2026, 12, 7, 10, 0)
    recent = _iso(2026, 12, 8, 11, 0)  # an hour before the sync
    row = _mapped(
        _INBOX,
        escalation_notified_at=first,
        escalation_notified_targets={"dealer:kl": first, "dept:fakedept": recent},
        escalation_replied_at=_iso(2026, 12, 7, 10, 20),
        escalation_replied_targets={},
    )
    got = _targets(row)
    assert got["dealer:kl"]["replied_on_time"] is False  # window closed
    assert got["department:fakedept"]["replied_on_time"] is None  # window open


def test_a_legacy_case_without_the_attribute_keeps_the_single_target_rule():
    notified = _iso(2026, 12, 7, 10, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
        escalation_replied_at=_iso(2026, 12, 7, 10, 20),
    )
    assert row.escalation_replied_targets is None
    assert _targets(row)["dealer:kl"]["replied_on_time"] is True


def test_a_case_seeded_after_its_first_reply_credits_the_seeded_target():
    # Review N3: the AI escalated to the department (no record), the PIC
    # answered (case stamp), then a dialog round seeded the department at the
    # original time and added the dealer. The agent writes no marker when the
    # case had no record, so the legacy rule credits the department; an empty
    # marker would have turned its real answer into a miss.
    original = _iso(2026, 12, 7, 10, 0)
    common = {
        "escalation_notified_at": original,
        "escalation_notified_targets": {
            "dept:fakedept": original,
            "dealer:kl": _iso(2026, 12, 7, 15, 0),
        },
        "escalation_replied_at": _iso(2026, 12, 7, 10, 30),
    }
    got = _targets(_mapped(_INBOX, **common))
    assert got["department:fakedept"]["replied_on_time"] is True
    assert got["department:fakedept"]["reply_working_minutes"] == 30
    assert got["dealer:kl"]["replied_on_time"] is None  # notified after the stamp

    marked = _targets(_mapped(_INBOX, **common, escalation_replied_targets={}))
    assert marked["department:fakedept"]["replied_on_time"] is False  # what `{}` did


def test_an_inbox_with_no_hours_falls_back_to_calendar_minutes():
    notified = _iso(2026, 12, 7, 1, 0)
    row = _mapped(
        None,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
        escalation_replied_targets={"dealer:kl": _iso(2026, 12, 7, 2, 59)},
    )
    assert _targets(row)["dealer:kl"]["reply_working_minutes"] == 119


def test_a_reply_stamped_before_the_target_was_notified_is_ignored_for_it():
    notified = _iso(2026, 12, 7, 15, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"dealer:kl": notified},
        escalation_replied_targets={"dealer:kl": _iso(2026, 12, 7, 10, 0)},
    )
    assert _targets(row)["dealer:kl"]["replied_on_time"] is None


def test_a_case_never_escalated_has_no_targets():
    row = _mapped(_INBOX, labels=["dealer_kl"])
    assert row.escalation_targets == []
    assert row.escalation_notified_at is None


def test_target_keys_are_normalised_and_an_empty_record_reads_as_none():
    notified = _iso(2026, 12, 7, 10, 0)
    row = _mapped(
        _INBOX,
        escalation_notified_at=notified,
        escalation_notified_targets={"Dealer:KL": notified, "bogus": notified},
    )
    assert set(_targets(row)) == {"dealer:kl"}
    empty = _mapped(_INBOX, escalation_notified_at=notified, escalation_notified_targets={})
    assert empty.escalation_targets == []  # no labels either: nothing invented


def test_malformed_attributes_are_dropped_not_raised():
    row = _mapped(
        _INBOX,
        escalation_notified_at="not a date",
        escalation_notified_targets="garbage",
        escalation_replied_at=12,
        escalation_replied_targets="garbage",
    )
    assert row.escalation_targets == []
    assert row.escalation_notified_at is None
    assert row.escalation_replied_at is None


def test_the_new_columns_are_additive_and_nullable():
    by_name = {f.name: f for f in CONVERSATIONS_SCHEMA}
    for name in (
        "escalation_notified_at",
        "escalation_replied_at",
        "escalation_notified_targets",
        "escalation_replied_targets",
    ):
        assert by_name[name].mode == "NULLABLE"
    assert by_name["escalation_targets"].mode == "REPEATED"
    assert by_name["escalation_targets"].field_type == "RECORD"
    assert {f.name for f in by_name["escalation_targets"].fields} == {
        "target_type",
        "target",
        "notified_at",
        "replied_at",
        "reply_working_minutes",
        "replied_on_time",
    }


# --- the view -------------------------------------------------------------------


def test_view_is_day_grain_and_carries_channel_and_dealer():
    sql = view_ddls("p", "d")[_VIEW]
    assert " AS day" in sql
    assert "UNNEST(c.escalation_targets)" in sql
    for col in (
        "case_type",
        "channel",
        "dealer",
        "target_type",
        "target",
        "notified",
        "reply_measured",
        "replied_on_time",
        "resolved",
        "resolution_hours_sum",
        "resolution_timed",
    ):
        assert col in sql
    assert "GROUP BY day," in sql


def test_a_dealer_target_row_is_scoped_by_its_own_slug():
    # Otherwise a case labelled dealer_kl that also notified dealer penang would
    # show penang's performance to a kl-scoped caller.
    sql = view_ddls("p", "d")[_VIEW]
    assert "IF(t.target_type = 'dealer', t.target, c.dealer) AS dealer" in sql


# --- the adapter ----------------------------------------------------------------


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


def _vrow(
    target_type,
    target,
    notified,
    on_time,
    resolved=0,
    hours=0.0,
    timed=0,
    case_type="Complaint",
    month="2026-12",
    measured=None,
):
    return {
        "month": month,
        "case_type": case_type,
        "target_type": target_type,
        "target": target,
        "notified": notified,
        "reply_measured": notified if measured is None else measured,
        "replied_on_time": on_time,
        "resolved": resolved,
        "resolution_hours_sum": hours,
        "resolution_timed": timed,
    }


def _adapter(client):
    return BigQueryMetricsQuery(
        Settings(bigquery_project_id="proj", bigquery_dataset="ds"), client=client
    )


async def test_ranking_orders_by_rate_then_volume():
    client = _Client(
        [
            _vrow("dealer", "low", 10, 5),
            _vrow("dealer", "small_hi", 5, 5),  # 1.0 over 5 cases
            _vrow("dealer", "big_hi", 20, 20),  # 1.0 over 20 cases -> first
            _vrow("dealer", "never", 3, 0),  # 0.0 is a rate, not null
            _vrow("department", "aftersales", 8, 4),
            _vrow("department", "sales", 8, 6),
        ]
    )
    metrics = await _adapter(client).fetch_escalation_response(_PERIOD)
    dealers = [(r.target, r.rank) for r in metrics.rows if r.target_type == "dealer"]
    assert dealers == [("big_hi", 1), ("small_hi", 2), ("low", 3), ("never", 4)]
    depts = [(r.target, r.rank) for r in metrics.rows if r.target_type == "department"]
    assert depts == [("sales", 1), ("aftersales", 2)]  # rank restarts per target_type
    assert metrics.scopes["rows"].status == "ok"
    assert _VIEW in client.queries[0]


async def test_on_time_rate_uses_reply_measured():
    # 10 notified, only 4 have a decided outcome: 3 of those 4 were on time.
    client = _Client(
        [
            _vrow("dealer", "kl", 10, 3, measured=4),
            _vrow("dealer", "pj", 4, 2, measured=4),  # 0.5 over 4
        ]
    )
    rows = {r.target: r for r in (await _adapter(client).fetch_escalation_response(_PERIOD)).rows}
    assert rows["kl"].on_time_rate == 0.75
    assert (rows["kl"].notified, rows["kl"].reply_measured) == (10, 4)
    assert rows["kl"].rank == 1 and rows["pj"].rank == 2  # ranked on the measured rate


async def test_a_1_of_1_row_ranks_below_a_38_of_40_row_and_is_flagged_low_sample():
    client = _Client(
        [
            _vrow("dealer", "lucky", 1, 1),  # 100% of 1: below the minimum sample
            _vrow("dealer", "steady", 40, 38),  # 95% of 40
            _vrow("dealer", "idle", 3, 0, measured=0),  # nothing measured: null, last
        ]
    )
    metrics = await _adapter(client).fetch_escalation_response(_PERIOD)
    got = [(r.target, r.rank, r.low_sample) for r in metrics.rows]
    assert got == [("steady", 1, False), ("lucky", 2, True), ("idle", 3, True)]


async def test_the_minimum_sample_is_configurable():
    client = _Client([_vrow("dealer", "lucky", 1, 1), _vrow("dealer", "steady", 40, 38)])
    adapter = BigQueryMetricsQuery(
        Settings(
            bigquery_project_id="proj", bigquery_dataset="ds", escalation_ranking_min_measured=1
        ),
        client=client,
    )
    rows = (await adapter.fetch_escalation_response(_PERIOD)).rows
    assert [(r.target, r.low_sample) for r in rows] == [("lucky", False), ("steady", False)]


def test_the_mock_port_is_internally_consistent():

    (row,) = asyncio.run(MockMetricsQuery().fetch_escalation_response()).rows
    assert row.on_time_rate == row.replied_on_time / row.reply_measured


async def test_nothing_measured_gives_a_null_rate_not_zero():
    client = _Client([_vrow("dealer", "kl", 5, 0, measured=0), _vrow("dealer", "pj", 2, 1)])
    rows = {r.target: r for r in (await _adapter(client).fetch_escalation_response(_PERIOD)).rows}
    assert rows["kl"].on_time_rate is None
    assert rows["kl"].reply_measured == 0
    assert rows["kl"].rank == 2  # null rates go last, whatever the volume


async def test_rows_sum_across_buckets_and_resolution_is_derived():
    client = _Client(
        [
            _vrow("dealer", "kl", 4, 2, resolved=2, hours=30.0, timed=2, month="2026-11"),
            _vrow("dealer", "kl", 6, 3, resolved=3, hours=90.0, timed=3, month="2026-12"),
        ]
    )
    (row,) = (await _adapter(client).fetch_escalation_response(_PERIOD)).rows
    assert (row.notified, row.replied_on_time, row.resolved) == (10, 5, 5)
    assert row.reply_measured == 10
    assert row.on_time_rate == 0.5
    assert row.resolution_rate == 0.5
    assert row.avg_resolution_hours == 24.0  # 120 hours over 5 timed cases


async def test_complaint_filter():
    client = _Client(
        [
            _vrow("dealer", "kl", 4, 4, case_type="Complaint"),
            _vrow("dealer", "kl", 9, 0, case_type="Inquiry"),
            _vrow("dealer", "kl", 7, 0, case_type="Compliment & Feedback"),
        ]
    )
    adapter = _adapter(client)
    (complaint,) = (await adapter.fetch_escalation_response(_PERIOD, case_type="complaint")).rows
    assert (complaint.notified, complaint.on_time_rate) == (4, 1.0)
    (inquiry,) = (await adapter.fetch_escalation_response(_PERIOD, case_type="Enquiry")).rows
    assert (inquiry.notified, inquiry.on_time_rate) == (9, 0.0)


async def test_a_rate_is_null_when_nothing_was_notified():
    client = _Client([_vrow("dealer", "ghost", 0, 0), _vrow("dealer", "kl", 2, 1)])
    rows = {r.target: r for r in (await _adapter(client).fetch_escalation_response(_PERIOD)).rows}
    ghost = rows["ghost"]
    assert ghost.on_time_rate is None
    assert ghost.resolution_rate is None
    assert ghost.avg_resolution_hours is None
    assert rows["kl"].rank == 1 and ghost.rank == 2  # null rates go last
    assert rows["kl"].avg_resolution_hours is None  # nothing resolved: null, never 0


async def test_channel_and_dealer_filters_apply_and_are_bound():
    client = _Client()
    await _adapter(client).fetch_escalation_response(
        _PERIOD, MetricFilters(channel="WhatsApp", dealer="kl")
    )
    sql = client.queries[0]
    assert "channel = @filter_channel" in sql and "dealer = @filter_dealer" in sql
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert params["filter_channel"] == "WhatsApp" and params["filter_dealer"] == "kl"
    assert "WhatsApp" not in sql


async def test_a_failed_bigquery_read_is_unavailable_not_an_empty_ok():
    metrics = await _adapter(_Client(fail=True)).fetch_escalation_response(_PERIOD)
    assert metrics.rows == []
    assert metrics.scopes["rows"].status == "unavailable"


async def test_all_time_read_rolls_the_day_grain_view_up():
    client = _Client()
    metrics = await _adapter(client).fetch_escalation_response(None)
    assert metrics.scopes["rows"].status == "unfiltered"
    assert "SUM(notified)" in client.queries[0]


# --- the endpoint ---------------------------------------------------------------

_H = {"x-api-key": "secret"}
_Q = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}


def _app(port):
    class S:
        metrics_api_key = "secret"

    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, S()))
    return TestClient(app)


def test_an_unsupported_filter_is_a_400():
    r = _app(_adapter(_Client())).get(
        "/metrics/escalation-response", headers=_H, params={**_Q, "agent_id": "7"}
    )
    assert r.status_code == 400
    assert "agent_id" in r.json()["detail"]


class _FailedPort(MockMetricsQuery):
    async def fetch_escalation_response(self, period=None, filters=None, case_type=None):
        metrics = EscalationResponseMetrics(rows=[])
        metrics.attach_scopes(
            {"rows": BlockScope(status="unavailable", period=period, supported_granularity=None)}
        )
        return metrics


def test_a_failed_read_reports_an_unavailable_scope():
    r = _app(_FailedPort()).get("/metrics/escalation-response", headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


def test_endpoint_needs_the_key_and_serialises_the_pinned_shape():
    class _Port(MockMetricsQuery):
        seen: Any = None

        async def fetch_escalation_response(self, period=None, filters=None, case_type=None):
            self.seen = case_type
            metrics = EscalationResponseMetrics(
                rows=[EscalationResponseRow("dealer", "kl", 4, 3, 0.75, 2, 0.5, 12.5, 1, 4, True)]
            )
            metrics.attach_scopes(
                {"rows": BlockScope(status="ok", period=period, supported_granularity=None)}
            )
            return metrics

    port = _Port()
    client = _app(port)
    assert client.get("/metrics/escalation-response", params=_Q).status_code == 401
    r = client.get(
        "/metrics/escalation-response", headers=_H, params={**_Q, "case_type": "Complaint"}
    )
    assert r.status_code == 200
    assert r.json()["rows"] == [
        {
            "target_type": "dealer",
            "target": "kl",
            "notified": 4,
            "replied_on_time": 3,
            "on_time_rate": 0.75,
            "resolved": 2,
            "resolution_rate": 0.5,
            "avg_resolution_hours": 12.5,
            "rank": 1,
            "reply_measured": 4,
            "low_sample": True,
        }
    ]
    assert r.json()["scopes"]["rows"]["status"] == "ok"
    assert port.seen == "Complaint"


# --- dealer views gain case_type and delay_reason ------------------------------


def test_slowest_cases_view_selects_case_type_and_delay_reason():
    sql = view_ddls("p", "d")["v_dealer_escalation_slowest_cases"]
    assert "case_type" in sql and "delay_reason" in sql


async def test_slowest_cases_carry_case_type_and_delay_reason():
    client = _Client(
        [
            {
                "conversation_id": "9",
                "dealer": "kl",
                "turnaround_days": 3.0,
                "case_type": "Complaint",
                "delay_reason": "Waiting for parts",
            }
        ]
    )
    metrics = await _adapter(client).fetch_dealer_escalation(None)
    (case,) = metrics.slowest_cases
    assert (case.case_type, case.delay_reason) == ("Complaint", "Waiting for parts")
    assert DealerSlowCaseRow("1", "kl", 1.0).delay_reason is None  # old shape still builds
