"""Dimension filters for the metrics endpoints: agent, team, department,
channel, dealer.

Two rules carry this module.

**Values are bound as query parameters, never interpolated.** They arrive from
a query string. `predicates_for` returns the SQL fragment and the parameter
list separately precisely so there is no code path where a caller could paste
one into the other, and the tests assert the binding rather than grepping the
rendered SQL -- a string check would pass on an interpolated query that
happened to escape correctly, which is the bug it was meant to catch.

**A filter a view cannot honour is a 400 naming both.** Silently ignoring it
serves an unfiltered answer under a filtered header, which is the same class of
lie `reject_period` used to guard against for dates. `v_volume_by_tag` has no
`department` column; asking it to filter by department must fail loudly rather
than return every department's cases labelled as one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Query

from chatbot.features.metrics.bigquery_schema import (
    AI_DRAFT_ACCURACY_VIEW,
    AI_HANDOFF_REASONS_VIEW,
    COMPLAINT_PEAK_HOURS_VIEW,
    COMPLAINT_RANKING_VIEW,
    CSAT_BY_AGENT_VIEW,
    RESPONSE_ATTAINMENT_VIEW,
)
from chatbot.features.metrics.kb_search_log import KB_SEARCH_GAPS_VIEW

# Which dimension each filter maps to, and which views actually carry it.
# Derived from the view definitions in bigquery_schema.py -- a filter is only
# offered where the column genuinely exists, so "supported" never means
# "accepted and ignored".
FILTER_COLUMNS: dict[str, str] = {
    "agent_id": "agent_id",
    "team": "department",  # Chatwoot teams map to the department dimension
    "department": "department",
    "channel": "channel",
    "dealer": "dealer",
}

VIEW_COLUMNS: dict[str, frozenset[str]] = {
    # Task 24b (RFP 4.51): `channel` and `agent_id` (the assignee) were added to
    # the four case-grain aggregates and the row-per-case aging view, because
    # the base `conversations` rows carry both. Not added to `v_case_lifecycle`
    # or the state-trend views: the lifecycle endpoint takes no filters and
    # its month-grain state trend cannot take a dimension without a grain change.
    "v_dept_pic_performance": frozenset({"department", "pic", "channel", "agent_id"}),
    "v_dealer_escalation": frozenset({"dealer", "channel", "agent_id"}),
    "v_resolution_sla_buckets": frozenset({"case_type", "channel", "agent_id"}),
    "v_case_aging": frozenset(
        {"case_type", "division", "dealer", "pic", "status", "channel", "agent_id"}
    ),
    "v_sla_achievement": frozenset({"channel", "division"}),
    "v_tasks_per_agent": frozenset({"agent_id", "pic"}),
    "v_first_response_by_channel": frozenset({"channel"}),
    "v_resolution_time": frozenset({"channel", "division"}),
    "v_nps_by_agent": frozenset({"agent_id", "channel"}),
    "v_first_response_by_dealer": frozenset({"dealer"}),
    "v_volume_by_tag": frozenset({"tag", "channel"}),
    "v_reopen_rate": frozenset({"dealer", "department", "pic", "channel", "agent_id"}),
    # P8 task 4: the cost views are dimensioned by service/surface/model and
    # carry NONE of the case dimensions -- a Gemini call knows which product
    # surface made it, not which agent or dealer the conversation belonged to.
    # An empty set (rather than an absent key) is what makes every one of the
    # five standard filters a loud 400 here instead of a filter placeholder
    # against a column the view does not have.
    "v_ai_cost": frozenset(),
    # Task 27: the concern x vehicle-model pivot is filterable by channel and
    # dealer only. It also has `division` and `case_type` columns, but neither
    # is registered: `FILTER_COLUMNS` has no `division` request param (the
    # report bar sends `department` only, which maps to the `department`
    # column this view does not have), and `case_type` is a separate
    # `?case_type=` prefix match, not a filter. A column listed here with no
    # request param that reaches it would be a dead registration.
    "v_concern_model_pivot": frozenset({"channel", "dealer"}),
    # Task 28: the response ranking carries the case channel and the dealer
    # (the dealer target's own slug, or the case's dealer label for a
    # department row). No agent_id: ranking dealers/departments by the case
    # assignee would be a different question.
    "v_escalation_response": frozenset({"channel", "dealer"}),
    # Task 29: the case-state trend carries channel and dealer (and division,
    # which is a series dimension in the payload, not a filter).
    "v_case_state_trend": frozenset({"channel", "dealer"}),
    # Task 31: per-agent CSAT is grouped by day, agent and channel only. No
    # dealer or department column, so those filters are a 400 here (and the
    # endpoint refuses a dealer/department-scoped caller outright).
    CSAT_BY_AGENT_VIEW: frozenset({"agent_id", "channel"}),
    # Task 33: AI handoffs by stamped reason are grouped by day and channel
    # only -- an AI handoff has no assignee yet at handoff time, so agent_id is
    # not offered. Draft accuracy carries the case assignee as well.
    AI_HANDOFF_REASONS_VIEW: frozenset({"channel"}),
    AI_DRAFT_ACCURACY_VIEW: frozenset({"agent_id", "channel"}),
    # The KB search log has no channel, dealer or department, and a gap is
    # "many different agents" -- an agent filter would defeat it. No filters.
    KB_SEARCH_GAPS_VIEW: frozenset(),
    # Task 32: the complaint ranking, its peak hours and the first-response
    # attainment carry the case channel and dealer only. No agent_id (ranking
    # complaints or a channel's target by assignee is a different question)
    # and no department column.
    COMPLAINT_RANKING_VIEW: frozenset({"channel", "dealer"}),
    COMPLAINT_PEAK_HOURS_VIEW: frozenset({"channel", "dealer"}),
    RESPONSE_ATTAINMENT_VIEW: frozenset({"channel", "dealer"}),
}


class UnsupportedFilter(HTTPException):
    """A filter the requested view has no column for."""

    def __init__(self, filter_name: str, view: str) -> None:
        super().__init__(
            status_code=400,
            detail=(
                f"Filter '{filter_name}' is not available on {view}: that view "
                f"has no such dimension. Available here: "
                f"{', '.join(sorted(VIEW_COLUMNS.get(view, frozenset()))) or 'none'}."
            ),
        )


@dataclass(frozen=True)
class MetricFilters:
    agent_id: str | None = None
    team: str | None = None
    department: str | None = None
    channel: str | None = None
    dealer: str | None = None

    @property
    def active(self) -> dict[str, str]:
        """Only the filters actually supplied. Blank is not a filter -- an
        empty query param means the user cleared the box, not that they want
        rows whose department is the empty string."""
        return {
            name: value.strip()
            for name, value in (
                ("agent_id", self.agent_id),
                ("team", self.team),
                ("department", self.department),
                ("channel", self.channel),
                ("dealer", self.dealer),
            )
            if value is not None and value.strip()
        }

    def predicates_for(self, view: str) -> tuple[str, dict[str, str]]:
        """`(sql_fragment, params)` for this view, or raise `UnsupportedFilter`.

        The fragment contains only placeholders. The values come back
        separately, so binding them is the caller's only option.
        """
        active = self.active
        if not active:
            return "", {}

        known = VIEW_COLUMNS.get(view)
        clauses: list[str] = []
        params: dict[str, str] = {}
        for name, value in active.items():
            column = FILTER_COLUMNS[name]
            if known is not None and column not in known:
                raise UnsupportedFilter(name, view)
            clauses.append(f"{column} = @filter_{name}")
            params[f"filter_{name}"] = value
        # AND: filters narrow, they never widen. Two filters mean "both".
        return " AND ".join(clauses), params


def metric_filters(
    agent_id: Annotated[str | None, Query()] = None,
    team: Annotated[str | None, Query()] = None,
    department: Annotated[str | None, Query()] = None,
    channel: Annotated[str | None, Query()] = None,
    dealer: Annotated[str | None, Query()] = None,
) -> MetricFilters:
    """FastAPI dependency, mirroring the `PeriodQuery` shape already used here."""
    return MetricFilters(
        agent_id=agent_id,
        team=team,
        department=department,
        channel=channel,
        dealer=dealer,
    )


MetricFiltersQuery = Annotated[MetricFilters, Depends(metric_filters)]
