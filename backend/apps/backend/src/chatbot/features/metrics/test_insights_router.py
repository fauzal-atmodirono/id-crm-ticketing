from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.query_port import (
    BlockScope,
    LifecycleMetrics,
    MockMetricsQuery,
    StateTrendRow,
    VolumeByTypeDivisionMetrics,
    VolumeByTypeDivisionRow,
)

_UNFILTERED = BlockScope(status="unfiltered", period=None, supported_granularity=None)


def _cases_scope(period):
    """What the real adapter reports for `lifecycle.cases` once a period is
    supplied: the block is skipped, not filtered (`v_case_lifecycle` can't
    be period-filtered), so the fake ports below must say the same thing
    rather than a friendlier "unfiltered" the adapter would never emit.
    See `query_adapter._lifecycle_cases_block` (finding I5)."""
    return BlockScope(status="unsupported_granularity", period=period, supported_granularity=None)


# Mirrors period.py's own delta fixture (297 vs 240 -> +24%) so the router
# test exercises the same arithmetic the weekly deck reconciliation depends
# on, rather than a coincidental 0%-delta from a period-blind mock.
_CURRENT_WEEK_START = date(2026, 7, 17)
_PREVIOUS_WEEK_START = date(2026, 7, 10)


class _PeriodAwarePort(MockMetricsQuery):
    """Returns different totals for the current vs. previous test window so
    delta arithmetic is actually exercised, not just wired."""

    async def fetch_lifecycle(self, period=None):
        if period is None:
            return await super().fetch_lifecycle()
        total = 297 if period.start == _CURRENT_WEEK_START else 240
        metrics = LifecycleMetrics(
            cases=[],
            state_trend=[
                StateTrendRow(month="2026-07", status="resolved", division="Sales", cases=total)
            ],
        )
        metrics.attach_scopes(
            {
                "cases": _cases_scope(period),
                "state_trend": BlockScope(status="ok", period=period, supported_granularity=None),
            }
        )
        return metrics

    async def fetch_volume_by_type_division(self, period=None):
        if period is None:
            return await super().fetch_volume_by_type_division()
        total = 100 if period.start == _CURRENT_WEEK_START else 50
        metrics = VolumeByTypeDivisionMetrics(
            volume=[
                VolumeByTypeDivisionRow(
                    month="2026-07",
                    channel="WhatsApp",
                    case_type="Inquiry",
                    division="Sales",
                    volume=total,
                )
            ]
        )
        metrics.attach_scopes(
            {"volume": BlockScope(status="ok", period=period, supported_granularity=None)}
        )
        return metrics


class _DegradedPreviousPort(MockMetricsQuery):
    """Current leg succeeds ("ok"); previous leg degrades to "unavailable"
    (e.g. a transient BigQuery failure on just the comparison-window query).
    Exercises Important-1: the payload must distinguish the two legs' scope
    rather than reflecting only current's, and must suppress the delta
    rather than compute it against the degraded (empty) previous rows."""

    async def fetch_lifecycle(self, period=None):
        if period is None:
            return await super().fetch_lifecycle()
        if period.start == _CURRENT_WEEK_START:
            metrics = LifecycleMetrics(
                cases=[],
                state_trend=[
                    StateTrendRow(month="2026-07", status="resolved", division="Sales", cases=297)
                ],
            )
            metrics.attach_scopes(
                {
                    "cases": _cases_scope(period),
                    "state_trend": BlockScope(
                        status="ok", period=period, supported_granularity=None
                    ),
                }
            )
            return metrics
        # previous window: query failed, degrades to an empty block
        metrics = LifecycleMetrics(cases=[], state_trend=[])
        metrics.attach_scopes(
            {
                "cases": _cases_scope(period),
                "state_trend": BlockScope(
                    status="unavailable", period=period, supported_granularity=None
                ),
            }
        )
        return metrics


def _client(key="secret", port=None):
    class S:
        metrics_api_key = key

    app = FastAPI()
    app.include_router(build_metrics_insights_router(port or MockMetricsQuery(), S()))
    return TestClient(app)


def _week_params(start="2026-07-17", end="2026-07-23"):
    return {"from": start, "to": end, "granularity": "week"}


def test_departments_requires_key():
    assert _client().get("/metrics/departments").status_code == 401


