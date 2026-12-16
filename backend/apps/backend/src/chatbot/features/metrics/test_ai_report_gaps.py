"""Task 33 (RFP 4.56-4, 4.56-5): AI escalation reasons and draft acceptance.

The agent service stamps `ai_handoff_reason`/`ai_handoff_at` (the AI's own
handoff) and `ai_draft_outcome`/`ai_draft_similarity` (suggest-mode draft
acceptance) as conversation custom attributes. This file follows them from the
Chatwoot conversation to the `conversations` row, into the two flag-gated views
(`v_ai_handoff_reasons`, `v_ai_draft_accuracy`) and out of the two endpoints
(`/metrics/ai-escalation-reasons`, `/metrics/ai-draft-accuracy`).

BigQuery is never reached: a recording fake client returns canned rows.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.bigquery_schema import (
    AI_HANDOFF_REASON_LABELS,
    CONVERSATIONS_SCHEMA,
    view_ddls,
    view_ddls_for_settings,
)
from chatbot.features.metrics.filter_query import MetricFilters, UnsupportedFilter
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.mapping import ConversationRow, map_chatwoot_conversation_to_row
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    AiDraftAccuracyMetrics,
    AiEscalationReasonsMetrics,
    BlockScope,
    EmptyMetricsQuery,
    MockMetricsQuery,
)
from chatbot.features.metrics.sync import run_sync
from chatbot.platform.config import Settings

_PERIOD = PeriodRange(date(2026, 12, 1), date(2026, 12, 31), "month")


def _conv(**custom: Any) -> dict[str, Any]:
    return {
        "id": 501,
        "status": "open",
        "created_at": 1_765_000_000,
        "labels": [],
        "meta": {"channel": "Channel::Whatsapp"},
        "custom_attributes": custom,
    }


# --- the conversations row ------------------------------------------------------


def test_handoff_reason_reaches_the_conversations_table() -> None:
    loaded: list[ConversationRow] = []
    run_sync(
        Settings(_env_file=None),
        fetch=lambda _s: [
            _conv(ai_handoff_reason="help_request", ai_handoff_at="2026-12-03T02:00:00Z")
        ],
        fetch_inbox=lambda _s, _i: None,
        load=lambda _s, rows: loaded.extend(rows),
        fetch_csat=lambda _s: {},
    )
    (row,) = loaded
    assert row.ai_handoff_reason == "help_request"
    assert row.ai_handoff_at == "2026-12-03T02:00:00+00:00"
    columns = {f.name: f for f in CONVERSATIONS_SCHEMA}
    assert columns["ai_handoff_reason"].mode == "NULLABLE"
    assert columns["ai_handoff_at"].field_type == "TIMESTAMP"


def test_a_case_without_a_stamp_has_no_reason_and_no_outcome() -> None:
    row = map_chatwoot_conversation_to_row(_conv())
    assert row is not None
    assert row.ai_handoff_reason is None and row.ai_handoff_at is None
    assert row.ai_draft_outcome is None and row.ai_draft_similarity is None


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("Negative_Sentiment", "negative_sentiment"),
        ("  Operator: VIP customer ", "operator_vip_customer"),
        ("", None),
        (42, "42"),
    ],
)
def test_a_reason_is_normalised_to_a_short_code(raw: Any, code: str | None) -> None:
    row = map_chatwoot_conversation_to_row(_conv(ai_handoff_reason=raw))
    assert row is not None and row.ai_handoff_reason == code


@pytest.mark.parametrize(
    ("outcome", "similarity", "want"),
    [
        ("as_is", 1.0, ("as_is", 1.0)),
        ("EDITED", "0.71", ("edited", 0.71)),
        ("discarded", None, ("discarded", None)),
        ("maybe", 0.5, (None, 0.5)),
        ("edited", "high", ("edited", None)),
        ("edited", 7, ("edited", None)),
    ],
)
def test_the_draft_outcome_and_similarity_are_validated(
    outcome: Any, similarity: Any, want: tuple
) -> None:
    row = map_chatwoot_conversation_to_row(
        _conv(ai_draft_outcome=outcome, ai_draft_similarity=similarity)
    )
    assert row is not None
    assert (row.ai_draft_outcome, row.ai_draft_similarity) == want


def test_every_new_column_is_nullable() -> None:
    columns = {f.name: f for f in CONVERSATIONS_SCHEMA}
    for name, kind in (
        ("ai_handoff_reason", "STRING"),
        ("ai_handoff_at", "TIMESTAMP"),
        ("ai_draft_outcome", "STRING"),
        ("ai_draft_similarity", "FLOAT64"),
    ):
        assert columns[name].field_type == kind and columns[name].mode == "NULLABLE"
    assert {"ai_draft_outcome", "ai_draft_similarity"} <= {f.name for f in fields(ConversationRow)}


# --- the views ------------------------------------------------------------------------


def test_flag_off_creates_neither_view() -> None:
    ddls = view_ddls("p", "d")
    assert "v_ai_handoff_reasons" not in ddls
    assert "v_ai_draft_accuracy" not in ddls


# Every code agent/app/services/ai_handoff_reason.py can stamp (that service
# cannot be imported from here; this list is its contract).
_AGENT_REASON_CODES = {
    "help_request",
    "negative_sentiment",
    "keyword",
    "unknown_retry_limit",
    "sales_lead",
    "needs_specialist",
    "uncertain",
    "model_no_action",
    "unrecognised_action",
    "ai_unavailable",
    "ai_empty_reply",
    "other",
}


def test_every_code_the_agent_stamps_has_a_label() -> None:
    assert set(AI_HANDOFF_REASON_LABELS) == _AGENT_REASON_CODES


def test_the_handoff_view_counts_ai_handoffs_by_reason_only() -> None:
    sql = view_ddls("p", "d", ai_handoff_reason_report_enabled=True)["v_ai_handoff_reasons"]
    assert "WHERE ai_handoff_reason IS NOT NULL" in sql
    # The fork's existing block reads these three columns.
    for column in ("handoff_reason,", " cases,", "handoff_reason_basis"):
        assert column in sql
    assert "'help_request' THEN 'Customer asked for a human'" in sql
    assert "subcategory" not in sql


def test_the_accuracy_view_reads_outcomes_and_reopens() -> None:
    sql = view_ddls("p", "d", ai_draft_accuracy_report_enabled=True)["v_ai_draft_accuracy"]
    assert "ai_draft_outcome IN ('as_is', 'edited', 'discarded')" in sql
    assert "COALESCE(reopen_count, 0) = 0" in sql
    assert "COALESCE(agent_id, 'Unassigned') AS agent_id" in sql


def test_the_settings_reach_the_views() -> None:
    ddls = view_ddls_for_settings(
        Settings(
            _env_file=None,
            ai_handoff_reason_report_enabled=True,
            ai_draft_accuracy_report_enabled=True,
        )
    )
    assert {"v_ai_handoff_reasons", "v_ai_draft_accuracy"} <= set(ddls)


# --- the adapter -------------------------------------------------------------------------


class _Job:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        return self._rows


class _Client:
    def __init__(self, by_view: dict[str, list[dict]] | None = None, fail: bool = False) -> None:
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
        Settings(_env_file=None, bigquery_project_id="proj", bigquery_dataset="ds", **settings),
        client=client,
    )


async def test_reasons_are_summed_over_the_window_with_their_share() -> None:
    client = _Client(
        {
            "v_ai_handoff_reasons": [
                {
                    "handoff_reason_code": "help_request",
                    "handoff_reason": "Customer asked for a human",
                    "cases": 6,
                },
                {
                    "handoff_reason_code": "keyword",
                    "handoff_reason": "Escalation keyword",
                    "cases": 2,
                },
            ]
        }
    )
    metrics = await _adapter(client).fetch_ai_escalation_reasons(_PERIOD)
    sql = client.queries[0]
    assert "day BETWEEN @start AND @end" in sql and "SUM(cases) AS cases" in sql
    assert [(r.handoff_reason_code, r.cases) for r in metrics.rows] == [
        ("help_request", 6),
        ("keyword", 2),
    ]
    assert metrics.rows[0].share_of_handoffs == 0.75
    assert metrics.handoffs == 8
    assert "first" in metrics.basis.lower()
    assert metrics.scopes["rows"].status == "ok"


async def test_the_all_time_read_is_unfiltered() -> None:
    client = _Client()
    metrics = await _adapter(client).fetch_ai_escalation_reasons(None)
    assert "BETWEEN" not in client.queries[0]
    assert metrics.scopes["rows"].status == "unfiltered"


async def test_a_failed_reasons_read_is_unavailable_not_an_empty_ok() -> None:
    metrics = await _adapter(_Client(fail=True)).fetch_ai_escalation_reasons(_PERIOD)
    assert metrics.rows == [] and metrics.handoffs == 0
    assert metrics.scopes["rows"].status == "unavailable"


async def test_the_channel_filter_is_bound_and_a_dealer_filter_is_a_400() -> None:
    client = _Client()
    await _adapter(client).fetch_ai_escalation_reasons(_PERIOD, MetricFilters(channel="WhatsApp"))
    assert "channel = @filter_channel" in client.queries[0]
    with pytest.raises(UnsupportedFilter):
        await _adapter(_Client()).fetch_ai_escalation_reasons(_PERIOD, MetricFilters(dealer="kl"))


async def test_draft_accuracy_shares_and_not_reopened() -> None:
    client = _Client(
        {
            "v_ai_draft_accuracy": [
                {
                    "draft_outcome": "as_is",
                    "drafts": 5,
                    "not_reopened": 5,
                    "reopened": 0,
                    "scored": 5,
                    "similarity_sum": 5.0,
                },
                {
                    "draft_outcome": "edited",
                    "drafts": 3,
                    "not_reopened": 2,
                    "reopened": 1,
                    "scored": 3,
                    "similarity_sum": 2.4,
                },
                {
                    "draft_outcome": "discarded",
                    "drafts": 2,
                    "not_reopened": 1,
                    "reopened": 1,
                    "scored": 1,
                    "similarity_sum": 0.2,
                },
            ]
        }
    )
    metrics = await _adapter(client).fetch_ai_draft_accuracy(_PERIOD)
    by = {r.draft_outcome: r for r in metrics.rows}
    assert [r.draft_outcome for r in metrics.rows] == ["as_is", "edited", "discarded"]
    assert metrics.drafts == 10
    assert by["as_is"].share_of_drafts == 0.5
    assert by["edited"].not_reopened == 2 and by["edited"].not_reopened_rate == 2 / 3
    assert by["edited"].avg_similarity == pytest.approx(0.8)
    assert by["discarded"].avg_similarity == pytest.approx(0.2)
    sql = client.queries[0]
    assert "GROUP BY draft_outcome" in sql and "day BETWEEN @start AND @end" in sql


async def test_an_outcome_with_no_drafts_is_a_zero_row_with_no_rates() -> None:
    metrics = await _adapter(
        _Client(
            {
                "v_ai_draft_accuracy": [
                    {
                        "draft_outcome": "as_is",
                        "drafts": 1,
                        "not_reopened": 1,
                        "reopened": 0,
                        "scored": 1,
                        "similarity_sum": 1.0,
                    }
                ]
            }
        )
    ).fetch_ai_draft_accuracy(_PERIOD)
    edited = next(r for r in metrics.rows if r.draft_outcome == "edited")
    assert edited.drafts == 0
    assert edited.not_reopened_rate is None and edited.avg_similarity is None


async def test_a_failed_accuracy_read_is_unavailable() -> None:
    metrics = await _adapter(_Client(fail=True)).fetch_ai_draft_accuracy(_PERIOD)
    assert metrics.rows == [] and metrics.drafts == 0
    assert metrics.scopes["rows"].status == "unavailable"


async def test_the_accuracy_filters_are_agent_and_channel() -> None:
    client = _Client()
    await _adapter(client).fetch_ai_draft_accuracy(
        _PERIOD, MetricFilters(agent_id="9", channel="WhatsApp")
    )
    assert "agent_id = @filter_agent_id" in client.queries[0]
    with pytest.raises(UnsupportedFilter):
        await _adapter(_Client()).fetch_ai_draft_accuracy(_PERIOD, MetricFilters(department="x"))


async def test_the_canned_ports_answer_too() -> None:
    assert (await MockMetricsQuery().fetch_ai_escalation_reasons()).rows
    assert (await MockMetricsQuery().fetch_ai_draft_accuracy()).rows
    assert (await EmptyMetricsQuery().fetch_ai_escalation_reasons()).rows == []
    assert (await EmptyMetricsQuery().fetch_ai_draft_accuracy()).rows == []


# --- /metrics/ai-performance lights the fork's block up -------------------------------


async def test_ai_performance_reads_the_stamped_reason_when_the_report_is_on() -> None:
    client = _Client(
        {
            "v_ai_handoff_reasons": [
                {
                    "day": date(2026, 12, 2),
                    "handoff_reason": "Sales lead",
                    "cases": 1,
                    "handoff_reason_basis": "b",
                }
            ]
        }
    )
    metrics = await _adapter(client, ai_handoff_reason_report_enabled=True).fetch_ai_performance(
        _PERIOD
    )
    assert metrics.blocks["escalation_reasons"][0]["handoff_reason"] == "Sales lead"
    assert not any("v_ai_escalation_reasons" in q for q in client.queries)


async def test_ai_performance_is_unchanged_with_the_report_off() -> None:
    client = _Client()
    await _adapter(client).fetch_ai_performance(_PERIOD)
    assert any(".v_ai_escalation_reasons`" in q for q in client.queries)
    assert not any("v_ai_handoff_reasons" in q for q in client.queries)


# --- the endpoints -------------------------------------------------------------------------

_H = {"x-api-key": "secret"}
_Q = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}


class _S:
    metrics_api_key = "secret"
    ai_handoff_reason_report_enabled = True
    ai_draft_accuracy_report_enabled = True


def _app(port: Any, settings: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, settings or _S()))
    return TestClient(app)


_PATHS = ("/metrics/ai-escalation-reasons", "/metrics/ai-draft-accuracy")


@pytest.mark.parametrize("path", _PATHS)
def test_the_endpoint_needs_the_key(path: str) -> None:
    assert _app(MockMetricsQuery()).get(path, params=_Q).status_code == 401


@pytest.mark.parametrize("path", _PATHS)
def test_the_endpoint_is_off_while_its_report_is_off(path: str) -> None:
    class _Off:
        metrics_api_key = "secret"

    assert _app(MockMetricsQuery(), _Off()).get(path, headers=_H, params=_Q).status_code == 404


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        ("/metrics/ai-escalation-reasons", ("dealer", "department", "team", "agent_id")),
        ("/metrics/ai-draft-accuracy", ("dealer", "department", "team")),
    ],
)
def test_an_unsupported_filter_is_a_400(path: str, bad: tuple[str, ...]) -> None:
    for name in bad:
        r = _app(MockMetricsQuery()).get(path, headers=_H, params={**_Q, name: "kl"})
        assert r.status_code == 400, (path, name)
        assert name in r.json()["detail"]


class _FailedPort(MockMetricsQuery):
    async def fetch_ai_escalation_reasons(self, period=None, filters=None):  # type: ignore[no-untyped-def]
        m = AiEscalationReasonsMetrics(rows=[], handoffs=0, basis="b")
        m.attach_scopes({"rows": BlockScope("unavailable", period, None)})
        return m

    async def fetch_ai_draft_accuracy(self, period=None, filters=None):  # type: ignore[no-untyped-def]
        m = AiDraftAccuracyMetrics(rows=[], drafts=0, basis="b")
        m.attach_scopes({"rows": BlockScope("unavailable", period, None)})
        return m


@pytest.mark.parametrize("path", _PATHS)
def test_a_failed_read_reports_an_unavailable_scope(path: str) -> None:
    r = _app(_FailedPort()).get(path, headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


def test_the_reasons_endpoint_serialises_the_pinned_shape() -> None:
    r = _app(
        _adapter(
            _Client(
                {
                    "v_ai_handoff_reasons": [
                        {
                            "handoff_reason_code": "help_request",
                            "handoff_reason": "Customer asked for a human",
                            "cases": 3,
                        },
                    ]
                }
            )
        )
    ).get("/metrics/ai-escalation-reasons", headers=_H, params={**_Q, "channel": "WhatsApp"})
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [
        {
            "handoff_reason_code": "help_request",
            "handoff_reason": "Customer asked for a human",
            "cases": 3,
            "share_of_handoffs": 1.0,
        }
    ]
    assert body["handoffs"] == 3 and body["basis"]
    assert body["scopes"]["rows"]["status"] == "ok"


def test_the_accuracy_endpoint_serialises_the_pinned_shape() -> None:
    r = _app(
        _adapter(
            _Client(
                {
                    "v_ai_draft_accuracy": [
                        {
                            "draft_outcome": "edited",
                            "drafts": 2,
                            "not_reopened": 1,
                            "reopened": 1,
                            "scored": 2,
                            "similarity_sum": 1.5,
                        },
                    ]
                }
            )
        )
    ).get("/metrics/ai-draft-accuracy", headers=_H, params=_Q)
    assert r.status_code == 200
    body = r.json()
    edited = next(row for row in body["rows"] if row["draft_outcome"] == "edited")
    assert edited == {
        "draft_outcome": "edited",
        "drafts": 2,
        "share_of_drafts": 1.0,
        "not_reopened": 1,
        "reopened": 1,
        "not_reopened_rate": 0.5,
        "avg_similarity": 0.75,
    }
    assert body["drafts"] == 2 and body["basis"]
    assert body["scopes"]["rows"]["status"] == "ok"