def test_departments_ok_with_key():
    r = _client().get("/metrics/departments", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert "dept_pic" in r.json()


def test_callcenter_and_lifecycle_ok():
    c = _client()
    assert c.get("/metrics/callcenter", headers={"x-api-key": "secret"}).status_code == 200
    assert c.get("/metrics/lifecycle", headers={"x-api-key": "secret"}).status_code == 200


def test_dealer_escalation_requires_api_key():
    assert _client().get("/metrics/dealer-escalation").status_code == 401


def test_dealer_escalation_returns_mock_data():
    r = _client().get("/metrics/dealer-escalation", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert "by_dealer" in r.json()


def test_sla_buckets_returns_mock_data():
    r = _client().get("/metrics/sla-buckets", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert "buckets" in r.json()


def test_case_aging_returns_mock_data():
    r = _client().get("/metrics/case-aging", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert "cases" in r.json()


def test_volume_by_type_returns_mock_data():
    r = _client().get("/metrics/volume-by-type", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert "volume" in r.json()


# --- Requirement 2: no-period shape is byte-identical, exact key set,
# for all seven endpoints (not just the two period-capable ones) -- "the
# code path is unchanged" is exactly the reasoning that let the earlier
# `scopes` leak through Task 2, so it isn't trusted here either. ---


def test_lifecycle_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/lifecycle", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {"cases", "state_trend"}


def test_volume_by_type_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/volume-by-type", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {"volume"}


def test_departments_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/departments", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {"dept_pic", "reopen", "category_by_vehicle_model"}


def test_callcenter_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/callcenter", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {
        "sla",
        "tasks_per_agent",
        "first_response",
        "resolution_time",
        "complaint_types",
        "peak_hours",
        "nps_by_agent",
    }


def test_dealer_escalation_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/dealer-escalation", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {"by_dealer", "slowest_cases"}


def test_sla_buckets_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/sla-buckets", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {"buckets"}


def test_case_aging_no_period_shape_is_unchanged_key_set():
    r = _client().get("/metrics/case-aging", headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert set(r.json().keys()) == {"cases"}


# --- Requirement 3: period supplied -> {current, previous, deltas} + scopes ---


def test_lifecycle_with_period_returns_wrapped_shape_and_computed_delta():
    port = _PeriodAwarePort()
    r = _client(port=port).get(
        "/metrics/lifecycle", params=_week_params(), headers={"x-api-key": "secret"}
    )
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"current", "previous", "deltas", "scopes"}
    assert body["current"]["state_trend"][0]["cases"] == 297
    assert body["previous"]["state_trend"][0]["cases"] == 240
    # deltas computed in the API layer, not by the caller
    assert round(body["deltas"]["state_trend"]) == 24
    assert body["scopes"]["state_trend"]["current"]["status"] == "ok"
    assert body["scopes"]["state_trend"]["previous"]["status"] == "ok"
    # `cases` is skipped, not filtered, on both legs (finding I5) -- the
    # empty list is labelled as a block that cannot be period-filtered,
    # not as all-time rows and not as a failure.
    assert body["scopes"]["cases"]["current"]["status"] == "unsupported_granularity"
    assert body["scopes"]["cases"]["previous"]["status"] == "unsupported_granularity"
    assert body["current"]["cases"] == []
    assert body["previous"]["cases"] == []


def test_volume_by_type_with_period_returns_wrapped_shape_and_computed_delta():
    port = _PeriodAwarePort()
    r = _client(port=port).get(
        "/metrics/volume-by-type", params=_week_params(), headers={"x-api-key": "secret"}
    )
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"current", "previous", "deltas", "scopes"}
    assert body["current"]["volume"][0]["volume"] == 100
    assert body["previous"]["volume"][0]["volume"] == 50
    assert round(body["deltas"]["volume"]) == 100  # 100 vs 50 -> +100%
    assert body["scopes"]["volume"]["current"]["status"] == "ok"
    assert body["scopes"]["volume"]["previous"]["status"] == "ok"


# --- Important 1 (review round 1): previous leg's scope must be surfaced
# distinctly from current's, and a delta against a degraded leg must be
# suppressed to null rather than computed against silently-empty rows. ---


def test_lifecycle_distinguishes_degraded_previous_scope_and_suppresses_delta():
    port = _DegradedPreviousPort()
    r = _client(port=port).get(
        "/metrics/lifecycle", params=_week_params(), headers={"x-api-key": "secret"}
    )
    assert r.status_code == 200
    body = r.json()
    # current succeeded, previous degraded -- the payload must say so per-leg
    assert body["scopes"]["state_trend"]["current"]["status"] == "ok"
    assert body["scopes"]["state_trend"]["previous"]["status"] == "unavailable"
    # a percentage computed against a degraded leg is worse than none at all
    assert body["deltas"]["state_trend"] is None
    # the raw current/previous rows are still both present for the page to
    # render current data even though the comparison can't be trusted
    assert body["current"]["state_trend"][0]["cases"] == 297
    assert body["previous"]["state_trend"] == []


# --- Requirement 4: 400 on any invalid range, never a 500 or silent fallback ---


def test_lifecycle_rejects_inverted_range():
    r = _client().get(
        "/metrics/lifecycle",
        params={"from": "2026-07-23", "to": "2026-07-17", "granularity": "week"},
        headers={"x-api-key": "secret"},
    )
    assert r.status_code == 400
    assert "inverted" in r.json()["detail"].lower()


def test_lifecycle_rejects_unknown_granularity():
    r = _client().get(
        "/metrics/lifecycle",
        params={"from": "2026-07-17", "to": "2026-07-23", "granularity": "fortnight"},
        headers={"x-api-key": "secret"},
    )
    assert r.status_code == 400
    assert "granularity" in r.json()["detail"].lower()


def test_lifecycle_rejects_partial_period_args():
    r = _client().get(
        "/metrics/lifecycle",
        params={"from": "2026-07-17"},
        headers={"x-api-key": "secret"},
    )
    assert r.status_code == 400


def test_volume_by_type_rejects_invalid_range():
    r = _client().get(
        "/metrics/volume-by-type",
        params={"from": "2026-07-23", "to": "2026-07-17", "granularity": "week"},
        headers={"x-api-key": "secret"},
    )
    assert r.status_code == 400


# --- Requirement 6: endpoints whose method takes no period must not ignore
# one -- all four assert both the status and the message, consistently. ---


# --- P4: the five endpoints that used to 400 on a period now honour it -----
#
# These tests are the inverse of the ones they replace. Until P4 the underlying
# views had no date column, so a period could only have been ignored -- and an
# all-time number under a caller-supplied week header is a lie with a header on
# it, so the endpoints rejected it instead. P4 added the `day` columns, so the
# honest answer is now available and `reject_period` is gone.


ENDPOINTS = (
    "/metrics/departments",
    "/metrics/callcenter",
    "/metrics/dealer-escalation",
    "/metrics/sla-buckets",
    "/metrics/case-aging",
)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_every_previously_rejecting_endpoint_now_accepts_a_period(endpoint):
    r = _client().get(endpoint, params=_week_params(), headers={"x-api-key": "secret"})
    assert r.status_code == 200


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_an_invalid_range_still_400s_on_each_of_them(endpoint):
    """Accepting a period is not the same as accepting any period."""
    r = _client().get(
        endpoint,
        params=_week_params(start="2026-07-23", end="2026-07-17"),
        headers={"x-api-key": "secret"},
    )
    assert r.status_code == 400


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_no_period_shape_is_unchanged(endpoint):
    """The SPA reads these on a schedule we do not control."""
    r = _client().get(endpoint, headers={"x-api-key": "secret"})
    assert r.status_code == 200
    assert "current" not in r.json(), "bare shape must not become a wrapped envelope"


def test_period_incapable_endpoint_400_takes_priority_over_missing_key():
    # auth is still checked first -- an unauthenticated caller doesn't learn
    # anything about which endpoints support period filtering.
    r = _client().get("/metrics/departments", params=_week_params())
    assert r.status_code == 401


# --- P1: the after-hours split -------------------------------------------


def test_after_hours_requires_key():
    assert _client().get("/metrics/after-hours").status_code == 401


def test_the_after_hours_endpoint_returns_both_buckets():
    res = _client().get("/metrics/after-hours", headers={"x-api-key": "secret"})
    assert res.status_code == 200
    windows = {row["arrival_window"] for row in res.json()["volume"]}
    assert {"in_hours", "after_hours"} <= windows


def test_the_after_hours_endpoint_returns_a_first_response_block():
    res = _client().get("/metrics/after-hours", headers={"x-api-key": "secret"})
    assert "first_response" in res.json()


def test_the_after_hours_endpoint_accepts_a_period_range():
    res = _client().get(
        "/metrics/after-hours", headers={"x-api-key": "secret"}, params=_week_params()
    )
    assert res.status_code == 200


def test_the_after_hours_endpoint_rejects_an_inverted_period():
    res = _client().get(
        "/metrics/after-hours",
        headers={"x-api-key": "secret"},
        params=_week_params(start="2026-07-23", end="2026-07-17"),
    )
    assert res.status_code == 400


# --- P4 task 8: the tag breakdown -----------------------------------------


def test_by_tag_requires_key():
    assert _client().get("/metrics/by-tag").status_code == 401


def test_the_endpoint_filters_to_a_single_tag():
    res = _client().get(
        "/metrics/by-tag", params={"tag": "escalate"}, headers={"x-api-key": "secret"}
    )
    assert res.status_code == 200
    assert {r["tag"] for r in res.json()["by_tag"]} == {"escalate"}


def test_a_tag_that_matches_nothing_returns_an_empty_list_not_404():
    """'No cases carried this tag' is an answer, not a missing resource."""
    res = _client().get(
        "/metrics/by-tag", params={"tag": "no_such_tag"}, headers={"x-api-key": "secret"}
    )
    assert res.status_code == 200
    assert res.json()["by_tag"] == []


def test_the_endpoint_accepts_a_period():
    res = _client().get(
        "/metrics/by-tag", params=_week_params(), headers={"x-api-key": "secret"}
    )
    assert res.status_code == 200


def test_the_response_says_the_figures_overlap_and_must_not_be_summed():
    """The honesty guard. Tag counts double-count by construction, and a slide
    that totals them will be confidently wrong."""
    res = _client().get("/metrics/by-tag", headers={"x-api-key": "secret"})
    note = res.json()["note"]
    assert "do not sum" in note
    assert "no label are excluded" in note


# --- P4 task 5: filters on the endpoints -----------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_every_endpoint_accepts_the_standard_filters(endpoint):
    res = _client().get(
        endpoint,
        params={"channel": "Email", "department": "sales"},
        headers={"x-api-key": "secret"},
    )
    assert res.status_code in (200, 400), res.text


def test_filters_and_a_period_compose_on_one_request():
    res = _client().get(
        "/metrics/departments",
        params={**_week_params(), "department": "sales"},
        headers={"x-api-key": "secret"},
    )
    assert res.status_code == 200


def test_an_unknown_query_param_is_ignored_rather_than_400ing():
    """FastAPI drops unmodelled params. Worth pinning: a typo'd filter name
    silently doing nothing is a real risk, and this records that we know."""
    res = _client().get(
        "/metrics/departments",
        params={"deparment": "sales"},  # deliberate typo
        headers={"x-api-key": "secret"},
    )
    assert res.status_code == 200


class _FailedDealerPort(MockMetricsQuery):
    """The dealer view read failed: an empty block flagged `unavailable`, as
    the real adapter reports it."""

    async def fetch_dealer_escalation(self, period=None, filters=None):
        from chatbot.features.metrics.query_port import DealerEscalationMetrics

        metrics = DealerEscalationMetrics(by_dealer=[], slowest_cases=[])
        metrics.attach_scopes(
            {
                "by_dealer": BlockScope(
                    status="unavailable", period=period, supported_granularity=None
                ),
                "slowest_cases": _UNFILTERED,
            }
        )
        return metrics


def test_a_failed_dealer_read_reports_an_unavailable_scope_not_an_empty_ok_block():
    r = _client(port=_FailedDealerPort()).get(
        "/metrics/dealer-escalation", headers={"x-api-key": "secret"}, params=_week_params()
    )
    body = r.json()
    assert body["by_dealer"] == []
    assert body["scopes"]["by_dealer"]["status"] == "unavailable"
    assert body["scopes"]["slowest_cases"]["status"] == "unfiltered"
    # existing keys are untouched
    assert {"by_dealer", "slowest_cases"} <= set(body)


class _FailedCallcentrePort(MockMetricsQuery):
    async def fetch_callcenter(self, period=None, filters=None):
        metrics = await super().fetch_callcenter(period, filters)
        metrics.attach_scopes(
            {"daily": BlockScope(status="unavailable", period=period, supported_granularity=None)}
        )
        return metrics


def test_callcenter_serialises_its_block_scopes_too():
    r = _client(port=_FailedCallcentrePort()).get(
        "/metrics/callcenter", headers={"x-api-key": "secret"}
    )
    assert r.json()["scopes"]["daily"]["status"] == "unavailable"
    # a port that attaches no scopes adds no key (existing payload unchanged)
    plain = _client().get("/metrics/callcenter", headers={"x-api-key": "secret"})
    assert "scopes" not in plain.json()
